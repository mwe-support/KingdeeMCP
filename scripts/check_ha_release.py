#!/usr/bin/env python3
"""Compare the release package with the effective package in a runtime namespace."""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener


SOURCE = Path(__file__).resolve().parents[1] / "src" / "kingdee_mcp"
sys.dont_write_bytecode = True
sys.path.insert(0, str(SOURCE.parent))
from kingdee_mcp.release_runtime import build_id, require_source_only, source_hashes

HA_FILES = {
    "dispatch.py", "ha_store.py", "ha_transport.py", "metrics.py", "query_policy.py",
    "voucher_generation.py", "voucher_preflight.py", "release_runtime.py",
}


def verify(release: Path, runtime: Path) -> list[str]:
    expected = source_hashes(release)
    if not HA_FILES <= expected.keys():
        raise ValueError("release does not contain the integrated HA modules")
    actual = source_hashes(runtime)
    require_source_only(runtime)
    return [
        *(f"missing: {name}" for name in sorted(expected.keys() - actual.keys())),
        *(f"unexpected: {name}" for name in sorted(actual.keys() - expected.keys())),
        *(f"different: {name}" for name in sorted(expected.keys() & actual.keys())
          if expected[name] != actual[name]),
    ]


def unit_identity(unit):
    if not re.fullmatch(r"[A-Za-z0-9_.@-]+\.service", unit) or unit.startswith("-"):
        raise ValueError("expected a systemd service unit")
    output = subprocess.check_output(
        ["systemctl", "show", "--property=MainPID,InvocationID,ActiveState", unit],
        text=True, timeout=5,
    )
    values = dict(line.split("=", 1) for line in output.splitlines())
    pid, invocation = int(values.get("MainPID", "0")), values.get("InvocationID", "")
    if values.get("ActiveState") != "active" or pid <= 0 or not re.fullmatch("[0-9a-f]{32}", invocation):
        raise ValueError("service has no active MainPID/invocation")
    return pid, invocation


def probe(port):
    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    client = build_opener(ProxyHandler({}), NoRedirect())
    url = f"http://127.0.0.1:{port}/__kingdee_ha_ready"
    with client.open(url, timeout=8) as response:
        if response.status != 200 or response.url != url:
            raise ValueError("direct HA readiness probe failed")
        return json.loads(response.read(16385))


def check_centers(centers, history_mode, history_ceiling, include_sandbox):
    expected = {
        "production": {"environment": "production", "ceiling": "write", "max_concurrent": 2},
        "history": {"environment": history_mode, "ceiling": history_ceiling, "max_concurrent": 2},
    }
    if include_sandbox:
        expected["sandbox"] = {"environment": "test", "ceiling": "read", "max_concurrent": 1}
    if centers != expected:
        raise ValueError("runtime center policy does not match the approved release")


def verify_service(release, expected_package, unit, port, schema, history_mode, history_ceiling,
                   oauth_mode, database_id, include_sandbox=False):
    if sys.platform != "linux" or not expected_package.is_absolute() or ".." in expected_package.parts:
        raise ValueError("service check requires Linux and the expected absolute import path")
    pid, invocation = unit_identity(unit)
    process = Path(f"/proc/{pid}")
    namespace = os.readlink(process / "ns/mnt")
    info = probe(port)
    expected = {
        "ok": True, "store": "postgres", "schema": schema, "schema_version": 2,
        "primary": True, "directory_ready": True, "direct_erp": True, "claim_probe": "rollback_ok",
        "oauth_mode": oauth_mode, "database_id": database_id,
        "pid": pid, "invocation": invocation, "mount_namespace": namespace,
        "package": str(expected_package), "build_id": build_id(source_hashes(release)),
    }
    if not isinstance(info, dict) or any(info.get(key) != value for key, value in expected.items()):
        raise ValueError("running service identity or HA readiness does not match release")
    check_centers(info.get("centers"), history_mode, history_ceiling, include_sandbox)
    runtime = process / "root" / expected_package.relative_to("/")
    differences = verify(release, runtime)
    if (pid, invocation) != unit_identity(unit) or namespace != os.readlink(process / "ns/mnt"):
        raise ValueError("service changed during verification")
    return differences


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--preflight-package", type=Path, help="check files only; never authorizes traffic")
    mode.add_argument("--unit", help="check the running systemd MainPID on this host")
    parser.add_argument("--expected-package", type=Path)
    parser.add_argument("--port", type=int)
    parser.add_argument("--schema", choices=("mcp_live", "mcp_verify"))
    parser.add_argument("--history-mode", choices=("historical", "active_legacy"))
    parser.add_argument("--history-ceiling", choices=("read", "write"))
    parser.add_argument("--with-readonly-sandbox", action="store_true")
    parser.add_argument("--oauth-mode", choices=("fixed", "fixed+dcr"))
    parser.add_argument("--database-id", help="approved shared cluster/database/schema fingerprint")
    args = parser.parse_args()
    if args.unit and (not all((args.expected_package, args.port, args.schema, args.history_mode,
                               args.history_ceiling, args.oauth_mode, args.database_id))
                      or not 0 < args.port <= 65535 or not re.fullmatch(r"[0-9a-f]{64}", args.database_id)):
        parser.error("service check requires package, local port, schema, history/OAuth policy and database ID")
    try:
        if args.unit:
            differences = verify_service(SOURCE, args.expected_package, args.unit, args.port,
                                         args.schema, args.history_mode, args.history_ceiling,
                                         args.oauth_mode, args.database_id, args.with_readonly_sandbox)
        else:
            differences = verify(SOURCE, args.preflight_package)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"HA release check failed: {exc}\n")
    if differences:
        parser.exit(1, "HA release package mismatch:\n" + "\n".join(differences) + "\n")
    if args.unit:
        print("Running service identity, mounted package and HA readiness verified.")
    else:
        print("Release source files match (preflight only).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
