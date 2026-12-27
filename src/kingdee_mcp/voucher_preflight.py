"""Read-only preflight and shared validation for receipt voucher generation."""
from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import date

from .access_log import record_upstream_status, upstream_request_headers
from .workflow import _quote
from .workflow_termination import Refused, one, params, require, service_url

TOOL = "kingdee_generate_vouchers"
RECEIPT = "AR_RECEIVEBILL"
WIZARD = "Bas_MakeBizVchWizard"
DESCRIPTION = ("收款单制证，默认只读预检。仅整批通过后返回确认码。取得用户对本批制证的明确授权后，"
               "传原参数、dry_run=false 和 confirmation_code，将真实生成业务和总账凭证。"
               "仅限单账簿当期一对一，禁止自动重试，未知结果请人工对账。")
SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["scheme_name", "form_id", "bill_numbers", "period"],
    "properties": {
        "scheme_name": {"type": "string", "description": "智能会计平台的凭证生成方案全名"},
        "form_id": {"type": "string", "enum": [RECEIPT]},
        "bill_numbers": {"type": "array", "items": {"type": "string"}, "minItems": 1,
                         "maxItems": 50, "uniqueItems": True, "description": "1 至 50 个明确的收款单号"},
        "period": {"type": "string", "description": "账簿当前期间，例如 2026.11"},
        "dry_run": {"type": "boolean", "default": True, "description": "false 会真实制证"},
        "confirmation_code": {"type": "string", "description": "整批通过后返回的短时一次性确认码"},
    },
}
_QUERY = "Kingdee.BOS.WebApi.ServicesStub.DynamicFormService.ExecuteBillQuery"
_STUB = "Kingdee.BOS.ServiceFacade.ServicesStub."
_PERM = _STUB + "Permission.NewPermissionService.FuncPermissionAuth"
_CALL = _STUB + "DynamicForm.DynamicFormService.Call"
_DATE_FIELDS = {"FDATE": "FDATE", "F_RYVT_DATE": "F_RYVT_Date"}


def validate(args):
    require(isinstance(args, dict) and not set(args).difference(SCHEMA["properties"]), "参数无效")
    dry = args.get("dry_run", True)
    require(type(dry) is bool, "dry_run 必须为布尔值")
    if dry:
        require("confirmation_code" not in args, "预检不接受确认码")
    else:
        token = args.get("confirmation_code")
        require(isinstance(token, str) and re.fullmatch("[A-Za-z0-9_-]{43}", token), "请先预检并确认制证")
    require(args.get("form_id") == RECEIPT, "仅支持收款单")
    numbers = args.get("bill_numbers")
    require(isinstance(numbers, list) and 1 <= len(numbers) <= 50 and
            all(isinstance(n, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,63}", n)
                and n.lower() != "all" for n in numbers) and
            len({n.upper() for n in numbers}) == len(numbers), "请传 1 至 50 个不重复的收款单号")
    name = args.get("scheme_name")
    require(isinstance(name, str) and re.fullmatch(r"[\w（）(). -]{1,80}", name)
            and name.strip() == name and name not in ("全部", "缺省方案"), "方案名称无效")
    period = args.get("period")
    require(isinstance(period, str) and re.fullmatch(r"[1-9]\d{3}\.(?:0?[1-9]|1[0-2])", period),
            "期间格式应为 YYYY.M 或 YYYY.MM")


def number(value):
    require(type(value) in (int, str) and re.fullmatch("[1-9][0-9]{0,18}", str(value)), "金蝶内码无效")
    return int(value)


def period_of(year, period):
    return f"{int(year):04d}.{int(period):02d}"


def day(value):
    return date.fromisoformat(str(value)[:10]) if value else None


def checked(value):
    return value is True or str(value) == "1"


class ReceiptCheck:
    def __init__(self, client, ctx, http, uid):
        self.client, self.ctx, self.http, self.uid = client, ctx, http, uid

    async def post(self, endpoint, payload):
        require(endpoint in (_QUERY, _PERM, _CALL, _CALL + "ByUrl"))
        if endpoint == _CALL:
            svc, _, event, args = payload["parameters"]
            require(event in ("GetDynamicFormConfig", "LoadData") or
                    (svc == "service100" and event == "TreeNodeClick" and args[0] == "FTREEVIEW") or
                    (svc == "service100" and event == "F7ButtonClick" and args[0] == "FBILLFILTER"))
        return await self._send(endpoint, payload)

    async def _send(self, endpoint, payload, *, action="voucher_preflight", refs=None):
        if getattr(self.client, "check", None):
            self.client.check(self.ctx)
        if getattr(self.ctx, "check_grant", None):
            self.ctx.check_grant()
        headers = upstream_request_headers(action, {}, refs or {}, form_id=RECEIPT)
        url = self.client.config.server_url.rstrip("/") + "/" + endpoint + ".common.kdsvc"
        response = await self.http.post(url, headers=headers, json=payload)
        record_upstream_status(headers.get("X-Request-ID"), response.status_code)
        result = response.raise_for_status().json()
        return json.loads(result) if isinstance(result, str) else result

    async def query(self, form, fields, where, limit=2):
        data = self.client.query_payload(form, fields, where, "", 0, limit + 1)
        rows = await self.post(_QUERY, {"data": json.dumps(data, ensure_ascii=False)})
        require(isinstance(rows, list) and len(rows) <= limit and all(
            isinstance(row, list) and len(row) == len(fields.split(",")) and
            all(not isinstance(v, (dict, list)) for v in row) for row in rows),
            f"{form} 查询异常、无权限或结果超限，不能判定为零条")
        return rows

    async def grants(self, form, key):
        objects = json.dumps([{"Id": form, "IsDefaultAllowed": False}])
        result = await self.post(_PERM, {"parameters": [None, objects, key]})
        auth = one(result, "无法确认金蝶功能权限")
        require(all(auth.get(k) is True for k in ("Passed", "PermissionAuth", "IsExistsPermissionAction")),
                "缺少金蝶收款单查看或出纳凭证生成权限")
        return {number(o["Id"]) for o in auth["OrgActions"] if o.get("ForbidStatus") not in ("B", 66)
                and any(a.get("InvName") == key and str(a.get("BusinessObjectId")).lower() == form.lower()
                        for a in o["AllowAction"])}

    async def scheme(self, name, period):
        scope = f"FName={_quote(name)} AND FSystemID='FINBI' AND (FIsShare=1 OR FUserId={self.uid})"
        rows = await self.query(WIZARD, "FID,FSelectBook,FACCTBOOKID,FACTIONTYPE,FDIsSelected,"
                                "FSOURCEBILLKEY,FGENERATETYPE", scope, 100)
        require(rows, "当前用户没有可见的同名智能会计平台方案")
        sid = one(list({number(r[0]) for r in rows}), "同名方案不唯一")
        books = {number(r[2]) for r in rows if checked(r[1])}
        book = one(list(books), "仅支持单个已选账簿")
        row = one([r for r in rows if checked(r[1]) and checked(r[4]) and r[5] == RECEIPT],
                  "方案未唯一选中收款单")
        require(str(row[3]) == "2" and str(row[6]) == "0", "仅支持同时生成业务和总账凭证、一对一模式")
        b = one(await self.query("BD_AccountBook", "FNumber,FAccountOrgId,FAcctTableID,FPeriodId,"
                                "FCurrentYear,FCurrentPeriod,FDocumentStatus,FForbidStatus",
                                f"FBOOKID={book}"), "账簿不存在或不可见")
        require(b[6:] == ["C", "A"], "账簿未审核或已禁用")
        current = period_of(b[4], b[5])
        require(current == period, f"请求期间不是账簿当前期间 {current}")
        start, end = one(await self.query("BD_ACCOUNTCALENDAR", "FPERIODSTARTDATE,FPERIODENDDATE",
                         f"FID={number(b[3])} AND FYEAR={int(b[4])} AND FPERIOD={int(b[5])}"),
                         "无法唯一确定账簿会计日历")
        require(day(start) <= day(end))
        return sid, book, str(b[0]), number(b[1]), number(b[2]), day(start), day(end)

    async def templates(self, table, book):
        rows = await self.query("BAS_VchTemplate",
                                "FBillNo,FVoucherDate,FAcctOrgID,FAccountBookId,FIsSysDate,FLastPeriodDay",
                                f"FSourceBill='AR_RECEIVEBILL' AND FIsBackData=0 AND FForbidStatus='A' "
                                f"AND FAcctTableId={table}", 100)
        matches = [r for r in rows if r[3] in ("", None, 0, "0") or str(r[3]) == str(book)]
        require(matches, "未找到可用的非备份收款单模板")
        fields = {str(r[1]).upper() for r in matches}
        require(len(fields) == 1 and fields <= _DATE_FIELDS.keys() and all(
                str(r[2]).upper() in ("FPAYORGID", "FSETTLEORGID") and not checked(r[4]) and
                not checked(r[5]) for r in matches), "模板日期或组织规则不一致或暂不支持")
        return _DATE_FIELDS[fields.pop()], sorted({str(r[0]) for r in matches})

    async def call(self, page, event, args):
        result = await self.post(_CALL, {"parameters": [page["serviceName"], page["pageId"], event, args]})
        require(isinstance(result, list) and all(a.get("actionname", "").lower() not in
                ("showerrmsg", "showconfirm", "showmessage") for a in result), "金蝶原生选单校验失败")
        return result

    async def metadata(self, page, form, service):
        db = self.client.config.acct_id
        require(page["formid"] == form and page["serviceName"] == service and page["pageId"]
                and page["dbid"] == db, "原生页面身份不匹配")
        method = "GetListMetadata" if form == RECEIPT else "GetFormMetaData"
        q = service_url(page["loadUrl"], "FormMetaDataService", method, form)
        require(q.get("dbid") == [db] and q.get("paramtype") == ["url"] and
                set(q) <= {"dbid", "pageid", "methodname", "servicename", "paramdata", "paramtype",
                           "layoutID", "ver", "lang"})
        meta = await self.post(_CALL + "ByUrl", {"parameters": [page["loadUrl"]]})
        require(isinstance(meta, dict))
        return meta

    async def load(self, page, form, service):
        await self.metadata(page, form, service)
        return await self.call(page, "LoadData", [])

    async def candidates(self, name, sid, book_no, period, requested):
        # Read the scheme tree and the receipt F7 list only. Never submit a selection
        # or invoke a generation, preview, close, or save action.
        page = await self.post(_CALL, {"parameters": ["FormMetaDataService", WIZARD,
                               "GetDynamicFormConfig", [{"formID": WIZARD, "formType": "bill",
                               "SubSysId": "FINBI", "SubSystemID": "FINBI"}]]})
        data = await self.load(page, WIZARD, "service100")
        tree = one([p for p in params(data, "UpdateControlStates") if p.get("key") == "FTREEVIEW"],
                   "未读取到凭证生成方案树")
        node = one([n for n in tree["RootNode"]["children"] if n.get("text") == name], "原生方案不唯一")
        require(str(node["id"]) == str(sid), "方案内码不匹配")
        result = await self.call(page, "TreeNodeClick", ["FTREEVIEW",
                                 json.dumps({"selids": "", "curid": str(sid)}), []])

        def grid(key):
            return one([p["data"]["rows"] for p in params(result, "UpdateControlStates")
                        if p["key"] == key], "方案未返回预期表格")

        book = one([r for r in grid("FENTITY") if checked(r[1])], "原生页面未唯一选中账簿")
        require(str(book[2][1]) == book_no and period_of(*book[5].split(".")) == period
                and str(book[6]) == "2", "原生账簿或期间不一致")
        source = one([r for r in grid("FSUBENTITY") if checked(r[1]) and r[2][1] == RECEIPT],
                     "原生收款单来源不唯一")
        require(source[4] == "全部" and str(source[5]) == "0" and type(source[0]) is int
                and 0 <= source[0] < len(grid("FSUBENTITY")) and grid("FSUBENTITY")[source[0]] == source,
                "方案不是一对一或已有选单范围")
        result = await self.call(page, "F7ButtonClick", ["FBILLFILTER", "", source[0], []])
        child = one(params(result, "showDynamicForm"), "未打开收款单选单页")
        require(child["parentPageId"] == page["pageId"], "选单父页不匹配")
        actions = await self.load(child, RECEIPT, "ListService")
        panels = [p for p in params(actions, "UpdateControlStates") if p.get("key") == "FQKFILTERPANEL"]
        for panel in panels:
            require(all(r.get("Value") in (None, "") and str(r.get("Compare")) not in ("100", "52")
                        for r in panel["FilterRows"]), "原生选单页有个人快捷条件，无法确认完整候选范围")
        spec, url = one([p["args"][:2] for p in params(actions, "InvokeControlMethod")
                         if p.get("key") == "FLIST" and p.get("methodname") == "CreateDyanmicList"],
                        "未读取到原生收款单列表")
        q = service_url(url, "ListService", "GetEntryData", child["pageId"])
        require(len(q) == 4 and q["paramtype"] == ["json"])
        cols = [str(c.get("dataIndex")).upper() for c in spec["columns"]]
        require(cols.count("FID") == cols.count("FBILLNO") == 1)
        found = set()
        for offset in range(0, 2000, 100):
            param = json.dumps(["FLIST", offset, 100, None], separators=(",", ":"))
            data = await self.post(_CALL + "ByUrl", {"parameters": [url + "&paramdata=" + param]})
            rows = data["rows"]
            require(isinstance(rows, list) and len(rows) <= 100 and data.get("startrow", 0) == offset)
            for row in rows:
                key = (number(row[cols.index("FID")]), row[cols.index("FBILLNO")])
                if key in requested:
                    found.add(key)
            total = data.get("rowcount", -1)
            require(type(total) is int and (total == -1 or total >= offset + len(rows)))
            if len(rows) < 100 and total > offset + len(rows) and found != requested:
                raise Refused("原生列表分页不完整，无法判断全部候选")
            if len(found) == len(requested) or total == offset + len(rows) or (total == -1 and len(rows) < 100):
                return found
        raise Refused("原生候选列表未完整读取，不能判定未命中")

    async def vouchers(self, book, requested):
        linked = defaultdict(list)
        if not requested:
            return linked
        ids = ",".join(str(i) for i, _ in requested)
        rows = await self.query("BAS_BusinessVoucher",
                                "FSourceBillID,FSourceBillNo,FVoucherID,FGLVoucherID,FYEAR,FPERIOD,FExStatus",
                                f"FSourceBillKey='AR_RECEIVEBILL' AND FAccountBookID={book} "
                                f"AND FInvalid=0 AND FSourceBillID IN ({ids})", 500)
        gl_ids = {number(r[3]) for r in rows if r[3] not in ("", None, 0, "0")}
        states = {}
        if gl_ids:
            keys = ",".join(map(str, sorted(gl_ids)))
            gl = await self.query("GL_VOUCHER", "FVOUCHERID,FInvalid,FYEAR,FPERIOD",
                                  f"FAccountBookID={book} AND FVOUCHERID IN ({keys})", len(gl_ids))
            states = {number(i): (str(invalid), period_of(y, p)) for i, invalid, y, p in gl}
            require(len(states) == len(gl) and states.keys() <= gl_ids, "总账凭证回读异常")
        for i, no, biz, gl_id, year, period, abnormal in rows:
            key = (number(i), no)
            require(key in requested, "业务凭证关联与收款单不一致")
            item = {"business_id": number(biz), "period": period_of(year, period),
                    "business_valid": abnormal is False or str(abnormal) == "0"}
            if gl_id not in ("", None, 0, "0"):
                invalid, gl_period = states.get(number(gl_id), (None, None))
                item.update(gl_id=number(gl_id), gl_period=gl_period, gl_verified=invalid == "0")
            linked[key].append(item)
        return linked

    async def run(self, args):
        name, numbers = args["scheme_name"], args["bill_numbers"]
        period = period_of(*args["period"].split("."))
        visible = await self.grants(RECEIPT, "6e44119a58cb4a8e86f6c385e14a17ad")
        cash = await self.grants(WIZARD, "CreateVoucher_Cash")
        require(visible & cash, "收款单查看和出纳制证权限没有共同组织")
        sid, book, book_no, org, table, start, end = await self.scheme(name, period)
        require(org in cash, "无账簿核算组织的出纳制证权限")
        self.scheme_id, self.book_id, self.org, self.table = sid, book, org, table
        field, templates = await self.templates(table, book)
        keys = "FID,FBillNo,FDATE,FDOCUMENTSTATUS,FCancelStatus,FPAYORGID,FSETTLEORGID"
        if field != "FDATE":
            keys += "," + field
        rows = await self.query(RECEIPT, keys, "FBillNo IN (" + ",".join(map(_quote, numbers)) + ")",
                                len(numbers) * 2)
        by_no = defaultdict(list)
        for r in rows:
            require(r[1] in numbers, "收款单号与请求不一致")
            by_no[r[1]].append(r)
        receipts = {}
        items = []
        for no in numbers:
            reasons = []
            item = {"bill_number": no, "reasons": reasons}
            items.append(item)
            if len(by_no[no]) != 1:
                reasons.append("ambiguous" if by_no[no] else "missing_or_invisible")
                continue
            row = by_no[no][0]
            if number(row[5]) not in visible & cash or number(row[5]) != org or number(row[6]) != org:
                reasons.append("organization_not_covered")
                continue
            fid = number(row[0])
            require(fid not in receipts, "收款单内码重复")
            receipts[fid] = no
            value = day(row[2] if field == "FDATE" else row[7])
            item.update(bill_id=fid, business_date=str(day(row[2])), document_status=row[3],
                        voucher_date=value.isoformat() if value else None)
            if row[3] != "C":
                reasons.append("not_audited")
            if row[4] != "A":
                reasons.append("cancelled_or_unknown")
            if not value:
                reasons.append("no_voucher_date")
            elif not start <= value <= end:
                reasons.append("outside_period")
        requested = set(receipts.items())
        links = await self.vouchers(book, requested)
        found = await self.candidates(name, sid, book_no, period, requested) if requested else set()
        for item in items:
            if "bill_id" not in item:
                continue
            key = (item["bill_id"], item["bill_number"])
            item.update(vouchers=links[key], in_native_list=key in found)
            for link in links[key]:
                reason = ("business_exception" if not link["business_valid"] else
                          "already_generated" if link.get("gl_verified") else
                          "gl_unverified" if "gl_id" in link else "business_voucher_exists")
                if reason not in item["reasons"]:
                    item["reasons"].append(reason)
            if key not in found:
                item["reasons"].append("not_in_native_list")
        for item in items:
            item["eligible"] = not item["reasons"]
        eligible = sum(item["eligible"] for item in items)
        return dict(success=True, dry_run=True, generated=False, scheme_name=name, book_number=book_no,
                    period=period, period_start=start.isoformat(), period_end=end.isoformat(),
                    form_id=RECEIPT, voucher_date_field=field, template_candidates=templates,
                    requested_count=len(items), eligible_count=eligible, all_eligible=eligible == len(items),
                    results=items)
