#!/usr/bin/env python3
"""Compare the release package with the effective package in a runtime namespace."""

import argparse
from hashlib import sha256
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[1] / "src" / "kingdee_mcp"
HA_FILES = {
    "dispatch.py", "ha_store.py", "ha_transport.py", "metrics.py", "query_policy.py",
    "voucher_generation.py", "voucher_preflight.py",
}


def source_hashes(package: Path) -> dict[str, bytes]:
    if not package.is_dir():
        raise ValueError("package directory does not exist")
    return {
        path.relative_to(package).as_posix(): sha256(path.read_bytes()).digest()
        for path in package.rglob("*.py")
    }


def verify(release: Path, runtime: Path) -> list[str]:
    expected = source_hashes(release)
    if not HA_FILES <= expected.keys():
        raise ValueError("release does not contain the integrated HA modules")
    actual = source_hashes(runtime)
    return [
        *(f"missing: {name}" for name in sorted(expected.keys() - actual.keys())),
        *(f"unexpected: {name}" for name in sorted(actual.keys() - expected.keys())),
        *(f"different: {name}" for name in sorted(expected.keys() & actual.keys())
          if expected[name] != actual[name]),
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-package", type=Path, required=True)
    args = parser.parse_args()
    try:
        differences = verify(SOURCE, args.runtime_package)
    except (ValueError, OSError) as exc:
        parser.exit(1, f"HA release check failed: {exc}\n")
    if differences:
        parser.exit(1, "HA release package mismatch:\n" + "\n".join(differences) + "\n")
    print("HA release package matches the repository's Python sources.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
