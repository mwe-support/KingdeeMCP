from dataclasses import replace
from types import SimpleNamespace

import pytest

from kingdee_mcp import voucher_generation as vouchers
from kingdee_mcp.auth import OperatorContext


@pytest.mark.asyncio
async def test_requires_write_role_before_looking_up_erp():
    async def no_erp(*args):
        pytest.fail("ERP must not be reached")

    tool = vouchers.VoucherTool(SimpleNamespace(current_user_id=no_erp))
    result = await tool({"form_id": "AR_RECEIVEBILL", "bill_numbers": ["TEST-1"],
                         "period": "2026.12", "scheme_name": "Fixture"},
                        OperatorContext("reader", "fixture", frozenset({"read"})))
    assert result["outcome"] == "not_executed" and result["retry_write"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("dynamic", [True, False])
async def test_confirmation_consumed_when_submit_result_unknown(monkeypatch, dynamic):
    from contextlib import asynccontextmanager

    calls = []

    class Job:
        book_id, book_no, period, receipts = 12, "fixture", "2026.12", {3: "TEST-1"}

        def __init__(self, client, context, http, uid):
            self.context = context

        async def run(self, args):
            return {"all_eligible": True}

        async def snapshot(self, result):
            return self.context.operator

        async def prepare(self):
            return "mock-dialog"

        async def submit(self, dialog):
            calls.append(dialog)
            raise TimeoutError("synthetic timeout")

        async def readback(self, result):
            return False

    @asynccontextmanager
    async def empty(*args, **kwargs):
        yield

    async def cookie_identity(context):
        return "synthetic", 123

    monkeypatch.setattr(vouchers, "Generation", Job)
    monkeypatch.setattr(vouchers, "claimed", lambda *args: False)
    monkeypatch.setattr(vouchers, "reserve", lambda *args: calls.append("durable-claim"))
    monkeypatch.setattr(vouchers.ha_transport, "transport", lambda **kwargs: None)
    monkeypatch.setattr(vouchers.httpx, "AsyncClient", empty)
    client = SimpleNamespace(cookie_identity=cookie_identity, _semaphore=empty,
                             timeout=1, config=SimpleNamespace(acct_id="fixture"))
    tool = vouchers.VoucherTool(client)
    ctx = OperatorContext("writer", "fixture", frozenset({"write"}))
    grant = SimpleNamespace(client="client", family="family-a", binding="scope-a")
    if dynamic:
        ctx = replace(ctx, grant=grant)
    else:
        monkeypatch.setattr(vouchers.query_policy, "scope", SimpleNamespace(get=lambda: "fixed-token-a"))
    args = {"form_id": "AR_RECEIVEBILL", "bill_numbers": ["TEST-1"],
            "period": "2026.12", "scheme_name": "Fixture"}
    preview = await tool(args, ctx)
    assert preview["outcome"] == "preflight" and calls == []
    submit = {**args, "dry_run": False, "confirmation_code": preview["confirmation_code"]}
    if dynamic:
        wrong = replace(ctx, grant=SimpleNamespace(client="client", family="family-b", binding=grant.binding))
    else:
        wrong = ctx
        monkeypatch.setattr(vouchers.query_policy, "scope", SimpleNamespace(get=lambda: "fixed-token-b"))
    assert (await tool(submit, wrong))["outcome"] == "not_executed"
    assert calls == []
    if not dynamic:
        monkeypatch.setattr(vouchers.query_policy, "scope", SimpleNamespace(get=lambda: "fixed-token-a"))
    result = await tool(submit, ctx)
    assert result["outcome"] == "unknown" and result["retry_write"] is False
    replay = await tool(submit, ctx)
    assert replay["outcome"] == "not_executed" and replay["retry_write"] is False
    assert calls == ["durable-claim", "mock-dialog"]
