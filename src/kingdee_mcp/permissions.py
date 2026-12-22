"""MCP roles are independent of the ERP's own permissions."""
from .light_tools import (
    ALL_LIGHTWEIGHT_TOOL_NAMES,
    ALL_READ_TOOL_NAMES,
    CORE_READ_TOOL_NAMES,
    EXPERIMENTAL_READ_TOOL_NAMES,
    MIGRATED_OPS_TOOL_NAMES,
    MIGRATED_WRITE_TOOL_NAMES,
    MATERIAL_IMAGE_TOOL_NAME,
)


def tool_allowed(name: str, allowed_tools: frozenset[str]) -> bool:
    if not allowed_tools:
        return False
    if name in allowed_tools:
        return True
    if allowed_tools.intersection({"*", "all", "high"}):
        return name in ALL_LIGHTWEIGHT_TOOL_NAMES - EXPERIMENTAL_READ_TOOL_NAMES
    if allowed_tools.intersection({"read", "core"}):
        return name in CORE_READ_TOOL_NAMES
    if allowed_tools.intersection({"full-read", "read-all"}):
        return name in ALL_READ_TOOL_NAMES
    if "write" in allowed_tools:
        return name in ALL_READ_TOOL_NAMES or name in MIGRATED_WRITE_TOOL_NAMES
    if "ops" in allowed_tools:
        return name in MIGRATED_OPS_TOOL_NAMES
    return False


def is_write(name, arguments):
    return name in MIGRATED_WRITE_TOOL_NAMES or (
        name == MATERIAL_IMAGE_TOOL_NAME and str(arguments.get("action", "")).strip().lower() == "upload"
    )


def effective_profile(profile, center):
    if center.environment == "historical" or center.ceiling == "read":
        return "read"
    return profile
