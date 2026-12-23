from tests.test_centers import gateway
from kingdee_mcp.workflow_termination import TOOL


def test_termination_routes_only_explicit_writable_center(gateway):
    store = gateway.runtime.store
    store.add("employee", "shared", 77, "history")
    ctx = store.select("employee")
    schemas = {t["name"]: t["inputSchema"] for t in gateway.list_tools(ctx)}
    assert schemas[TOOL]["properties"]["data_center"]["enum"] == ["production"]
    assert "data_center" in schemas[TOOL]["required"]
    for extra in ({}, {"data_center": "history"}, {"data_center": "unknown"}):
        args = {"form_id": "SAL_OUTSTOCK", "bill_id": "12", **extra}
        assert gateway.call_tool(TOOL, args, ctx)["isError"]
    store.change_role("employee", "production", "read", 1)
    assert TOOL not in {t["name"] for t in gateway.list_tools(store.select("employee"))}
