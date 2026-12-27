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
async def test_confirmation_consumed_when_submit_result_unknown(monkeypatch):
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

    async def uid(context):
        return 123

    async def cookie(context):
        return "synthetic"

    monkeypatch.setattr(vouchers, "Generation", Job)
    monkeypatch.setattr(vouchers, "claimed", lambda *args: False)
    monkeypatch.setattr(vouchers, "reserve", lambda *args: calls.append("durable-claim"))
    monkeypatch.setattr(vouchers.ha_transport, "transport", lambda **kwargs: None)
    monkeypatch.setattr(vouchers.httpx, "AsyncClient", empty)
    client = SimpleNamespace(current_user_id=uid, cookie_header=cookie, _semaphore=empty,
                             timeout=1, config=SimpleNamespace(acct_id="fixture"))
    tool = vouchers.VoucherTool(client)
    ctx = OperatorContext("writer", "fixture", frozenset({"write"}))
    args = {"form_id": "AR_RECEIVEBILL", "bill_numbers": ["TEST-1"],
            "period": "2026.12", "scheme_name": "Fixture"}
    preview = await tool(args, ctx)
    assert preview["outcome"] == "preflight" and calls == []
    submit = {**args, "dry_run": False, "confirmation_code": preview["confirmation_code"]}
    result = await tool(submit, ctx)
    assert result["outcome"] == "unknown" and result["retry_write"] is False
    replay = await tool(submit, ctx)
    assert replay["outcome"] == "not_executed" and replay["retry_write"] is False
    assert calls == ["durable-claim", "mock-dialog"]
