import httpx
import pytest

from kingdee_mcp import dispatch, ha_transport
from kingdee_mcp.config import ServiceConfig, load_transport_config
from kingdee_mcp.mcp_lite import KingdeeLiteApplication


@pytest.mark.asyncio
async def test_borrowed_transport_scopes_origin_and_checks_write_link(monkeypatch):
    sent = []

    def upstream(request):
        sent.append(request)
        return httpx.Response(200)

    monkeypatch.setattr(dispatch.ha_store, "enabled", lambda: True)
    borrowed = ha_transport.Borrowed(httpx.MockTransport(upstream))
    origin = ha_transport.SITE.origin
    async with httpx.AsyncClient(transport=borrowed) as client:
        for url in ("https://foreign.example/k3cloud/x", origin + "/mcp", origin.replace("https:", "http:") + "/k3cloud/x"):
            with pytest.raises(ValueError, match="Unexpected ERP origin"):
                await client.post(url)
        token = dispatch.lane.set("write")
        try:
            with pytest.raises(RuntimeError, match="Write coordination unavailable"):
                await client.post(origin + "/k3cloud/x")
        finally:
            dispatch.lane.reset(token)
        assert not sent
        assert (await client.get(origin + "/k3cloud/x")).status_code == 200
        assert len(sent) == 1


@pytest.mark.parametrize("shared,direct", [(True, False), (False, True), (True, True)])
def test_ha_cannot_initialize_without_shared_state_direct_transport_and_centers(monkeypatch, shared, direct):
    monkeypatch.delenv("MCP_CENTER_CONFIG", raising=False)
    monkeypatch.setattr(dispatch.ha_store, "enabled", lambda: shared)
    monkeypatch.setattr(ha_transport, "enabled", lambda: direct)
    config = ServiceConfig("https://fixture.invalid/k3cloud", "acct", "app", "synthetic", 2052)
    with pytest.raises(ValueError, match="HA requires configured centers"):
        KingdeeLiteApplication(config, load_transport_config())
