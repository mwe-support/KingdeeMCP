"""One-shot Kingdee receipt generation, using the same session as the preflight."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import sqlite3
from . import ha_store, query_policy
import time
from contextlib import closing
from pathlib import Path

import httpx
from . import ha_transport

from .auth import AuthError
from .voucher_preflight import (
    RECEIPT, ReceiptCheck, Refused, _CALL, number, one, params, period_of,
    require, service_url, validate,
)
from .workflow_termination import dictionaries

_DIALOG = "GL_VoucherGeneService"
_PROGRESS = "GL_BuildVoucherProgress"
_TTL = 300


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def claims_path():
    directory = os.environ.get("STATE_DIRECTORY")
    require(directory and os.path.isabs(directory) and ":" not in directory, "缺少持久化防重目录")
    root = Path(directory)
    require(root.is_dir() and root.stat().st_uid == os.geteuid() and not root.stat().st_mode & 0o077,
            "防重目录权限不符合要求")
    return root / "voucher-claims.sqlite3"


def claimed(account, book, receipts):
    if ha_store.enabled():
        refs = [digest([account, book, RECEIPT, fid]) for fid in receipts]
        with ha_store.connect() as db:
            return bool(db.execute("SELECT 1 FROM claims WHERE ref=ANY(?) LIMIT 1",(refs,)).fetchone())
    path = claims_path()
    if not path.exists():
        return False
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        refs = [digest([account, book, RECEIPT, fid]) for fid in receipts]
        marks = ",".join("?" for _ in refs)
        return bool(db.execute(f"SELECT 1 FROM claims WHERE ref IN ({marks}) LIMIT 1", refs).fetchone())


def reserve(account, book, receipts):
    """Commit the entire batch before dispatch. Unknown outcomes must survive a restart."""
    if ha_store.enabled():
        try:
            with ha_store.connect(True) as db:
                db.reserve([(digest([account, book, RECEIPT, fid]), int(time.time())) for fid in receipts])
        except sqlite3.IntegrityError:
            raise Refused("Already claimed. Do not repeat this write.") from None
        return
    with closing(sqlite3.connect(claims_path(), timeout=2)) as db:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("CREATE TABLE IF NOT EXISTS claims (ref TEXT PRIMARY KEY, created INTEGER NOT NULL)")
        try:
            with db:
                db.executemany("INSERT INTO claims VALUES (?,?)",
                               [(digest([account, book, RECEIPT, fid]), int(time.time())) for fid in receipts])
        except sqlite3.IntegrityError:
            raise Refused("本批有已提交或结果待核实的单据，禁止重发，请人工核对") from None


def control(actions, key):
    return one([p for p in params(actions, "UpdateControlStates") if p.get("key") == key],
               "未找到唯一原生控件")


def require_clean(actions):
    require(isinstance(actions, list) and all(isinstance(x, dict) and x.get("actionname")
            and x["actionname"].lower() not in ("showerrmsg", "showconfirm", "showmessage",
                                                "showsimplemessage", "closeform") for x in actions),
            "金蝶提示异常或需人工处理，已停止")
    return actions


class Generation(ReceiptCheck):
    started = False

    async def snapshot(self, result):
        self.receipts = {r["bill_id"]: r["bill_number"] for r in result["results"]}
        self.ids = ",".join(str(number(i)) for i in sorted(self.receipts))
        self.period = result["period"]
        self.book_no = result["book_number"]
        versions = await self.versions()
        by_id = {number(row[0]): row for row in versions[0]}
        for item in result["results"]:
            row = by_id[item["bill_id"]]
            require(row[9] is not None and row[10], "无法确认实收金额或币别")
            item.update(received_amount=row[9], currency=row[10])
        identity = [self.ctx.operator, self.ctx.kingdee_username, self.uid,
                    getattr(self.ctx, "binding_version", None), getattr(self.ctx, "center_id", None),
                    self.client.config.acct_id, self.scheme_id, self.book_id, self.org, self.table]
        return digest([identity, result, versions])

    async def versions(self):
        rows = await self.query(RECEIPT, "FID,FBillNo,FModifyDate,FApproveDate,FDate,FDocumentStatus,"
                                "FCancelStatus,FPAYORGID,FSETTLEORGID,FREALRECAMOUNTFOR,FCURRENCYID.FNumber",
                                f"FID IN ({self.ids})", len(self.receipts))
        require({number(r[0]): r[1] for r in rows} == self.receipts and
                all(r[2] and r[3] and r[5:7] == ["C", "A"] and number(r[7]) == self.org == number(r[8])
                    for r in rows), "收款单版本或状态不符")
        templates = await self.query("BAS_VchTemplate", "FBillNo,FModifyDate,FVoucherDate,FAcctOrgID",
                                     f"FSourceBill='AR_RECEIVEBILL' AND FIsBackData=0 AND FForbidStatus='A' "
                                     f"AND FAcctTableID={self.table}", 100)
        require(templates, "模板不存在")
        return [sorted(rows), sorted(templates, key=lambda r: str(r[0]))]

    async def event(self, page, name, args, operation=None):
        payload = {"parameters": [page["serviceName"], page["pageId"], name, args]}
        if operation:
            require((operation, page["formid"], name) in (
                ("voucher_generate", _DIALOG, "ButtonClick"), ("voucher_start", _PROGRESS, "LoadData")))
        reply = await self._send(_CALL, payload, action=operation or "voucher_preflight",
                                 refs={"Ids": list(self.receipts)})
        return require_clean(reply)

    async def exact_list(self):
        opts = dict(formID=RECEIPT, formType="list", isUseDefaultScheme="true",
                    filterschemeid="defaultSchemeID", listfilterstringfromclient=f"FID IN ({self.ids})")
        page = await self.post(_CALL, {"parameters": ["FormMetaDataService", RECEIPT,
                                                       "GetDynamicFormConfig", [opts]]})
        actions = await self.load(page, RECEIPT, "ListService")
        button = one([p for p in params(actions, "UpdateMainMenuStates")
                      if p.get("key") == "VoucherGenerateService"], "未找到生成凭证按钮")
        require(button.get("visible") is True and button.get("disabled") is False, "金蝶制证按钮不可用")
        spec, url = one([p["args"][:2] for p in params(actions, "InvokeControlMethod")
                         if p.get("key") == "FLIST" and p.get("methodname") == "CreateDyanmicList"],
                        "收款单列表无效")
        q = service_url(url, "ListService", "GetEntryData", page["pageId"])
        require(len(q) == 4 and q["paramtype"] == ["json"])
        cols = [str(c.get("dataIndex")).upper() for c in spec["columns"]]
        fields = ("FID", "FBILLNO", "FDOCUMENTSTATUS", "FIDENTITYID")
        require(all(cols.count(k) == 1 for k in fields))
        param = json.dumps(["FLIST", 0, len(self.receipts)+1, None], separators=(",", ":"))
        data = await self.post(_CALL+"ByUrl", {"parameters": [url+"&paramdata="+param]})
        rows = data["rows"]
        require(not data.get("selRows") and data.get("startrow") == 0 and
                data.get("rowcount") == len(rows) == len(self.receipts), "父列表未精确限定指定单据")
        selected = {}
        for index, row in enumerate(rows, 1):
            fid, no, status, line = (row[cols.index(k)] for k in fields)
            require(status == "已审核" and str(line) == str(index), "收款单行状态异常")
            selected[number(fid)] = no
        require(selected == self.receipts, "父列表单据与预检不一致")
        return page

    async def child(self, actions, parent, form):
        child = one(params(actions, "showDynamicForm"), "未打开唯一制证子页")
        require(child["parentPageId"] == parent["pageId"] and child["pageId"] != parent["pageId"],
                "子页与当前批次不匹配")
        meta = await self.metadata(child, form, "service500")
        return child, meta

    def book_row(self, actions, cols):
        table = control(actions, "FENTITY")["data"]
        rows = table["rows"]
        require(table.get("pageindex") == 1 and table.get("rowcount") == len(rows)
                and not table.get("isSplitPage"), "无法确认全部账簿选项")
        selected = []
        for i, row in enumerate(rows):
            require(row[0] == i and type(row[1]) is bool and len(row) >= len(cols))
            if row[2][1] == self.book_no:
                selected.append(row)
            else:
                require(not row[1], "制证窗口还选中了其他账簿")
        row = one(selected, "目标账簿未唯一显示")
        require(period_of(*row[3].split(".")) == self.period and str(row[4]) == "2",
                "制证窗口期间或执行方式不符")
        return row

    async def prepare(self):
        parent = await self.exact_list()
        selection = {"FLIST": dict(fieldKey="FBillNo", row=1, isClientNewRow=False, clientNewRows="",
                                    selRows=",".join(str(i) for i in range(1, len(self.receipts)+1)))}
        opened = await self.event(parent, "MainBarItemClick",
                                  ["VoucherGenerateService", [{"_GetMessage_": False}, selection]])
        dialog, meta = await self.child(opened, parent, _DIALOG)
        grid = one([x for x in dictionaries(meta) if x.get("id") == "FENTITY"
                    and x.get("xtype") == "kdgrid"], "账簿表格不唯一")
        cols = [x.get("dataIndex") for x in grid["columns"]]
        require(cols[:6] == ["FIndex", "FSELECTBOOK", "FACCTBOOKID", "FPERIOD", "FACTIONTYPE",
                             "FGENERATETYPE"], "账簿列定义已变化")
        require(any(x.get("id") == "FVOUCHERGENE" and x.get("text") == "凭证生成"
                    and x.get("xtype") == "kdbutton" for x in dictionaries(meta)))
        actions = await self.call(dialog, "LoadData", [])
        btn = control(actions, "FVOUCHERGENE")
        require(btn.get("visible") is True and btn.get("disabled") is False, "制证操作不可用")
        for key in ("FISBUILDBYSCHEME", "FISAUTOFILLPERIOD"):
            require(control(actions, key).get("value") is False, "整表制证或自动填期已开启，已停止")
        row = self.book_row(actions, cols)
        # Edit only the transient dialog. Never close it via BeforeClosed (saves preferences).
        for field, value, old in (("FGENERATETYPE", "0", row[5]), ("FSELECTBOOK", True, row[1])):
            if value != old:
                changes = await self.event(dialog, "UpdateValue", [field, value, row[0], []])
                require(not changes, "制证参数联动变化，请人工检查")
        current = await self.event(dialog, "EntryGotoPage", ["FENTITY", 1, []])
        verified = self.book_row(current, cols)
        require(verified[0] == row[0] and verified[1] is True and str(verified[5]) == "0",
                "未确认指定账簿的一对一制证方式")
        return dialog

    async def submit(self, dialog):
        # The button builds the server-side operation. Loading its progress page starts it.
        reply = await self.event(dialog, "ButtonClick", ["FVOUCHERGENE", "", []], "voucher_generate")
        progress, _ = await self.child(reply, dialog, _PROGRESS)
        self.started = True
        await self.event(progress, "LoadData", [], "voucher_start")

    async def readback(self, result):
        rows = result["results"]
        for item in rows:
            item.pop("eligible", None)
            item["outcome"] = "unknown"
        for delay in (0, 0.5, 1, 2, 3):
            if delay:
                await asyncio.sleep(delay)
            links = await self.vouchers(self.book_id, set(self.receipts.items()))
            seen = set()
            business_ids = set()
            for item in rows:
                linked = links[(item["bill_id"], item["bill_number"])]
                item["vouchers"] = linked
                valid = (len(linked) == 1 and linked[0]["business_valid"] and linked[0].get("gl_verified") and
                         linked[0]["period"] == linked[0]["gl_period"] == self.period)
                item["outcome"] = "verified" if valid else "unknown"
                if valid:
                    seen.add(linked[0]["gl_id"])
                    business_ids.add(linked[0]["business_id"])
            if len(seen) == len(business_ids) == len(rows):
                return self.started
        return False


class VoucherTool:
    def __init__(self, client):
        self.client = client
        self.lock = asyncio.Lock()
        self.tokens = {}

    async def __call__(self, args, context):
        dry = args.get("dry_run", True) is not False
        failed = dict(success=False, dry_run=dry, generated=False, retry_write=False, outcome="not_executed")
        try:
            validate(args)
            require(context.enabled and context.allowed_tools.intersection({"write", "all", "high", "*"}),
                    "需要 write 权限")
            if dry:
                return await self.run(args, context)
            async with self.lock:
                return await self.run(args, context)
        except AuthError:
            raise
        except Exception as exc:
            reason = str(exc) if isinstance(exc, Refused) else "金蝶校验失败，无法安全制证"
            return dict(failed, error={"type": "voucher_preflight_failed", "message": reason})

    async def run(self, args, context):
        dry = args.get("dry_run", True)
        caller_grant = context.grant
        grant = ("dcr", caller_grant.client, caller_grant.family, caller_grant.binding) if caller_grant else (
            "bearer", query_policy.scope.get())
        require(grant[-1], "需要可核验的客户端授权")
        owner = (grant, context.operator, context.kingdee_username, context.expected_user_id,
                 context.binding_version, context.center_id, self.client.config.acct_id)
        proof = None
        if not dry:
            code = args["confirmation_code"]
            proof = self.tokens.get(code)
            require(proof and proof[0] > time.monotonic() and proof[1] == owner, "确认码失效，请重新预检")
            del self.tokens[code]
        async with self.client._semaphore():
            cookie, uid = await self.client.cookie_identity(context)
            uid = number(uid)
            async with httpx.AsyncClient(timeout=self.client.timeout, trust_env=False, follow_redirects=False,
                                         headers={"Cookie": cookie},
                                         transport=ha_transport.transport(retries=0)) as http:
                job = Generation(self.client, context, http, uid)
                result = await job.run(args)
                result.update(outcome="preflight", retry_write=False)
                if not result["all_eligible"]:
                    if not dry:
                        result.update(success=False, dry_run=False, outcome="not_executed",
                                      error={"type": "batch_blocked", "message": "批次未全部通过，未提交"})
                    return result
                snapshot = await job.snapshot(result)
                require(not claimed(self.client.config.acct_id, job.book_id, job.receipts),
                        "已有制证提交记录，禁止重复提交，请人工核对")
                if dry:
                    self.tokens = {k: v for k, v in self.tokens.items() if v[0] > time.monotonic()}
                    require(len(self.tokens) < 1024, "待确认批次过多，请稍后预检")
                    token = secrets.token_urlsafe(32)
                    self.tokens[token] = (time.monotonic()+_TTL, owner, snapshot)
                    return dict(result, confirmation_code=token, expires_in=_TTL)
                require(proof[2] == snapshot, "身份、单据或模板与预检不一致")
                dialog = await job.prepare()
                # Revalidate after the ERP dialog has been prepared, before either write.
                final = Generation(self.client, context, http, uid)
                latest = await final.run(args)
                latest.update(outcome="preflight", retry_write=False)
                require(latest["all_eligible"] and await final.snapshot(latest) == snapshot,
                        "临提交前单据、方案、权限或已有凭证发生变化")
                require(proof[0] > time.monotonic(), "确认已超时，未提交")
                reserve(self.client.config.acct_id, job.book_id, job.receipts)
                output = dict(success=False, dry_run=False, generated=None, outcome="unknown",
                              retry_write=False, book_number=job.book_no, period=job.period,
                              results=[dict(bill_id=i, bill_number=no, outcome="unknown")
                                       for i, no in job.receipts.items()])
                try:
                    await job.submit(dialog)
                except AuthError:
                    raise
                except Exception:
                    job.started = False
                try:
                    verified = await job.readback(output)
                except AuthError:
                    raise
                except Exception:
                    verified = False
                if verified:
                    return dict(output, success=True, generated=True, outcome="verified")
                return dict(output, error={"type": "unverified",
                            "message": "生成结果未完整确认，请按单号核对业务及总账凭证，禁止重发"})
