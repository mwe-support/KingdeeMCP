"""Route each request independently; never mutate a user's active ERP client."""
from dataclasses import replace

from .auth import AuthError
from .casdoor_auth import IDENTITY, WHOAMI
from .permissions import MIGRATED_WRITE_TOOL_NAMES, is_write, tool_allowed


class RouteError(Exception):
    pass


def catalog(runtime, context, tools):
    context.check_grant()
    choices = runtime.store.contexts(context.operator)
    result = [IDENTITY.as_mcp_tool()]
    for name, tool in tools.items():
        if name == WHOAMI:
            continue
        keys = [k for k, ctx in choices.items() if tool_allowed(name, ctx.allowed_tools)]
        if not keys:
            continue
        spec = tool.as_mcp_tool()
        schema = spec["inputSchema"]
        prop = {"type": "string", "enum": keys, "description": "目标数据中心"}
        spec["inputSchema"] = {**schema, "properties": {**schema["properties"], "data_center": prop}}
        if context.center_id not in keys or (len(choices) > 1 and name in MIGRATED_WRITE_TOOL_NAMES):
            spec["inputSchema"]["required"] = [*schema.get("required", []), "data_center"]
        result.append(spec)
    return result


def resolve(runtime, name, arguments, actor):
    actor.check_grant()
    if not isinstance(arguments, dict):
        raise RouteError("invalid_arguments")
    args = dict(arguments)
    mutation = is_write(name, args)
    explicit = "data_center" in args
    key = args.pop("data_center", None)
    if explicit and not isinstance(key, str):
        raise RouteError("data_center_required")
    choices = runtime.store.contexts(actor.operator)
    if not explicit and mutation and len(choices) > 1:
        raise RouteError("data_center_required")
    try:
        ctx = runtime.store.select(actor.operator, key, choices=choices)
    except AuthError:
        raise RouteError("center_not_available") from None
    if not ctx.center_id:
        raise RouteError("center_not_available")
    if mutation and "write" not in ctx.allowed_tools:
        raise RouteError("disallowed_tool")
    ctx = replace(ctx, grant=actor.grant)
    ctx.check_grant()
    return runtime.tools[ctx.center_id][name], args, ctx
