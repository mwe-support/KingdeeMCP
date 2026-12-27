"""DCR integration checks. No external identity or ERP network operations."""
import base64
import hashlib
import html
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
from cryptography.fernet import Fernet

from kingdee_mcp.auth import AuthError, OperatorContext
from kingdee_mcp.binding import ACCOUNT, AUTHORIZE, BASE, CALLBACK, COOKIE, ORIGIN, REDIRECT, TOKEN, BindingFlow
from kingdee_mcp.oauth_clients import ClientStore, REGISTER, REVOKE
from kingdee_mcp.mcp_lite import KingdeeLiteApplication, create_http_server
from kingdee_mcp.access_log import AccessLogConfig, JsonAccessLogger
from kingdee_mcp.centers import CenterBindings
from tests.test_casdoor_auth import auth
from tests.test_centers import gateway
from kingdee_mcp.binding import BindingAudit

RESOURCE = ORIGIN + "/mcp"
URI = "http://127.0.0.1:13579/mcp/oauth/callback"
VERIFIER = "v" * 48
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
SAMPLE = dict(access_token="upstream-only", refresh_token="secret-refresh", expires_in=1800)


@pytest.fixture
def flow(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    (tmp_path/"oauth-fernet.key").write_bytes(Fernet.generate_key())
    monkeypatch.setenv("MCP_DCR_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    auth = SimpleNamespace(client_id="fixed", issuer="https://sso.invalid", resource=RESOURCE)
    auth.authenticate = lambda _: OperatorContext("alice", "shared", frozenset({"write"}), binding_version=1)
    f = BindingFlow(auth, None, None)
    f.upstream = lambda **kwargs: SAMPLE.copy()
    return f


def register(f, uri=URI):
    status, meta = f.clients.register(json.dumps(dict(redirect_uris=[uri])).encode())
    assert status == 201 and "client_secret" not in meta
    return meta["client_id"]


def consent(f, client, uri=URI, decision="allow", before=None, audit=None):
    params = dict(client_id=client, resource=RESOURCE, scope="openid", state="fixture-state", redirect_uri=uri,
                  response_type="code", code_challenge_method="S256", code_challenge=CHALLENGE)
    status, sid, target = f.handle("GET", AUTHORIZE+"?"+urlencode(params), {}, b"")
    assert status == 303
    upstream = parse_qs(urlsplit(target).query)
    assert upstream["client_id"] == [f.auth.client_id] and upstream["redirect_uri"] == [ORIGIN + CALLBACK]
    status, sid, body = f.handle("GET", CALLBACK+"?code=demo&state="+upstream["state"][0],
                                 {"Cookie": COOKIE+"="+sid}, b"")
    if f.accounts:
        assert (status, body) == (303, ACCOUNT)
        status, sid, body = f.handle("GET", ACCOUNT, {"Cookie": COOKIE+"="+sid}, b"")
        action_path = ACCOUNT
        csrf = re.search('name="csrf" value="([^"]+)"', body)[1]
        data = urlencode(dict(csrf=csrf, action="continue" if decision == "allow" else "deny")).encode()
    else:
        action_path = BASE
        csrf = re.search('name="consent" value="([^"]+)"', body)[1]
        data = urlencode(dict(consent=csrf, decision=decision)).encode()
    assert status == 200 and uri in body and "secret-refresh" not in body
    headers = {"Cookie": COOKIE+"="+sid, "Origin": ORIGIN,"Content-Type":"application/x-www-form-urlencoded"}
    assert f.handle("POST", action_path, headers | {"Origin":"https://invalid.test"}, data)[0] == 400
    if before:
        before(body)
        assert f.handle("POST", action_path, headers, data)[0] == 400
        return
    status, _, result = f.handle("POST", action_path, headers, data, audit)
    assert f.handle("POST", action_path, headers, data)[0] == 400
    if decision != "allow":
        assert status == 303 and result.startswith(uri+"?")
        assert parse_qs(urlsplit(result).query)==dict(error=["access_denied"],state=["fixture-state"],iss=[RESOURCE])
        return
    if uri=="https://www.cursor.com/agents/mcp/oauth/callback":
        assert status == 200 and 'referrerpolicy="no-referrer"' in result
        assert "返回 Cursor" in result and "secret-refresh" not in result
        result=html.unescape(re.search(r'<a href="([^"]+)"',result)[1])
    else:
        assert status == 303
    assert result.startswith(uri+"?")
    query = parse_qs(urlsplit(result).query)
    assert query["iss"] == [RESOURCE] and query["state"] == ["fixture-state"]
    return dict(client_id=client, redirect_uri=uri, resource=RESOURCE, grant_type="authorization_code",
                code=query["code"][0], code_verifier=VERIFIER)


def redeem(f, params):
    return f.exchange(urlencode(params).encode())


@pytest.mark.parametrize("bad", [
    "http://127.0.0.1:8181/other", "http://localhost:99999/callback",
    "http://localhost:4000/callback?return=1", "http://localhost:4000/callback#frag",
    "http://localhost.local:1234/callback", "http://user@localhost:8000/callback",
    "https://example.com/callback", "cursor://anysphere.cursor-mcp/oauth/callback",
    "http://127.0.0.2:8080/callback", "http://0.0.0.0:111/callback",
])
def test_restricted_redirects(flow, bad):
    assert flow.clients.register(json.dumps(dict(redirect_uris=[URI,bad])).encode())[0] == 400


@pytest.mark.parametrize("uri", [URI, "http://localhost:8888/callback", "http://[::1]:7777/callback"])
def test_loopback_port_and_exact_code_binding(flow, uri):
    client = register(flow, uri)
    alternate = re.sub(r":\d+/", ":24567/", uri)
    grant = consent(flow, client, alternate)
    for wrong in (dict(client_id="fixed"),dict(client_id=register(flow)),dict(redirect_uri=uri),
                  dict(resource="https://other.test"),dict(scope="admin")):
        assert redeem(flow, grant | wrong)[0] == 400
    status, pair = redeem(flow, grant)
    assert status == 200 and pair["refresh_token"].startswith("kdr_")
    assert "upstream-only" not in json.dumps(pair)
    assert redeem(flow, grant)[0] == 400


def test_disallow_arbitrary_client_metadata(flow):
    for body in (b'{}',b'[]',b'{"redirect_uris":[],"redirect_uris":[]}',b"not JSON"):
        assert flow.clients.register(body)[0] == 400
    for bad in (dict(token_endpoint_auth_method="client_secret_basic"),dict(grant_types=["implicit"]),
                dict(response_types=["token"]),dict(scope="admin"),dict(redirect_uris=[])):
        assert flow.clients.register(json.dumps(dict(redirect_uris=[URI]) | bad).encode())[0] == 400


def test_opt_in_external_redirects(flow):
    flow.clients.providers = {"cursor", "antigravity"}
    for uri in ("cursor://anysphere.cursor-mcp/oauth/callback","https://antigravity.google/oauth-callback"):
        client = register(flow, uri)
        assert not flow.clients.allowed(client, uri+"/extra")
        assert not flow.clients.allowed(client, URI)
        assert redeem(flow,consent(flow,client,uri))[0] == 200
    assert flow.clients.register(json.dumps(dict(redirect_uris=[URI,uri])).encode())[0] == 400


def test_consent_and_pkce(flow):
    client = register(flow)
    consent(flow,client,decision="deny")
    assert not flow.pending
    grant = consent(flow, client)
    assert redeem(flow, grant | dict(code_verifier="x"*48))[0] == 400
    assert redeem(flow, grant)[0] == 400


def test_cursor_workstation_registration(flow):
    web="https://www.cursor.com/agents/mcp/oauth/callback"
    local="http://localhost:8787/callback"
    def pair(other):
        return flow.clients.register(json.dumps(dict(redirect_uris=[web, other])).encode())
    assert pair(local)[0]==400
    flow.clients.providers={"cursor"}
    assert pair(URI)[0]==400 and pair(local+"/extra")[0]==400
    status,client=pair(local)
    assert status==201
    for uri in (web,local):
        assert redeem(flow,consent(flow,client["client_id"],uri))[0]==200
    flow.clients.providers=set()
    assert not flow.clients.redirects(client["client_id"])


def test_rotation_replay_isolation_persistence(flow, tmp_path):
    a,b = register(flow),register(flow)
    first = redeem(flow,consent(flow,a))[1]
    second = redeem(flow,consent(flow,b))[1]
    refresh = dict(grant_type="refresh_token",client_id=a,refresh_token=first["refresh_token"])
    for bad in (dict(client_id=b),dict(client_id="fixed"),dict(resource="https://elsewhere.invalid"),
                dict(scope="invalid"),dict(refresh_token="secret-refresh")):
        assert redeem(flow, refresh | bad)[0] == 400
    flow.clients = ClientStore.configured(flow.auth)
    assert flow.clients.authenticate(first["access_token"]).operator == "alice"
    status, next_pair = redeem(flow, refresh)
    assert status == 200 and next_pair["refresh_token"] != first["refresh_token"]
    with pytest.raises(AuthError):
        flow.clients.authenticate(first["access_token"])
    assert flow.clients.authenticate(next_pair["access_token"]).operator == "alice"
    assert redeem(flow,refresh)[0] == 400
    with pytest.raises(AuthError):
        flow.clients.authenticate(next_pair["access_token"])
    flow.clients.revoke(a,second["refresh_token"])
    assert flow.clients.authenticate(second["access_token"]).operator == "alice"
    saved = (tmp_path/"clients.sqlite3").read_bytes()
    for secret in ("secret-refresh","upstream-only",*second.values()):
        if isinstance(secret,str) and len(secret)>9:
            assert secret.encode() not in saved


def test_parallel_refresh(flow):
    a = register(flow)
    initial = redeem(flow,consent(flow,a))[1]
    calls = []
    starting, release = threading.Event(),threading.Event()
    def wait(**kw):
        calls.append(1)
        starting.set()
        assert release.wait(5)
        return SAMPLE.copy()
    flow.upstream = wait
    params = dict(client_id=a,grant_type="refresh_token",refresh_token=initial["refresh_token"])
    with ThreadPoolExecutor(2) as pool:
        one = pool.submit(redeem,flow,params)
        assert starting.wait(3)
        assert redeem(flow,params)[0] == 400
        release.set()
        assert one.result()[0] == 200 and len(calls)==1


@pytest.mark.parametrize("change", [dict(operator="bob"),dict(kingdee_username=""),
                                    dict(binding_version=2),dict(allowed_tools=frozenset({"read"}))])
def test_changed_binding_or_identity(flow,change):
    client = register(flow)
    pair = redeem(flow,consent(flow,client))[1]
    flow.auth.authenticate = lambda _: OperatorContext(**(dict(operator="alice",kingdee_username="shared",
                                  allowed_tools=frozenset({"write"}),binding_version=1)|change))
    with pytest.raises(AuthError):
        flow.clients.authenticate(pair["access_token"])
    assert redeem(flow,dict(grant_type="refresh_token",client_id=client,refresh_token=pair["refresh_token"]))[0]==400


def test_http_discovery_registration_revoke_and_audit(flow, tmp_path, monkeypatch):
    for k,v in dict(MCP_AUTH_MODE="casdoor",MCP_AUTH_ISSUER_URL=flow.auth.issuer,
                    MCP_RESOURCE_SERVER_URL=RESOURCE,MCP_OAUTH_CLIENT_ID="fixed",
                    MCP_OAUTH_BINDINGS=str(tmp_path/"bindings.json"),MCP_BINDING_DB=str(tmp_path/"bind.db")).items():
        monkeypatch.setenv(k,v)
    log=tmp_path/"events.jsonl"
    app=KingdeeLiteApplication(access_logger=JsonAccessLogger(AccessLogConfig(str(log),audit_key=b"z"*32)))
    app.binding.upstream=flow.upstream
    app.oauth.authenticate=flow.auth.authenticate
    server=create_http_server("127.0.0.1",0,app)
    worker=threading.Thread(target=server.serve_forever,daemon=True)
    worker.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}",trust_env=False) as c:
            assert c.get("/.well-known/oauth-protected-resource/mcp").json()["resource"]==RESOURCE
            meta=c.get("/.well-known/oauth-authorization-server/mcp").json()
            assert meta["registration_endpoint"]==ORIGIN+REGISTER
            client=c.post(REGISTER,json=dict(redirect_uris=[URI])).json()["client_id"]
            approved=BindingAudit(b"z"*32)
            pair=c.post(TOKEN,data=consent(app.binding,client,audit=approved)).json()
            headers={"Authorization":"Bearer "+pair["access_token"]}
            req=dict(jsonrpc="2.0",id=1,method="initialize")
            assert c.post("/mcp",json=req,headers=headers).status_code==200
            refresh=dict(client_id=client,grant_type="refresh_token",refresh_token=pair["refresh_token"])
            replacement=c.post(TOKEN,data=refresh).json()
            rpc=dict(jsonrpc="2.0",id=2,method="tools/call",params={"name":"kingdee_list_forms"})
            c.post("/mcp",json=rpc,headers={"Authorization":"Bearer "+replacement["access_token"]})
            assert c.post(TOKEN,data=refresh).status_code==400
            other=c.post(REGISTER,json=dict(redirect_uris=[URI])).json()["client_id"]
            other_pair=c.post(TOKEN,data=consent(app.binding,other)).json()
            assert c.post(REVOKE,data=dict(client_id=other,token=other_pair["refresh_token"])).status_code==200
            assert c.post("/mcp",json=req,headers=headers).status_code==401
            for _ in range(28):
                assert c.post(REGISTER,json=dict(redirect_uris=[URI])).status_code==201
            assert c.post(REGISTER,json=dict(redirect_uris=[URI])).status_code==429
    finally:
        server.shutdown()
        worker.join()
        server.server_close()
        app.close()
    audit=log.read_text()
    events=[json.loads(row) for row in audit.splitlines()]
    related=[e for e in events if e.get("grant_ref")==approved.refs["grant_ref"]]
    assert all(e["client_ref"]==approved.refs["client_ref"] for e in related)
    assert [e.get("oauth_reason",e.get("tool_name")) for e in related]==[
        "issued","refreshed","kingdee_list_forms","refresh_replay_revoked"]
    assert related[0]["flow_id"]==approved.flow_id
    assert any(e.get("oauth_reason")=="revoked" and e["client_ref"]!=approved.refs["client_ref"] for e in events)
    assert all(v not in audit for v in (pair["access_token"],pair["refresh_token"],client,URI,"testCode"))


def test_initial_binding_and_browser_consent(flow, tmp_path, monkeypatch):
    from kingdee_mcp.binding import BindingStore
    flow.store=BindingStore(tmp_path/"test.db","demo")
    flow.auth.authenticate=lambda _: OperatorContext("alice","shared" if flow.store.lookup("alice") else "",
                                                      frozenset({"read"}))
    monkeypatch.setattr("kingdee_mcp.binding.verify_account",lambda *args:12)
    client=register(flow)
    params=dict(client_id=client,resource=RESOURCE,state="fixture",redirect_uri=URI,
                response_type="code",code_challenge_method="S256",code_challenge=CHALLENGE)
    _,sid,dest=flow.handle("GET",AUTHORIZE+"?"+urlencode(params),{},b"")
    state=parse_qs(urlsplit(dest).query)["state"][0]
    _,sid,body=flow.handle("GET",CALLBACK+"?code=test&state="+state,{"Cookie":COOKIE+"="+sid},b"")
    csrf=re.search('name="csrf" value="([^"]+)"',body)[1]
    headers={"Origin":ORIGIN,"Cookie":COOKIE+"="+sid,"Content-Type":"application/x-www-form-urlencoded"}
    from kingdee_mcp.binding import BindingAudit
    audit=BindingAudit()
    status,sid,prompt=flow.handle("POST",BASE,headers,urlencode(dict(
        csrf=csrf,username="shared",password="fake-password")).encode(),audit)
    assert status==200 and audit.redirect==URI and "fake-password" not in prompt
    assert flow.store.lookup("alice")==("shared",12) and audit.created
    code=re.search('name="consent" value="([^"]+)"',prompt)[1]
    status,_,dest=flow.handle("POST",BASE,headers|{"Cookie":COOKIE+"="+sid},
                              urlencode(dict(consent=code,decision="allow")).encode())
    assert status==303 and dest.startswith(URI+"?")


def test_shared_erp_identity_revocation_and_rebind(auth, flow, tmp_path, monkeypatch):
    verifier, header = auth
    center = SimpleNamespace(config=SimpleNamespace(acct_id="fixture"), self_binding=True,
                             environment="production", ceiling="write", name="Fixture")
    store = CenterBindings(tmp_path/"staff.db", verifier.issuer, {"production":center})
    verifier.store = store
    verifier.centers = SimpleNamespace(store=store)
    clients = ClientStore.configured(verifier)
    client = register(SimpleNamespace(clients=clients))
    pairs = {}
    for subject in ("employee", "colleague"):
        store.add(subject,"shared-user",12)
        access=header(sub=subject)[7:]
        pairs[subject] = clients.issue(client, subject, SAMPLE | {"access_token":access},
                                      family="family-"+subject, approved=clients.identity(access,subject)[1])
        assert clients.authenticate(pairs[subject]["access_token"]).operator == subject
    deny = tmp_path/"deny.json"
    deny.write_text(json.dumps({hashlib.sha256(b"employee").hexdigest():1}))
    monkeypatch.setenv("MCP_DIRECTORY_REVOCATIONS",str(deny))
    with pytest.raises(AuthError):
        clients.authenticate(pairs["employee"]["access_token"])
    with pytest.raises(AuthError):
        clients.refresh(client,pairs["employee"]["refresh_token"],lambda **kw: pytest.fail("disabled"))
    assert clients.authenticate(pairs["colleague"]["access_token"]).operator=="colleague"
    store.update_account("colleague","production","remove",1)
    with pytest.raises(AuthError):
        clients.authenticate(pairs["colleague"]["access_token"])
    store.add("colleague","shared-user",12)
    with pytest.raises(AuthError):
        clients.authenticate(pairs["colleague"]["access_token"])


def test_legacy_when_dcr_enabled(flow):
    params = dict(client_id="fixed", resource=RESOURCE, state="state", redirect_uri=REDIRECT,
                  response_type="code", code_challenge_method="S256", code_challenge=CHALLENGE)
    status,sid,target = flow.handle("GET",AUTHORIZE+"?"+urlencode(params),{},b"")
    assert status == 303
    state = parse_qs(urlsplit(target).query)["state"][0]
    status,_,target = flow.handle("GET",CALLBACK+"?code=test&state="+state,{"Cookie":COOKIE+"="+sid},b"")
    assert status == 303 and target.startswith(REDIRECT+"?")
    code = parse_qs(urlsplit(target).query)["code"][0]
    data = dict(grant_type="authorization_code",code=code,code_verifier=VERIFIER,redirect_uri=REDIRECT)
    assert redeem(flow, data | dict(client_id=register(flow,REDIRECT)))[0]==400
    status,result=redeem(flow,data | dict(client_id="fixed"))
    assert status==200 and result["access_token"]==SAMPLE["access_token"]
    assert redeem(flow,dict(client_id="fixed",grant_type="refresh_token",refresh_token=result["refresh_token"]))[0]==200


def test_registration_expiry_and_duplicate_fields(flow):
    client=register(flow)
    grant=consent(flow,client)
    assert flow.exchange((urlencode(grant)+"&client_id="+client).encode())[0]==400
    pair=redeem(flow,grant)[1]
    with flow.clients.db(True) as db:
        db.execute("UPDATE clients SET expires=0 WHERE id=?",(client,))
    with pytest.raises(AuthError):
        flow.clients.authenticate(pair["access_token"])
    assert redeem(flow,dict(client_id=client,grant_type="refresh_token",refresh_token=pair["refresh_token"]))[0]==400


@pytest.fixture
def multi(gateway, tmp_path):
    f=gateway.binding
    f.clients=ClientStore(f.auth,tmp_path/"multi.db",Fernet.generate_key())
    f.fixed = f.clients
    f.auth.authenticate=lambda _: f.store.select("employee")
    f.upstream=lambda **kw: SAMPLE.copy()
    return gateway


def change(store, action):
    if action=="add":
        store.add("employee","shared",77,"history")
    elif action=="upgrade":
        store.change_role("employee","production","write",2)
    elif action=="downgrade":
        store.change_role("employee","production","read",1)
    else:
        store.update_account("employee","production","rebind",1,"shared",123 if action=="version" else 456)


def test_consents_to_admin_managed_binding_even_when_not_editable(multi):
    from dataclasses import replace

    flow = multi.binding
    center = flow.store.centers["production"]
    flow.store.centers["production"] = replace(center, self_binding=False)
    original = flow.handle
    pages = []

    def observe(method, path, *args):
        result = original(method, path, *args)
        if method == "GET" and path == ACCOUNT:
            pages.append(result[2])
        return result

    flow.handle = observe
    client = register(flow)
    code = consent(flow, client)
    assert len(pages) == 1
    assert "(production)" in pages[0] and "<bdi>shared</bdi> · 可读写" in pages[0]
    assert "由管理员维护" in pages[0] and 'value="rebind"' not in pages[0]
    status, pair = redeem(flow, code)
    assert status == 200
    assert flow.clients.authenticate(pair["access_token"]).allowed_tools >= {"write"}


@pytest.mark.parametrize("action", ["add", "rebind", "version", "upgrade", "downgrade"])
def test_fixed_grant_freezes_permissions_on_request_refresh_and_delivery(gateway, monkeypatch, action):
    flow = gateway.binding
    client = flow.auth.client_id
    flow.auth.authenticate = lambda _: flow.store.select("employee")
    flow.upstream = lambda **kw: SAMPLE.copy()
    if action == "upgrade":
        flow.store.change_role("employee", "production", "read", 1)
    status, pair = redeem(flow, consent(flow, client, uri=REDIRECT))
    assert status == 200 and pair["access_token"].startswith("kda_")
    headers = {"Authorization": "Bearer " + pair["access_token"]}
    actor = gateway.context_from_headers(headers)
    assert actor.grant and actor.grant.client == flow.fixed.fixed_client
    gateway.check_delivery(actor)
    with pytest.raises(AuthError, match="renewed"):
        gateway.context_from_headers({"Authorization": "Bearer " + SAMPLE["access_token"]})

    called = []
    monkeypatch.setattr(flow, "upstream", lambda **kw: called.append(kw) or SAMPLE.copy())
    change(flow.store, action)
    with pytest.raises(AuthError):
        gateway.context_from_headers(headers)
    with pytest.raises(AuthError):
        gateway.check_delivery(actor)
    refresh = dict(client_id=client, grant_type="refresh_token", refresh_token=pair["refresh_token"])
    assert redeem(flow, refresh)[0] == 400
    assert redeem(flow, refresh | {"refresh_token": SAMPLE["refresh_token"]})[0] == 400
    assert not called


def test_fixed_grant_and_refresh_survive_reopening_gateway(gateway, monkeypatch):
    flow = gateway.binding
    key_path = Path(flow.store.filename).parent / "oauth-fernet.key"
    flow.auth.authenticate = lambda _: flow.store.select("employee")
    flow.upstream = lambda **kw: SAMPLE.copy()
    client = flow.auth.client_id
    status, original = redeem(flow, consent(flow, client, uri=REDIRECT))
    assert status == 200
    reopened = KingdeeLiteApplication()
    try:
        assert reopened.binding.fixed.path == flow.fixed.path and key_path.is_file()
        monkeypatch.setattr(reopened.oauth, "authenticate", lambda _: reopened.runtime.store.select("employee"))
        monkeypatch.setattr(reopened.binding, "upstream", lambda **kw: SAMPLE.copy())
        assert reopened.context_from_headers({"Authorization": "Bearer " + original["access_token"]}).grant
        status, rotated = redeem(reopened.binding, dict(client_id=client, grant_type="refresh_token",
                                                        refresh_token=original["refresh_token"]))
        assert status == 200 and rotated["access_token"] != original["access_token"]
        with pytest.raises(AuthError):
            gateway.context_from_headers({"Authorization": "Bearer " + original["access_token"]})
        assert gateway.context_from_headers({"Authorization": "Bearer " + rotated["access_token"]}).grant
        assert flow.metadata()["revocation_endpoint"] == ORIGIN + REVOKE
        assert "registration_endpoint" not in flow.metadata()
        reopened.binding.revoke(client, rotated["refresh_token"])
        with pytest.raises(AuthError):
            gateway.context_from_headers({"Authorization": "Bearer " + rotated["access_token"]})
    finally:
        reopened.close()


@pytest.mark.parametrize("action",["add","rebind","version","upgrade","downgrade"])
@pytest.mark.parametrize("stage",["consent","exchange"])
def test_permission_snapshot(multi, action, stage):
    f=multi.binding
    client=register(f)
    if action=="upgrade":
        f.store.change_role("employee","production","read",1)
    if stage=="consent":
        def update(body):
            assert "production" in body and "shared" in body
            assert ("只读" if action=="upgrade" else "可读写") in body
            change(f.store,action)
        consent(f,client,before=update)
    else:
        code=consent(f,client)
        change(f.store,action)
        assert redeem(f,code)[0]==400
    with f.clients.db() as db:
        assert not db.execute("SELECT 1 FROM grants").fetchone()


@pytest.mark.parametrize("action",["revoke","rotate","rebind","upgrade","add"])
@pytest.mark.parametrize("stage",["before_route","dispatch"])
def test_inflight_changes_no_erp_write(multi, monkeypatch, action, stage):
    from dataclasses import replace
    f=multi.binding
    client=register(f)
    if action=="upgrade":
        f.store.change_role("employee","production","read",1)
    pair=redeem(f,consent(f,client))[1]
    ctx=multi.context_from_headers({"Authorization":"Bearer "+pair["access_token"]})
    calls=[]
    def modify():
        if action=="revoke":
            f.clients.revoke(client,pair["access_token"])
        elif action=="rotate":
            f.clients.refresh(client,pair["refresh_token"],f.upstream)
        else:
            change(f.store,action)
    async def cookie(context):
        if stage=="dispatch":
            modify()
        return "dummy"
    async def send(*a,**kw):
        calls.append(1)
        raise AssertionError
    async def write(args,context):
        await multi.client.raw("save","TEST",{},context)
    monkeypatch.setattr(httpx.AsyncClient,"post",send)
    monkeypatch.setattr(multi.client,"cookie_header",cookie)
    tools=multi.runtime.tools["production"]
    name="kingdee_save_bill"
    tools[name]=replace(tools[name],handler=write,input_schema={"type":"object","properties":{}})
    if stage=="before_route":
        modify()
    elif action=="upgrade":
        # A read-only actor must never reach the write handler.
        assert "write" not in ctx.allowed_tools
    result=multi.call_tool(name,{},ctx)
    assert result["isError"] and not calls
    if action!="upgrade" or stage=="before_route":
        assert result["structuredContent"].get("retry_write") is False


@pytest.mark.parametrize("action",["revoke","rotate","expire_registration","expire_access"])
def test_final_authorization_after_identity_wait(multi,monkeypatch,action):
    from dataclasses import replace
    f=multi.binding
    client=register(f)
    pair=redeem(f,consent(f,client))[1]
    ctx=multi.context_from_headers({"Authorization":"Bearer "+pair["access_token"]})
    entered,release=threading.Event(),threading.Event()
    original=f.auth.authenticate
    calls=[]
    def pause(header):
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
        return original(header)
    async def cookie(context):
        monkeypatch.setattr(f.auth,"authenticate",pause)
        return "dummy"
    async def send(*a,**kw):
        calls.append(1)
        raise AssertionError
    async def write(args,context):
        await multi.client.raw("save","TEST",{},context)
    monkeypatch.setattr(httpx.AsyncClient,"post",send)
    monkeypatch.setattr(multi.client,"cookie_header",cookie)
    tools=multi.runtime.tools["production"]
    name="kingdee_save_bill"
    tools[name]=replace(tools[name],handler=write,input_schema={"type":"object","properties":{}})
    with ThreadPoolExecutor(1) as pool:
        result=pool.submit(multi.call_tool,name,{},ctx)
        try:
            assert entered.wait(4)
            if action=="revoke":
                f.clients.revoke(client,pair["access_token"])
            elif action=="rotate":
                f.clients.refresh(client,pair["refresh_token"],f.upstream)
            else:
                with f.clients.db(True) as db:
                    db.execute("UPDATE clients SET expires=0" if action=="expire_registration"
                               else "UPDATE grants SET deadline=0")
        finally:
            release.set()
        assert result.result()["isError"]
        assert not calls


@pytest.mark.parametrize("missing",["key","path"])
def test_dcr_requires_audit(flow,tmp_path,monkeypatch,missing):
    for k,v in dict(MCP_AUTH_MODE="casdoor",MCP_AUTH_ISSUER_URL=flow.auth.issuer,
                    MCP_RESOURCE_SERVER_URL=RESOURCE,MCP_OAUTH_CLIENT_ID="fixed",
                    MCP_OAUTH_BINDINGS=str(tmp_path/"bindings.json"),MCP_BINDING_DB=str(tmp_path/"bind.db")).items():
        monkeypatch.setenv(k,v)
    logger=JsonAccessLogger(AccessLogConfig("" if missing=="path" else str(tmp_path/"audit"),
                                            audit_key=None if missing=="key" else b"x"*32))
    try:
        with pytest.raises(ValueError,match="audit"):
            KingdeeLiteApplication(access_logger=logger)
    finally:
        logger.close()


def test_pending_registration_quota_and_window(flow,monkeypatch):
    import kingdee_mcp.oauth_clients as oc
    from kingdee_mcp.binding import Rejected
    monkeypatch.setattr(oc,"PENDING_LIMIT",1)
    a=register(flow)
    first=redeem(flow,consent(flow,a))[1]
    second=register(flow)
    doc=json.dumps(dict(redirect_uris=[URI])).encode()
    assert flow.clients.register(doc)[0]==429
    assert flow.clients.authenticate(first["access_token"])
    with flow.clients.db(True) as db:
        db.execute("UPDATE clients SET expires=1 WHERE id=?", (second,))
    assert register(flow)!=second
    assert flow.clients.refresh(a,first["refresh_token"],flow.upstream)
    monkeypatch.setattr(oc.time,"monotonic",lambda:0)
    flow.limit("reg",1,60)
    monkeypatch.setattr(oc.time,"monotonic",lambda:59)
    with pytest.raises(Rejected):
        flow.limit("reg",1,60)
    monkeypatch.setattr(oc.time,"monotonic",lambda:60)
    flow.limit("reg",1,60)


@pytest.mark.parametrize("case",["timeout","commit","crash"])
def test_refresh_once_on_failure(flow,monkeypatch,case):
    client=register(flow)
    pair=redeem(flow,consent(flow,client))[1]
    calls=[]
    def upstream(**kwargs):
        calls.append(1)
        if case=="timeout":
            raise httpx.ReadTimeout("timeout")
        return SAMPLE.copy()
    if case=="commit":
        monkeypatch.setattr(flow.clients,"issue",lambda *a,**kw: (_ for _ in ()).throw(OSError()))
    if case=="crash":
        with flow.clients.db(True) as db:
            db.execute("UPDATE grants SET busy=1")
    for _ in range(2):
        with pytest.raises((httpx.ReadTimeout,AuthError,OSError)):
            flow.clients.refresh(client,pair["refresh_token"],upstream)
    assert len(calls)==(0 if case=="crash" else 1)
