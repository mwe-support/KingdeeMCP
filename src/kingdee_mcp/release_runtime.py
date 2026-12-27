"""Immutable source identity captured by a service invocation, not by the probe."""
import hashlib
import os
import stat
import sys
from pathlib import Path


def source_hashes(package: Path) -> dict[str, bytes]:
    if not package.is_dir():
        raise ValueError("package directory does not exist")
    result = {}
    for directory, subdirs, files in os.walk(package, onerror=_raise):
        for name in (*subdirs, *files):
            path = Path(directory) / name
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                raise ValueError("package must not contain symlinks")
            if name.endswith(".py"):
                if not stat.S_ISREG(mode):
                    raise ValueError("package source is not a regular file")
                result[path.relative_to(package).as_posix()] = hashlib.sha256(path.read_bytes()).digest()
    return result


def _raise(error):
    raise error


def build_id(hashes: dict[str, bytes]) -> str:
    identity = hashlib.sha256()
    for name, digest in sorted(hashes.items()):
        identity.update(name.encode("utf-8") + b"\0" + digest)
    return identity.hexdigest()


def capture() -> dict:
    package = Path(__file__).resolve().parent
    hashes = source_hashes(package)
    # HA releases ship source only. Refuse cached bytecode even if CPython
    # would consider it current, and refuse split imports from outside the tree.
    require_source_only(package)
    for name, module in tuple(sys.modules.items()):
        if name == "kingdee_mcp" or name.startswith("kingdee_mcp."):
            path = Path(module.__file__).resolve()
            if not path.is_relative_to(package) or path.relative_to(package).as_posix() not in hashes:
                raise RuntimeError("HA loaded a module outside the release package")
    return {
        "build_id": build_id(hashes),
        "package": str(package),
        "pid": os.getpid(),
        "invocation": os.environ.get("INVOCATION_ID"),
        "mount_namespace": os.readlink("/proc/self/ns/mnt") if sys.platform == "linux" else None,
    }


def require_source_only(package: Path) -> None:
    if any(package.rglob("*.pyc")):
        raise ValueError("HA release package must not contain Python bytecode")
