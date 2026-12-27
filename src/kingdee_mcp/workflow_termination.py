"""Single-instance termination through Kingdee's own process manager."""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

import httpx
from . import dispatch, ha_store, ha_transport

from .access_log import record_upstream_status, upstream_request_headers
from .auth import AuthError
from .workflow import TASK_FORM, _identifier, _quote

TOOL = "kingdee_workflow_terminate_unaudit"
DESCRIPTION = (
    "流程管理中心：终止且反审核。仅对审核中(B)且唯一运行的流程执行，不是普通驳回。"
    "需金蝶原生权限。指定 form_id 及 bill_id、instance_id、instance_code 中至少一项。"
    "dry_run=true 仅预检；执行不可逆，失败、超时或结果不明禁止自动重试。"
)
SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["form_id"],
    "properties": {
        "form_id": {"type": "string", "description": "单据表单标识，例如 SAL_OUTSTOCK"},
        "bill_id": {"type": "string", "description": "单据 FID（正整数字符串）"},
        "instance_id": {"type": "string", "description": "运行实例内码 FProcInstId"},
        "instance_code": {"type": "string", "description": "完整运行实例编码 FNumber"},
        "opinion": {"type": "string", "maxLength": 1000, "description": "仅在金蝶弹出终止意见框时传入"},
        "dry_run": {"type": "boolean", "default": False, "description": "只读预检，不触发任何按钮"},
    },
}
_DYNAMIC = "Kingdee.BOS.ServiceFacade.ServicesStub.DynamicForm.DynamicFormService."
_PERMISSION = "Kingdee.BOS.ServiceFacade.ServicesStub.Permission.NewPermissionService.FuncPermissionAuth"
_QUERY = "Kingdee.BOS.WebApi.ServicesStub.DynamicFormService.ExecuteBillQuery"
_PROC = "WF_ProcInstBill"
_TERMINATE = "eb35b1470fb64fd4a9a53a58b9cf7182"
_UNAUDIT = "e4d6cdd9125a4ee5a32a4c27c12dadc9"
_INSTANCE_FIELDS = "FProcInstId,FNumber,FStatus,FOriginatorId,FTmpID"
_TASK_FIELDS = "FInstCode,FInstStatus,FObjectTypeId,FBILLNUMBER,FORGID,FTmpId,FOriginatorId"


class Refused(Exception):
    """Only fixed, non-sensitive messages may cross the MCP boundary."""


def require(ok, reason="金蝶返回格式异常"):
    if not ok:
        raise Refused(reason)


def one(items, reason):
    require(len(items) == 1, reason)
    return items[0]


def code(value):
    require(isinstance(value, str) and re.fullmatch(r"[\w.-]{1,128}", value), "单号或实例编码格式不支持")
    return value


@dataclass(frozen=True)
class Target:
    fid: str
    number: str
    pid: str
    instance: str
    org: str
    template: str
    originator: str


class ProcessManager:
    def __init__(self, client, context, http, cookie, args):
        self.client, self.context, self.http, self.cookie = client, context, http, cookie
        self.form = _identifier(args["form_id"], "form_id")
        self.fid = str(args.get("bill_id", ""))
        self.pid = _identifier(args["instance_id"], "instance_id") if "instance_id" in args else ""
        self.instance = code(args["instance_code"]) if "instance_code" in args else ""
        self.opinion = args.get("opinion", "").strip()
        require(self.fid or self.pid or self.instance, "至少需要一个单据或实例标识")
        require("bill_id" not in args or re.fullmatch("[1-9][0-9]{0,18}", self.fid), "bill_id 必须为正整数")
        require(len(self.opinion) <= 1000, "终止意见过长")
        self.target = None
        self.sent = False
        self.opinion_sent = False

    def check_authorization(self):
        check = getattr(self.client, "check", None)
        if check:
            check(self.context)
        if getattr(self.context, "check_grant", None):
            self.context.check_grant()

    async def post(self, endpoint, body, *, mutation=False):
        # Do not refresh a session mid-page, follow redirects or replay a POST.
        self.check_authorization()
        headers = {"Cookie": self.cookie}
        if mutation:
            if ha_store.enabled():
                if not self.sent and not dispatch.claim_termination(self.client.config.acct_id, self.target.pid):
                    raise ValueError("Workflow already attempted. Verify existing result; do not replay.")
                # The committed claim must survive even if authorization changed while it waited.
                dispatch.check_write_link()
                self.check_authorization()
            headers = upstream_request_headers("workflow_terminate_unaudit", headers,
                                               {"Id": self.target.fid}, form_id=self.form)
            self.sent = True
        response = await self.http.post(self.client.config.server_url.rstrip("/") + "/" +
                                        endpoint + ".common.kdsvc", json=body, headers=headers)
        if mutation:
            record_upstream_status(headers.get("X-Request-ID"), response.status_code)
        response.raise_for_status()
        result = response.json()
        return json.loads(result) if isinstance(result, str) else result

    async def query(self, form, fields, where, limit=2):
        payload = self.client.query_payload(form, fields, where, "", 0, limit)
        rows = await self.post(_QUERY, {"data": json.dumps(payload, ensure_ascii=False)})
        size = len(fields.split(","))
        require(isinstance(rows, list) and len(rows) <= limit and all(
            isinstance(row, list) and len(row) == size and
            all(type(v) in (int, str) for v in row) for row in rows
        ), "金蝶查询失败，检查表单、字段及数据权限")
        return [tuple(map(str, row)) for row in rows]

    async def bill(self, where):
        return one(await self.query(self.form, "FID,FBillNo,FDocumentStatus", where),
                   "未找到唯一可见单据，或表单不支持 FID/FBillNo")

    async def tasks(self, number):
        where = (f"FObjectTypeId={_quote(self.form)} AND FBILLNUMBER={_quote(number)} "
                 "AND FInstStatus='2'")
        rows = await self.query(TASK_FORM, _TASK_FIELDS, where, 201)
        require(len(rows) < 201, "流程关联行过多，无法确认唯一性")
        return set(rows)

    async def running(self, number):
        # Also detect a second running instance that has no currently visible task.
        rows = await self.query(_PROC, _INSTANCE_FIELDS,
                                "FStatus='2' AND FNumber LIKE " + _quote(number + "_%"), 51)
        require(len(rows) < 51, "同前缀实例过多")
        return [r for r in rows if r[1].startswith(number + "_")]

    async def locate(self):
        if self.fid:
            bill = await self.bill("FID=" + self.fid)
        else:
            condition = ("FProcInstId=" + _quote(self.pid) if self.pid else
                         "FNumber=" + _quote(self.instance))
            p = one(await self.query(_PROC, _INSTANCE_FIELDS, condition), "实例不存在或不唯一")
            require(p[2] == "2", "实例未在运行")
            links = await self.query(TASK_FORM, _TASK_FIELDS, "FInstCode=" + _quote(code(p[1])) +
                                     " AND FInstStatus='2'", 201)
            require(len(links) < 201)
            number = one(list({r[3] for r in links}), "无法关联唯一单据")
            bill = await self.bill("FBillNo=" + _quote(code(number)))
            require(bill[1] == number)
        fid, number, status = bill
        require(status == "B" and re.fullmatch("[1-9][0-9]{0,18}", fid), "单据不是审核中(B)")
        require(not self.fid or fid == self.fid, "单据内码不匹配")
        if self.fid:
            require(await self.bill("FBillNo=" + _quote(code(number))) == bill, "单据编号不唯一")
        link = one(list(await self.tasks(number)), "未找到唯一运行中的流程关联")
        instance, state, form, linked, org, template, originator = link
        require(form.casefold() == self.form.casefold() and linked == number and state == "2"
                and org.isdecimal() and int(org) > 0, "流程与单据或组织不一致")
        row = one(await self.running(number), "未找到唯一运行实例")
        pid = _identifier(row[0], "instance_id")
        require(row == (pid, code(instance), "2", originator, template)
                and (self.fid or row == p)
                and (not self.pid or pid == self.pid)
                and (not self.instance or instance == self.instance), "流程实例标识不匹配")
        return Target(fid, number, pid, instance, org, template, originator)

    async def permissions(self, target):
        for form, item in (("WF_ProcManager", _TERMINATE), (self.form, _UNAUDIT)):
            objects = json.dumps([{"Id": form, "IsDefaultAllowed": False}])
            result = await self.post(_PERMISSION, {"parameters": [None, objects, item]})
            rights = one(result, "无法确认金蝶权限")
            require(all(rights.get(k) is True for k in ("Passed", "PermissionAuth", "IsExistsPermissionAction"))
                    and any(str(o["Id"]) == target.org and o.get("ForbidStatus") != "B"
                            and any(a.get("InvName") == item and
                                    str(a.get("BusinessObjectId")).casefold() == form.casefold()
                                    for a in o["AllowAction"]) for o in rights["OrgActions"]),
                    "当前用户缺少该组织的流程终止或单据反审核权限")

    async def call(self, page, method, args, *, mutation=False):
        actions = await self.post(_DYNAMIC + "Call", {"parameters": [
            page["serviceName"], page["pageId"], method, args]}, mutation=mutation)
        require(isinstance(actions, list) and all(isinstance(a, dict) and a.get("actionname")
                not in (None, "ShowErrMsg", "showErrMsg") for a in actions), "金蝶页面操作被拒绝")
        return actions

    async def page(self, page, form, parent=None):
        is_list = form == _PROC
        service = "ListService" if is_list else "service500"
        require(page["formid"] == form and page["pageId"] and page["dbid"] == self.client.config.acct_id
                and page["serviceName"] == service
                and (not parent or page["parentPageId"] == parent["pageId"]), "页面关系或数据中心不匹配")
        url = page["loadUrl"]
        q = service_url(url, "FormMetaDataService", "GetListMetadata" if is_list else "GetFormMetaData", form)
        require(q.get("dbid") == [self.client.config.acct_id] and q.get("paramtype") == ["url"]
                and set(q) <= {"servicename", "methodname", "pageid", "paramtype", "paramdata",
                               "dbid", "lang", "layoutID", "ver"})
        meta = await self.post(_DYNAMIC + "CallByUrl", {"parameters": [url]})
        require(isinstance(meta, dict))
        if is_list:
            require(any(d.get("id") == "tbAbort" and d.get("text") == "终止且反审核"
                        for d in dictionaries(meta)), "未确认原生终止且反审核按钮")
        actions = await self.call(page, "LoadData", [])
        if is_list:
            self.require_abort(actions)
        return actions

    @staticmethod
    def require_abort(actions):
        btn = one([p for p in params(actions, "UpdateMainMenuStates") if p.get("key") == "tbAbort"],
                  "未找到原生按钮状态")
        require(btn.get("visible") is True and btn.get("disabled") is False, "金蝶按钮不可用")

    async def open_grid(self):
        root = "WF_ProcManager"
        manager = await self.post(_DYNAMIC + "Call", {"parameters": [
            "FormMetaDataService", root, "GetDynamicFormConfig",
            [{"formID": root, "FNumber": self.target.instance}]]})
        actions = await self.page(manager, root)
        frame = child_form(actions, "WF_ProcInstFrame")
        actions = await self.page(frame, "WF_ProcInstFrame", manager)

        # Keep the original manager's authorization checks, but never post or select
        # rows on its personalized grid. Even btnSearch can persist a user's filter.
        original = child_form(actions, _PROC)
        await self.page(original, _PROC, frame)
        options = {"formID": _PROC, "formType": "list", "parentPageId": frame["pageId"],
                   "isUseDefaultScheme": "true", "filterschemeid": "defaultSchemeID",
                   "FNumber": self.target.instance}
        page = await self.post(_DYNAMIC + "Call", {"parameters": [
            "FormMetaDataService", _PROC, "GetDynamicFormConfig", [options]]})
        require(isinstance(page, dict) and page.get("pageId") not in
                (manager["pageId"], frame["pageId"], original["pageId"])
                and page.get("layoutID") == original.get("layoutID"), "无法建立独立的流程列表")
        actions = await self.page(page, _PROC, frame)
        panel = quick_panel(actions)
        scheme = one([s for s in panel["SchemeList"] if s.get("Selected") is True],
                     "无法确认独立列表的默认方案")
        require(scheme.get("Name") == "默认方案" and
                all(r.get("Value") in (None, "") and str(r.get("Compare")) not in ("100", "52")
                    for r in panel["FilterRows"]), "流程列表仍有个人筛选，未操作用户方案")
        grid, url = one([p["args"][:2] for p in params(actions, "InvokeControlMethod")
                         if p.get("key") == "FLIST" and p.get("methodname") == "CreateDyanmicList"],
                        "流程列表无法初始化")
        q = service_url(url, "ListService", "GetEntryData", page["pageId"])
        require(q.get("paramtype") == ["json"] and len(q) == 4 and grid["indexKey"] == "FIDENTITYID")
        columns = [col.get("dataIndex", "").upper() for col in grid["columns"]]
        return page, url, columns

    async def verify_row(self, url, columns):
        # Ask for two rows so a non-unique match cannot be mistaken for a single target.
        payload = json.dumps(["FLIST", 0, 2, None], separators=(",", ":"))
        data = await self.post(_DYNAMIC + "CallByUrl", {"parameters": [url + "&paramdata=" + payload]})
        rows = data["rows"]
        require(isinstance(rows, list))
        require(rows, "流程管理中心未返回目标实例，请核对原生数据权限、列表筛选及实例状态")
        require(not data.get("selRows") and data.get("startrow") == 0, "流程页面已有选择或分页异常")
        require(len(rows) == 1 and data.get("rowcount") == 1, "流程精确查询未返回唯一实例")
        keys = ("FPROCINSTID", "FNUMBER", "FSTATUS", "FIDENTITYID")
        require(all(columns.count(k) == 1 for k in keys), "流程列表列定义不唯一")
        values = tuple(str(rows[0][columns.index(k)]) for k in keys)
        require(values == (self.target.pid, self.target.instance, "运行中", "1"), "实例行发生变化")

    async def prepare(self):
        self.target = await self.locate()
        await self.permissions(self.target)
        page, url, columns = await self.open_grid()
        await self.verify_row(url, columns)
        require(await self.locate() == self.target, "流程或单据已变化")
        await self.verify_row(url, columns)
        return page, 1

    async def execute(self, page, index):
        selection = {"FLIST": {"fieldKey": "FNumber", "row": index, "selRows": str(index),
                               "isClientNewRow": False, "clientNewRows": ""}}
        actions = await self.call(page, "MainBarItemClick", ["tbAbort", [{"_GetMessage_": False}, selection]])
        require(len(actions) == 1, "确认页面存在额外操作")
        prompt = one(params(actions, "showConfirm"), "未出现单条终止确认")
        require(prompt.get("option") == 1 and prompt.get("id") and re.fullmatch(
            r"终止操作仅针对运行中、挂起、暂停状态的流程实例有效，终止后将无法恢复到之前状态！"
            r"请确认是否继续对所选的\s*1\s*条流程实例进行终止？", prompt.get("msg", "")),
            "未确认仅终止一条流程")
        require(await self.locate() == self.target, "确认前目标发生变化")
        await self.permissions(self.target)
        reply = await self.call(page, "AfterConfirm", [prompt["id"], 1], mutation=True)
        dialogs = params(reply, "showDynamicForm")
        if dialogs:
            require(not params(reply, "showConfirm"))
            child = one(dialogs, "出现多个交互窗口")
            loaded = await self.page(child, "WF_DispositionInput", page)
            require(not params(loaded, "showConfirm") and not params(loaded, "showDynamicForm"))
            require(await self.locate() == self.target, "意见提交前目标发生变化")
            await self.permissions(self.target)
            data = [{"_GetMessage_": False}, {}, {"Key": "FDisposition", "Row": 0, "Value": self.opinion}]
            self.opinion_sent = bool(self.opinion)
            reply = await self.call(child, "MainBarItemClick", ["tbOK", data], mutation=True)
            if (child.get("closedActionId") and any(a["actionname"] == "closeForm" for a in reply)
                    and not params(reply, "showConfirm") and not params(reply, "showDynamicForm")):
                reply = await self.call(page, "FormClosedCallBack", [child["closedActionId"], False], mutation=True)
        messages = params(reply, "showConfirm") + params(reply, "showSimpleMessage")
        return (len(messages) == 1 and not params(reply, "showDynamicForm")
                and self.target.number in messages[0].get("msg", "")
                and "终止且反审核成功" in messages[0]["msg"] and not messages[0].get("id"))

    async def verify(self, result):
        t = self.target
        fid, number, status = await self.bill("FID=" + t.fid)
        require((fid, number) == (t.fid, t.number))
        result["FDocumentStatus"] = status
        records = set()
        for form in (_PROC, "WF_ProcInstHisBill"):
            records.update(await self.query(form, _INSTANCE_FIELDS, "FProcInstId=" + _quote(t.pid)))
        pid, instance, state, owner, template = one(list(records), "原实例回读异常")
        require((pid, instance, owner, template) == (t.pid, t.instance, t.originator, t.template))
        result["instance_status"] = state
        result["running"] = bool(await self.running(t.number) or await self.tasks(t.number))
        return status == "D" and state == "4" and not result["running"]


def child_form(actions, form):
    return one([p for p in params(actions, "showDynamicForm") if p.get("formid") == form],
               "未找到唯一流程管理子页面")


def quick_panel(actions):
    panel = one([p for p in params(actions, "UpdateControlStates") if p.get("key") == "FQKFILTERPANEL"],
                "无法确认金蝶快捷过滤状态")
    require(isinstance(panel.get("FilterRows"), list), "无法确认金蝶快捷过滤条件")
    return panel


def params(actions, name):
    return [p for action in actions if action["actionname"] == name for p in action["params"]]


def dictionaries(obj):
    if isinstance(obj, dict):
        yield obj
        obj = obj.values()
    elif not isinstance(obj, list):
        return
    for child in obj:
        yield from dictionaries(child)


def service_url(url, service, method, page_id):
    u = urlsplit(url)
    require(not u.scheme and not u.netloc and not u.fragment and u.path == "Service.aspx"
            and not any(c in url for c in "\r\n\\;"))
    q = parse_qs(u.query, keep_blank_values=True, strict_parsing=True)
    require(q.get("servicename") == [service] and q.get("methodname") == [method]
            and q.get("pageid") == [page_id] and all(len(values) == 1 for values in q.values()))
    return q


async def terminate(client, context, args, recent=None):
    result = {"success": False, "op": "workflow_terminate_unaudit", "retry_write": False,
              "outcome": "not_executed", "dry_run": args.get("dry_run", False)}
    manager = None
    try:
        require(type(result["dry_run"]) is bool, "dry_run 必须为布尔值")
        async with client._semaphore(), httpx.AsyncClient(
            timeout=client.timeout, follow_redirects=False, trust_env=False,
            transport=ha_transport.transport(http1=True, retries=0),
        ) as http:
            cookie = await client.cookie_header(context)
            manager = ProcessManager(client, context, http, cookie, args)
            page, index = await manager.prepare()
            t = manager.target
            result.update(form_id=manager.form, bill_id=t.fid, bill_number=t.number,
                          instance_id=t.pid, instance_code=t.instance)
            if result["dry_run"]:
                return dict(result, success=True, outcome="preflight", FDocumentStatus="B", instance_status="2")
            # Per-center guard under the workflow lock. Keep the marker on cancellation, too.
            if recent is not None:
                now = time.monotonic()
                for pid in [k for k, expiry in recent.items() if expiry <= now]:
                    del recent[pid]
                if t.pid in recent:
                    return dict(result, outcome="unknown", error={
                        "type": "duplicate", "message": "该实例近期已发出确认，请人工回查，禁止重试"})
            acknowledged = False
            try:
                try:
                    acknowledged = await manager.execute(page, index)
                finally:
                    if recent is not None and manager.sent:
                        recent[t.pid] = time.monotonic() + 600
            except AuthError:
                raise
            except Exception:
                if not manager.sent:
                    raise
            result.update(outcome="unknown", opinion_sent=manager.opinion_sent, acknowledged=acknowledged)
            verified = await manager.verify(result)
            if verified and acknowledged:
                return dict(result, success=True, outcome="terminated")
            result["error"] = {"type": "unverified", "message": "未同时确认成功响应及单据、实例状态，请人工核查，禁止自动重试"}
    except AuthError:
        raise
    except Exception as exc:
        if manager and manager.sent:
            result["outcome"] = "unknown"
        message = str(exc) if isinstance(exc, Refused) else "金蝶校验或调用失败，请核查权限、标识和状态"
        result["error"] = {"type": "unverified" if result["outcome"] == "unknown" else "preflight_failed",
                           "message": message + "；禁止自动重试"}
    return result
