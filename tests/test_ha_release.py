import importlib.util
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


spec = importlib.util.spec_from_file_location(
    "check_ha_release", Path(__file__).resolve().parents[1] / "scripts" / "check_ha_release.py"
)
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


def test_sandbox_is_explicit_and_read_only():
    centers = {
        "production": {"environment": "production", "ceiling": "write", "max_concurrent": 2},
        "history": {"environment": "active_legacy", "ceiling": "write", "max_concurrent": 2},
    }
    gate.check_centers(centers, "active_legacy", "write", False)
    with pytest.raises(ValueError):
        gate.check_centers(centers, "active_legacy", "write", True)
    centers["sandbox"] = {"environment": "test", "ceiling": "read", "max_concurrent": 1}
    gate.check_centers(centers, "active_legacy", "write", True)
    with pytest.raises(ValueError):
        gate.check_centers(centers, "active_legacy", "write", False)
    centers["sandbox"]["ceiling"] = "write"
    with pytest.raises(ValueError):
        gate.check_centers(centers, "active_legacy", "write", True)


def test_matches_release_and_rejects_stale_overlay(tmp_path):
    runtime = tmp_path / "kingdee_mcp"
    shutil.copytree(gate.SOURCE, runtime, ignore=shutil.ignore_patterns("__pycache__"))
    assert gate.verify(gate.SOURCE, runtime) == []
    (runtime / "ha_transport.py").unlink()
    (runtime / "mcp_lite.py").write_text("# old deployment", encoding="utf-8")
    (runtime / "old_gateway.py").write_text("# stale entrypoint", encoding="utf-8")
    assert gate.verify(gate.SOURCE, runtime) == [
        "missing: ha_transport.py", "unexpected: old_gateway.py", "different: mcp_lite.py",
    ]


def test_rejects_missing_runtime_and_legacy_release(tmp_path):
    with pytest.raises(ValueError, match="does not exist"):
        gate.verify(gate.SOURCE, tmp_path / "missing")
    with pytest.raises(ValueError, match="does not contain"):
        gate.verify(tmp_path, tmp_path)


def test_preflight_rejects_precompiled_runtime(tmp_path):
    runtime = tmp_path / "kingdee_mcp"
    shutil.copytree(gate.SOURCE, runtime, ignore=shutil.ignore_patterns("__pycache__"))
    (runtime / "stale.pyc").write_bytes(b"fixture")
    with pytest.raises(ValueError, match="must not contain Python bytecode"):
        gate.verify(gate.SOURCE, runtime)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux process mount namespace")
def test_runtime_gate_rejects_changed_invocation_and_stale_source(tmp_path, monkeypatch):
    import os

    pid = os.getpid()
    invocation = "f" * 32
    runtime = tmp_path / "kingdee_mcp"
    shutil.copytree(gate.SOURCE, runtime, ignore=shutil.ignore_patterns("__pycache__"))
    info = {
        "ok": True, "store": "postgres", "schema": "mcp_verify", "schema_version": 2,
        "primary": True, "directory_ready": True, "direct_erp": True, "claim_probe": "rollback_ok",
        "oauth_mode": "fixed+dcr", "database_id": "a" * 64,
        "pid": pid, "invocation": invocation, "mount_namespace": os.readlink("/proc/self/ns/mnt"),
        "package": str(runtime), "build_id": gate.build_id(gate.source_hashes(runtime)),
        "centers": {
            "production": {"environment": "production", "ceiling": "write", "max_concurrent": 2},
            "history": {"environment": "active_legacy", "ceiling": "write", "max_concurrent": 2},
        },
    }
    monkeypatch.setattr(gate, "unit_identity", lambda unit: (pid, invocation))
    monkeypatch.setattr(gate, "probe", lambda port: info)

    def check():
        return gate.verify_service(gate.SOURCE, runtime, "fake.service", 18299,
                                   "mcp_verify", "active_legacy", "write", "fixed+dcr", "a" * 64)

    assert check() == []
    for key, invalid in (("pid", pid + 1), ("invocation", "stale"), ("mount_namespace", "mnt:[0]"),
                         ("package", "/incorrect/package"), ("build_id", "older"),
                         ("store", "sqlite"), ("directory_ready", False), ("oauth_mode", "fixed"),
                         ("database_id", "b" * 64), ("claim_probe", None)):
        original = info[key]
        info[key] = invalid
        with pytest.raises(ValueError, match="identity or HA readiness"):
            check()
        info[key] = original
    (runtime / "mcp_lite.py").write_text("# old mount", encoding="utf-8")
    assert "different: mcp_lite.py" in check()
    invocations = iter(((pid, invocation), (pid, "a" * 32)))
    monkeypatch.setattr(gate, "unit_identity", lambda unit: next(invocations))
    with pytest.raises(ValueError, match="changed during verification"):
        check()


def test_ha_readiness_requires_postgres_and_explicit_center_policy(monkeypatch):
    from kingdee_mcp import ha_store, ha_transport
    from kingdee_mcp.mcp_lite import KingdeeLiteApplication

    app = SimpleNamespace(release={"build_id": "fixture"}, runtime=None, oauth=None, binding=None)
    assert KingdeeLiteApplication.ha_readiness(app)[0] == 503
    app.oauth, app.binding = object(), SimpleNamespace(fixed=object(), clients=None)
    app.runtime = SimpleNamespace(centers={
        "production": SimpleNamespace(environment="production", ceiling="write", limit=2),
        "history": SimpleNamespace(environment="active_legacy", ceiling="write", limit=2),
    })
    monkeypatch.setattr(ha_store, "enabled", lambda: True)
    monkeypatch.setattr(ha_transport, "enabled", lambda: True)
    monkeypatch.setattr(ha_transport, "trust", lambda: True)
    monkeypatch.setenv("MWE_PG_SCHEMA", "mcp_verify")
    monkeypatch.setattr(ha_store, "ready", lambda: False)
    assert KingdeeLiteApplication.ha_readiness(app)[0] == 503
    monkeypatch.setattr(ha_store, "ready", lambda: "a" * 64)
    status, body = KingdeeLiteApplication.ha_readiness(app)
    assert status == 200 and body["schema_version"] == 2 and body["claim_probe"] == "rollback_ok"
    assert body["oauth_mode"] == "fixed" and body["database_id"] == "a" * 64
    app.binding.clients = object()
    assert KingdeeLiteApplication.ha_readiness(app)[1]["oauth_mode"] == "fixed+dcr"
    del app.runtime.centers["history"]
    assert KingdeeLiteApplication.ha_readiness(app)[0] == 503


def test_build_identity_is_captured_before_source_is_replaced(tmp_path, monkeypatch):
    from kingdee_mcp import release_runtime

    package = tmp_path / "kingdee_mcp"
    shutil.copytree(gate.SOURCE, package, ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr(release_runtime, "__file__", str(package / "release_runtime.py"))
    loaded = {
        "kingdee_mcp": SimpleNamespace(__file__=str(package / "__init__.py")),
        "kingdee_mcp.release_runtime": release_runtime,
    }
    monkeypatch.setattr(release_runtime, "sys", SimpleNamespace(platform=sys.platform, modules=loaded))
    running = release_runtime.capture()
    (package / "__init__.py").write_text("# replacement", encoding="utf-8")
    assert running["build_id"] != release_runtime.capture()["build_id"]
    assert running["package"] == str(package.resolve())
    loaded["kingdee_mcp.split"] = SimpleNamespace(__file__=str(tmp_path / "split.py"))
    with pytest.raises(RuntimeError, match="outside the release"):
        release_runtime.capture()
