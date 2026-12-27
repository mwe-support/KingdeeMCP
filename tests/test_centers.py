import asyncio
import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from cryptography.fernet import Fernet

from kingdee_mcp.auth import AuthError
from kingdee_mcp.centers import CenterBindings, load_centers
from kingdee_mcp.mcp_lite import KingdeeLiteApplication

ISSUER = "https://sso.example.com"
REGISTRY = Path(__file__).resolve().parents[1] / "deploy/systemd/centers.example.json"


def create_config(root, second=True):
    data = json.loads(REGISTRY.read_text(encoding="utf8"))
    data["centers"]["history"]["enabled"] = second
    path = root / "centers.json"
    path.write_text(json.dumps(data))
    for center in ("production", "history"):
        (root / (center + ".env")).write_text(
            "KINGDEE_SERVER_URL=https://erp.example.com/k3cloud/\n"
            f"KINGDEE_ACCT_ID={center}-db\nKINGDEE_APP_ID={center}-app\n"
            f"KINGDEE_APP_SEC={center}-test-secret\n")
    return path


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    config = create_config(tmp_path)
    (tmp_path / "oauth-fernet.key").write_bytes(Fernet.generate_key())
    (tmp_path/"bindings.json").write_text("{}")
    for k, v in {
        "MCP_AUTH_MODE":"casdoor", "MCP_TRANSPORT":"streamable-http", "MCP_AUTH_ISSUER_URL":ISSUER,
        "MCP_OAUTH_CLIENT_ID":"test", "MCP_RESOURCE_SERVER_URL":"https://erp.example.com/mcp",
        "MCP_BINDING_DB":str(tmp_path/"bindings.db"), "MCP_OAUTH_BINDINGS":str(tmp_path/"bindings.json"),
        "MCP_CENTER_CONFIG":str(config), "CREDENTIALS_DIRECTORY":str(tmp_path),
        "MCP_MAX_CONCURRENT_KINGDEE_REQUESTS":"2",
    }.items():
        monkeypatch.setenv(k,v)
    app = KingdeeLiteApplication()
    app.runtime.store.add("employee", "shared", 123)
    try:
        yield app
    finally:
        app.close()


def test_config(tmp_path):
    path = create_config(tmp_path, False)
    centers = load_centers(path, tmp_path)
    assert list(centers) == ["production"]
    assert "test-secret" not in repr(centers)
    (tmp_path/"history.env").write_bytes((tmp_path/"production.env").read_bytes())
    data = json.loads(path.read_text())
    data["centers"]["history"]["enabled"] = True
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        load_centers(path, tmp_path)
    data["centers"]["history"]["access_ceiling"] = "write"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="policy"):
        load_centers(path, tmp_path)


def test_migration_is_atomic_and_idempotent(tmp_path):
    path = tmp_path / "old.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE bindings(account,subject,username,uid,created)")
        db.execute("INSERT INTO bindings VALUES('other','one','reader',45,99)")
    centers = load_centers(create_config(tmp_path),tmp_path)
    with pytest.raises(RuntimeError, match="legacy"):
        CenterBindings(path, ISSUER, centers)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT account FROM bindings").fetchone()[0] == "other"
        db.execute("UPDATE bindings SET account='production-db'")
    for _ in range(2):
        store = CenterBindings(path, ISSUER, centers)
        ctx = store.select("one")
        assert ctx.kingdee_username == "reader" and ctx.expected_user_id == 45
        assert "write" in ctx.allowed_tools and ctx.binding_version == 1
        with store.connect() as db:
            assert db.execute("SELECT created,verified_at FROM bindings").fetchall() == [(99,99)]
    with pytest.raises(AuthError):
        store.add("one","x",123)
    other = replace(centers["production"].config, acct_id="moved")
    centers["production"] = replace(centers["production"], config=other)
    with pytest.raises(AuthError):
        store.select("one")


def test_active_history_normalizes_implicit_roles_and_requires_approval_of_new_generation(tmp_path):
    centers = load_centers(create_config(tmp_path), tmp_path)
    path = tmp_path / "roles.sqlite3"
    store = CenterBindings(path, ISSUER, centers)
    store.add("implicit", "shared", 1, "history")
    store.add("released", "shared", 2, "history")
    store.add("approved", "shared", 3, "history")
    with store.connect() as db:
        db.execute("UPDATE bindings SET profile='write' WHERE center_id='history'")
        db.execute("DELETE FROM bindings WHERE subject='released'")
        db.execute("INSERT INTO released_bindings VALUES(?,?,?,?,?)", (ISSUER, "released", "history", "write", 2))
        db.execute("""INSERT INTO permission_changes(changed,issuer,subject,center_id,old_role,new_role,version)
                      VALUES(?,?,?,?,?,?,?)""", (1, ISSUER, "approved", "history", "read", "write", 1))
    stale = store.select("implicit", "history")
    assert "write" not in stale.allowed_tools
    centers = {**centers, "history": replace(centers["history"], environment="active_legacy", ceiling="write")}
    for _ in range(2):
        store = CenterBindings(path, ISSUER, centers)
        assert store.select("implicit", "history").binding_version == 2
        assert "write" not in store.select("implicit", "history").allowed_tools
        assert "write" in store.select("approved", "history").allowed_tools
        with store.connect() as db:
            assert db.execute("SELECT profile,version FROM released_bindings").fetchone() == ("read", 3)
    with pytest.raises(AuthError):
        store.check(stale)
    store.add("released", "shared", 2, "history")
    assert "write" not in store.select("released", "history").allowed_tools
    assert store.select("released", "history").binding_version == 4
    assert store.change_role("implicit", "history", "write", 2) == 3
    assert "write" in store.select("implicit", "history").allowed_tools
    store.update_account("implicit", "history", "rebind", 3, "different", 4)
    assert "write" not in store.select("implicit", "history").allowed_tools


def test_admin_and_targeted_writes(gateway,monkeypatch):
    db = gateway.runtime.store
    db.add("coworker", "shared", 123)
    ctx = db.select("employee")
    seen = []
    async def fake_save(ep, form, model, context):
        seen.append((ep,form,context.center_id))
        return {"Result":{"ResponseStatus":{"IsSuccess":True},"Id":1}}
    monkeypatch.setattr(gateway.client,"raw",fake_save)
    args = {"form_id":"FAKE", "model":{"field":"value"}}
    assert not gateway.call_tool("kingdee_save_bill", args, ctx)["isError"]
    assert seen == [("save","FAKE","production")]
    names = {t["name"] for t in gateway.list_tools(ctx)}
    assert "kingdee_workflow_approve" in names and "kingdee_delete_bills" in names
    assert "kingdee_usage_report" not in names
    assert db.change_role("employee","production","read",1)==2
    with pytest.raises(AuthError):
        db.check(ctx)
    assert gateway.call_tool("kingdee_save_bill",args,ctx)["isError"]
    assert len(gateway.list_tools(ctx)) == 15 and len(seen)==1
    assert "write" in db.select("coworker").allowed_tools
    with pytest.raises(ValueError):
        db.change_role("employee","production","write",1)
    db.change_role("employee","production","disabled",2)
    with pytest.raises(AuthError):
        db.select("employee")
    assert gateway.call_tool("kingdee_save_bill",args,ctx)["isError"]
    db.change_role("employee","production","write",3)
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM permission_changes").fetchone()[0]==3


def test_multi_routing(gateway):
    store=gateway.runtime.store
    store.add("employee","shared",77,"history")
    ctx=store.select("employee")
    assert "read" in store.select("employee","history").allowed_tools
    schemas={t["name"]:t["inputSchema"] for t in gateway.list_tools(ctx)}
    assert schemas["kingdee_save_bill"]["properties"]["data_center"]["enum"]==["production"]
    assert set(schemas["kingdee_smoke_test"]["properties"]["data_center"]["enum"])=={"production","history"}
    assert "data_center" in schemas["kingdee_save_bill"]["required"]
    args={"form_id":"FAKE","model":{}}
    for extra in ({},{"data_center":"history"},{"data_center":"sandbox"},{"data_center":None}):
        assert gateway.call_tool("kingdee_save_bill",args|extra,ctx)["isError"]
    assert gateway.call_tool("kingdee_material_image",{"data_center":"history","action":"upload"},ctx)["isError"]
    result=gateway.call_tool("kingdee_list_forms",{"data_center":"history"},ctx)
    assert result["structuredContent"]["source"]["data_center"]=="history"
    assert gateway.call_tool("kingdee_list_forms",{},ctx)["structuredContent"]["source"]["data_center"]=="production"
    with pytest.raises(ValueError):
        store.change_role("employee","history","write",1)
    store.set_default("employee","history")
    assert store.select("employee").center_id=="history"
    assert gateway.call_tool("kingdee_list_forms",{},ctx)["structuredContent"]["source"]["data_center"]=="history"
    assert store.change_role("employee","history","disabled",1)==2
    assert gateway.call_tool("kingdee_list_forms",{},ctx)["isError"]
    assert store.select("employee","production").center_id=="production"


def test_test_center_is_not_default_and_no_write_when_limited(tmp_path):
    path=create_config(tmp_path)
    cfg=json.loads(path.read_text())
    cfg["centers"]["sandbox"]["enabled"]=True
    path.write_text(json.dumps(cfg))
    with pytest.raises(ValueError, match="sandbox"):
        load_centers(path,tmp_path)
    (tmp_path/"sandbox.env").write_text((tmp_path/"history.env").read_text().replace("history","sandbox"))
    db=CenterBindings(tmp_path/"db",ISSUER,load_centers(path,tmp_path))
    with pytest.raises(AuthError):
        db.add("user","account",10,"sandbox")
    with db.connect() as conn:
        conn.execute("INSERT INTO test_grants VALUES(?,?,?,?,?,?)",
                     (ISSUER,"user","sandbox","sandbox-db","account",10))
    db.add("user","account",10,"sandbox")
    assert not db.select("user").center_id
    assert "read" in db.select("user","sandbox").allowed_tools
    with pytest.raises(ValueError):
        db.set_default("user","sandbox")


@pytest.mark.asyncio
async def test_expired_write_never_replayed(gateway,monkeypatch):
    calls=[]
    async def respond(client,url,**kwargs):
        calls.append(url)
        request=httpx.Request("POST",url)
        if "LoginByAppSecret" in url:
            return httpx.Response(200,request=request,json={"LoginResultType":1,
                "Context":{"DBId":"production-db","UserId":123},"KDSVCSessionId":"mock"})
        return httpx.Response(401,request=request)
    monkeypatch.setattr(httpx.AsyncClient,"post",respond)
    with pytest.raises(httpx.HTTPStatusError):
        await gateway.client.raw("save","FAKE",{},gateway.runtime.store.select("employee"))
    assert len(calls)==2 and "LoginByAppSecret" in calls[0]


@pytest.mark.asyncio
async def test_isolated_sessions_and_identity(gateway, monkeypatch):
    db=gateway.runtime.store
    db.add("employee","shared",77,"history")
    logins=[]
    async def respond(client,url,**kwargs):
        account, user, app, secret, _ = kwargs["json"]["parameters"]
        center = account.split("-")[0]
        assert user=="shared" and app==center+"-app" and secret==center+"-test-secret"
        logins.append(center)
        await asyncio.sleep(0.005)
        uid = 123 if center=="production" else 77
        return httpx.Response(200, request=httpx.Request("POST",url),
            headers={"Set-Cookie":"ASP.NET_SessionId="+center},json={"LoginResultType":1,
            "Context":{"DBid":account,"UserId":uid},"KDSVCSessionId":center+str(len(logins))})
    monkeypatch.setattr(httpx.AsyncClient,"post",respond)
    one,two=gateway.client,gateway.runtime.clients["history"]
    a,b=db.select("employee"),db.select("employee","history")
    await asyncio.gather(*[one.ensure_session(a) for _ in range(6)],two.ensure_session(b))
    assert sorted(logins)==["history","production"]
    cookie = await one.cookie_header(a)
    hist = await two.cookie_header(b)
    assert "production" in cookie and "history" in hist
    await asyncio.gather(one.refresh_cookie_header(a,cookie),one.refresh_cookie_header(a,cookie))
    assert len(logins)==3 and await two.cookie_header(b)==hist
    with pytest.raises(PermissionError):
        await two.ensure_session(a)
    db.add("different","shared",999)
    with pytest.raises(PermissionError):
        await one.ensure_session(db.select("different"))
    db.change_role("employee","production","read",1)
    with pytest.raises(AuthError):
        await one.ensure_session(a)
    assert await one.cookie_header(db.select("employee")) != cookie
    assert await two.cookie_header(b)==hist


@pytest.mark.asyncio
@pytest.mark.parametrize("returned", [{}, {"DBid":"history-db"}, {"DBId":"production-db","DBid":"history-db"}])
async def test_wrong_or_missing_center_never_cached(gateway, monkeypatch, returned):
    async def respond(client, url, **kwargs):
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "LoginResultType":1, "KDSVCSessionId":"mock", "Context":{"UserId":123, **returned}})
    monkeypatch.setattr(httpx.AsyncClient, "post", respond)
    with pytest.raises(PermissionError, match="data center"):
        await gateway.client.ensure_session(gateway.runtime.store.select("employee"))
    assert not gateway.client._session_manager._sessions


@pytest.mark.parametrize("step", [0, 1])
def test_binding_cross_center_rejected(gateway, step):
    from kingdee_mcp.binding import verify_account, Rejected, Outcome
    calls=[]
    def post(url, **kwargs):
        account = "history-db" if len(calls)==step else "production-db"
        calls.append(url)
        return httpx.Response(200, request=httpx.Request("POST",url), json={
            "LoginResultType":1, "Context":{"UserId":123, "DBid":account}})
    with pytest.raises(Rejected) as exc:
        verify_account(gateway.service_config, "example", "dummy", post=post)
    assert exc.value.outcome == Outcome.MISMATCH and len(calls)==step+1


@pytest.mark.asyncio
async def test_budget_shared(gateway):
    budget=gateway.runtime.budget
    async with budget.slot("production"):
        async with budget.slot("history"):
            assert not budget.acquire("production")
            with pytest.raises(TimeoutError):
                with budget.binding("production"):
                    pytest.fail("over budget")
        with budget.binding("history"):
            assert not budget.acquire("history")
