import hashlib
import json
import sqlite3
import time
from dataclasses import replace
from urllib.parse import urlencode

import httpx
import pytest

from kingdee_mcp import binding
from kingdee_mcp.auth import AuthError
from kingdee_mcp.centers import check_staff_access
from tests.test_centers import gateway


@pytest.fixture
def revoke(tmp_path,monkeypatch):
    file=tmp_path/"deny"
    file.write_text("{}")
    ledger=tmp_path/"ledger"
    ledger.mkdir()
    (ledger/"initialized").touch()
    monkeypatch.setenv("MCP_DIRECTORY_REVOCATIONS",str(file))
    monkeypatch.setenv("MCP_REVOCATION_LEDGER",str(ledger))
    def mark(sub="employee"):
        (ledger/hashlib.sha256(sub.encode()).hexdigest()).touch()
    return mark


def test_rollback_guard(revoke,tmp_path):
    revoke()
    with pytest.raises(AuthError):
        check_staff_access("employee")
    check_staff_access("coworker")
    (tmp_path/"ledger/initialized").unlink()
    with pytest.raises(AuthError):
        check_staff_access("coworker")


def test_list_setting_missing(revoke,monkeypatch):
    monkeypatch.delenv("MCP_DIRECTORY_REVOCATIONS")
    with pytest.raises(AuthError):
        check_staff_access("employee")


@pytest.mark.parametrize("name",["kingdee_list_forms","kingdee_workflow_approve"])
def test_no_delivery_after_revocation(gateway,revoke,name):
    ctx=gateway.runtime.store.select("employee")
    calls=[]
    async def finish(args,ctx):
        calls.append(name)
        revoke()
        return {"business":"synthetic-confidential","success":True}
    tools=gateway.runtime.tools["production"]
    tools[name]=replace(tools[name],handler=finish,input_schema={"type":"object","properties":{}})
    result=gateway.call_tool(name,{},ctx)
    assert calls==[name]
    assert "synthetic-confidential" not in json.dumps(result)
    assert result["isError"] and result["structuredContent"]["retry_write"] is False
    assert result["structuredContent"]["outcome_unknown"]


def test_aggregate_revoked(gateway,monkeypatch,revoke):
    ctx=gateway.runtime.store.select("employee")
    calls=[]
    async def fake(*a):
        calls.append(1)
        if len(calls)==1:
            return [["sensitive"]]
        revoke()
        raise AuthError()
    monkeypatch.setattr(gateway.client,"post",fake)
    result=gateway.call_tool("kingdee_query_pending_approvals",{},ctx)
    assert len(calls)==2 and result["isError"] and "sensitive" not in json.dumps(result)


@pytest.mark.parametrize("revoke_at",[0,1,2])
def test_binding_no_login_after_revocation(gateway,revoke,monkeypatch,revoke_at):
    calls=[]
    flow=gateway.binding
    login=binding.Login("other",None,{},time.monotonic()+120)
    sid=flow.save("form","form",login)
    orig=binding.verify_account
    def post(url,**args):
        calls.append(url)
        if len(calls)==revoke_at:
            revoke("other")
        return httpx.Response(200,request=httpx.Request("POST",url),json={
            "LoginResultType":1,"Context":{"UserId":15,"DBid":"production-db"}})
    monkeypatch.setattr(binding,"verify_account",lambda *a:orig(*a,post=post))
    if revoke_at==0:
        revoke("other")
    headers={"Cookie":binding.COOKIE+"="+sid,"Content-Type":"application/x-www-form-urlencoded","Origin":binding.ORIGIN}
    status,_,html=flow.handle("POST",binding.BASE,headers,urlencode({"csrf":"form","username":"x","password":"dummy"}).encode())
    assert status==400 and len(calls)==revoke_at and "dummy" not in html
    with flow.store.connect() as db:
        assert not db.execute("SELECT 1 FROM bindings WHERE subject='other'").fetchone()


def test_database_lock_boundary(gateway,monkeypatch,revoke):
    store=gateway.runtime.store
    class Conn(sqlite3.Connection):
        def execute(self,q,*a):
            result=super().execute(q,*a)
            if q=="BEGIN IMMEDIATE":
                revoke()
            return result
    monkeypatch.setattr(store,"connect",lambda:sqlite3.connect(store.filename,factory=Conn))
    with pytest.raises(AuthError):
        store.update_account("employee","production","remove",1)
    with store.connect() as db:
        assert db.execute("select count(*) from bindings").fetchone()[0]==1
