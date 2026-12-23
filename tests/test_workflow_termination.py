"""All workflow mutations here use an in-memory Kingdee transport."""
import asyncio
import json
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock

import httpx
import pytest

from kingdee_mcp.auth import OperatorContext
from kingdee_mcp.access_log import UpstreamAudit, current_upstream_audit
from kingdee_mcp.kingdee_client import KingdeeWebAPIClient
from kingdee_mcp.light_tools import build_core_read_tools
from kingdee_mcp.mcp_lite import KingdeeLiteApplication, tool_allowed
from kingdee_mcp.workflow_termination import TOOL
from tests.test_lightweight_mcp import service_config, transport_config

ARGS = {"form_id": "SAL_OUTSTOCK", "bill_id": "75"}
CODE = "TEST01_20261223120000"
CTX = OperatorContext("test", "test", frozenset({"write"}))


def action(name, *items):
    return {"actionname": name, "params": list(items)}


def page(form, parent=None):
    method = "GetListMetadata" if form == "WF_ProcInstBill" else "GetFormMetaData"
    return dict(formid=form, parentPageId=parent, pageId=form + "-page", dbid="acct",
                serviceName="ListService" if form == "WF_ProcInstBill" else "service500",
                loadUrl=f"Service.aspx?servicename=FormMetaDataService&methodname={method}&pageid={form}&dbid=acct&paramtype=url")


class ERP:
    fault = ""
    status = "B"
    state = "2"
    grid_reads = 0
    confirm = 0
    clicks = 0
    calls = 0
    opinion = None

    async def handle(self, req):
        self.calls += 1
        assert req.headers["Cookie"] == "mock=private"
        assert req.url.host == "kingdee.example"
        body = json.loads(req.content)
        name = req.url.path.split(".")[-3]
        await asyncio.sleep(0)
        return httpx.Response(200, json=self.reply(name, body))

    def reply(self, method, body):
        f = self.fault
        if method == "ExecuteBillQuery":
            data = json.loads(body["data"])
            form = data["FormId"]
            if form == "SAL_OUTSTOCK":
                return [[75, "TEST01", "C" if self.clicks and f == "changed" else self.status]]
            if form == "WF_AssignmentBill_ProcManage":
                if self.state == "4":
                    return []
                link = [CODE, "2", "SAL_OUTSTOCK", "TEST01", 12, 9, 88]
                if f == "different_org":
                    link[4] = 99
                return [link, link]
            assert form in {"WF_ProcInstBill", "WF_ProcInstHisBill"}
            if self.state == "4" and form == "WF_ProcInstBill":
                return []
            if f == "missing_history" and form == "WF_ProcInstHisBill":
                return []
            rec = ["inst", CODE, self.state, 88, 9]
            return [rec, rec] if f == "duplicate" else [rec]
        p = body["parameters"]
        if method == "FuncPermissionAuth":
            form = json.loads(p[1])[0]["Id"]
            item = {"SAL_OUTSTOCK": "e4d6cdd9125a4ee5a32a4c27c12dadc9",
                    "WF_ProcManager": "eb35b1470fb64fd4a9a53a58b9cf7182"}[form]
            assert p[2] == item
            grant = dict(BusinessObjectId=form, InvName=item)
            return [dict(Passed=f != "denied", PermissionAuth=True, IsExistsPermissionAction=True,
                         OrgActions=[dict(Id=12, AllowAction=[grant], ForbidStatus="A")])]
        if method == "CallByUrl":
            q = parse_qs(urlsplit(p[0]).query)
            if q["servicename"] == ["FormMetaDataService"]:
                return {"items": [dict(id="tbAbort", text="仅终止" if f == "label" else "终止且反审核")]}
            self.grid_reads += 1
            offset = json.loads(q["paramdata"][0])[1]
            if f == "pages" and not offset:
                return dict(startrow=0, rows=[[str(i), "other", "运行中", i] for i in range(1, 251)])
            pid = "wrong" if self.grid_reads > 1 and f == "shift" else "inst"
            return dict(startrow=offset, selRows="1" if f == "preselected" else "",
                        rows=[[pid, CODE, "运行中", str(offset+1)]])
        assert method == "Call"
        svc, key, event, args = p
        if event == "GetDynamicFormConfig":
            return page("WF_ProcManager")
        if event == "LoadData":
            if key == "WF_DispositionInput-page":
                return []
            if svc != "ListService":
                form = "WF_ProcInstFrame" if key == "WF_ProcManager-page" else "WF_ProcInstBill"
                return [action("showDynamicForm", page(form, "other" if f == "parent" else key))]
            cols = ["FPROCINSTID", "FNUMBER", "FSTATUS", "FIDENTITYID"]
            grid = dict(indexKey="FIDENTITYID", columns=[{"dataIndex": col} for col in cols])
            url = "Service.aspx?servicename=ListService&methodname=GetEntryData&pageid=" + key + "&paramtype=json"
            if f == "url":
                url += "&methodname=Other"
            return [action("UpdateMainMenuStates", dict(key="tbAbort", visible=True, disabled=f == "hidden")),
                    action("InvokeControlMethod", dict(key="FLIST", methodname="CreateDyanmicList", args=[grid, url]))]
        if event == "MainBarItemClick" and args[0] == "tbAbort":
            self.clicks += 1
            assert args[1][0] == {"_GetMessage_": False}
            assert args[1][1]["FLIST"]["selRows"] == ("251" if f == "pages" else "1")
            count = 2 if f == "two" else 1
            prompt = f"终止操作仅针对运行中、挂起、暂停状态的流程实例有效，终止后将无法恢复到之前状态！请确认是否继续对所选的 {count} 条流程实例进行终止？"
            return [action("showConfirm", dict(option=1, msg=prompt, id="dialog"))]
        if event == "AfterConfirm":
            self.confirm += 1
            assert args == ["dialog", 1] and self.confirm == 1
            if f == "opinion":
                return [action("showDynamicForm", page("WF_DispositionInput", key))]
            if f == "timeout":
                raise httpx.ReadTimeout("mock=private")
        else:
            assert event == "MainBarItemClick" and key == "WF_DispositionInput-page" and args[0] == "tbOK"
            self.opinion = args[1][2]["Value"]
        self.status, self.state = ("B" if f == "partial" else "D"), "4"
        if f == "lost_reply":
            raise httpx.ReadTimeout("mock=private")
        return [action("showConfirm", dict(msg="单据编号为“TEST01”的销售订单，终止且反审核成功！", option=0))]


@pytest.fixture
def erp(monkeypatch):
    erp = ERP()
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kw: httpx.MockTransport(erp.handle))
    erp.client = KingdeeWebAPIClient(service_config())
    erp.client.cookie_header = AsyncMock(return_value="mock=private")
    erp.run = build_core_read_tools(erp.client)[TOOL].handler
    return erp


def test_catalog(erp):
    app = KingdeeLiteApplication(service_config(), transport_config(auth_disabled=True), client=erp.client)
    try:
        for role in ("read", "core", "full-read", "ops"):
            actor = OperatorContext("t", "t", frozenset({role}))
            assert not tool_allowed(TOOL, actor.allowed_tools)
            assert TOOL not in {s["name"] for s in app.list_tools(actor)}
            assert app.call_tool(TOOL, ARGS, actor)["isError"]
        assert TOOL in {s["name"] for s in app.list_tools(CTX)}
        for bad in ({"dry_run": "false"}, {"bill_id": True}, {"url": "elsewhere"}):
            assert app.call_tool(TOOL, {**ARGS, **bad}, CTX)["isError"]
        assert not erp.calls
        assert not app.call_tool(TOOL, {**ARGS, "dry_run": True}, CTX)["isError"]
        assert erp.clicks == 0
    finally:
        app.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["pages", "opinion", ""])
async def test_combined(erp, fault):
    erp.fault = fault
    key, value = {"pages": ("instance_id", "inst"), "opinion": ("instance_code", CODE),
                  "": ("bill_id", "75")}[fault]
    audit = UpstreamAudit("trace", b"a"*32)
    token = current_upstream_audit.set(audit)
    try:
        result = await erp.run({"form_id": "SAL_OUTSTOCK", key: value, "opinion": "private reason"}, CTX)
    finally:
        current_upstream_audit.reset(token)
    assert result["success"] and result["instance_status"] == "4" and result["FDocumentStatus"] == "D"
    assert erp.confirm == 1 and not result["retry_write"]
    assert erp.opinion == ("private reason" if fault == "opinion" else None)
    assert audit.events[0]["action"] == "workflow_terminate_unaudit"
    assert audit.events[0]["bill_refs"]["id"] == [audit.fingerprint("id", "75")]
    assert "private" not in str(audit.events) + str(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["denied", "different_org", "duplicate", "parent", "label", "hidden",
                                   "url", "shift", "preselected", "two", "changed"])
async def test_refuse(erp, fault):
    erp.fault = fault
    result = await erp.run(ARGS, CTX)
    assert not result["success"] and not erp.confirm
    assert erp.clicks == int(fault in ("two", "changed"))


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["timeout", "lost_reply", "partial", "missing_history"])
async def test_never_resend(erp, fault):
    erp.fault = fault
    result = await erp.run(ARGS, CTX)
    assert erp.confirm == 1 and not result["success"]
    assert result["outcome"] == "unknown" and not result["retry_write"]
    assert "private" not in str(result)
    if fault == "lost_reply":
        assert result["FDocumentStatus"] == "D" and result["instance_status"] == "4"


@pytest.mark.asyncio
async def test_identifiers_and_concurrency(erp):
    for args in ({"form_id": "SAL_OUTSTOCK"}, {**ARGS, "instance_code": "other"},
                 {**ARGS, "bill_id": "1 OR 1=1"}, {**ARGS, "instance_id": "not-it"}):
        assert not (await erp.run(args, CTX))["success"]
    assert not erp.clicks
    results = await asyncio.gather(*(erp.run(ARGS, CTX) for _ in range(3)))
    assert sum(r["success"] for r in results) == 1
    assert erp.confirm == 1


@pytest.mark.asyncio
async def test_timeout_guards_other_operator_but_allows_readback(erp):
    erp.fault = "timeout"
    assert (await erp.run(ARGS, CTX))["outcome"] == "unknown"
    other = OperatorContext("another", "another", frozenset({"write"}))
    result = await erp.run(ARGS, other)
    assert result["error"]["type"] == "duplicate"
    assert (await erp.run({**ARGS, "dry_run": True}, other))["outcome"] == "preflight"
    assert erp.clicks == erp.confirm == 1


@pytest.mark.asyncio
async def test_session_lost_on_confirmation(erp):
    def expired(method, body):
        if method == "Call" and body["parameters"][2] == "AfterConfirm":
            erp.confirm += 1
            return {"Result": {"ResponseStatus": {"IsSuccess": False, "Errors": [{"Message": "会话已过期"}]}}}
        return original(method, body)

    original = erp.reply
    erp.reply = expired
    result = await erp.run(ARGS, CTX)
    assert result["outcome"] == "unknown" and result["FDocumentStatus"] == "B"
    assert erp.confirm == 1 and erp.client.cookie_header.await_count == 1


@pytest.mark.asyncio
async def test_revocation_stops_confirmation(erp):
    from kingdee_mcp.auth import AuthError

    def check(actor):
        if erp.clicks:
            raise AuthError("revoked")
    erp.client.check = check
    with pytest.raises(AuthError):
        await erp.run(ARGS, CTX)
    assert erp.clicks == 1 and erp.confirm == 0
