import importlib.util
import shutil
from pathlib import Path

import pytest


spec = importlib.util.spec_from_file_location(
    "check_ha_release", Path(__file__).resolve().parents[1] / "scripts" / "check_ha_release.py"
)
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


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
