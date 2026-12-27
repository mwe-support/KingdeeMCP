import base64
import hashlib
import json
import re
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest

from kingdee_mcp.binding import BindingFlow, BindingStore, Rejected, ORIGIN, BASE, COOKIE, verify_account


def verify(replies, calls):
    def post(url, **kwargs):
        calls.append((url, kwargs))
        return httpx.Response(200, json=replies.pop(0), request=httpx.Request("POST", url))
    cfg = SimpleNamespace(server_url=ORIGIN + "/k3cloud/", acct_id="test", app_id="app", app_secret="demo", lcid=2052)
    return verify_account(cfg, "test", "not-a-real-password", post)


def ok(uid):
    return {"LoginResultType": 1, "Context": {"UserId":uid}}


def test_password_not_forwarded_to_app():
    calls = []
    assert verify([ok(31), ok(31)], calls) == 31
    assert "ValidateUser." in calls[0][0] and "LoginByAppSecret." in calls[1][0]
    assert "not-a-real-password" not in str(calls[1])
    assert not any(op["follow_redirects"] or op["trust_env"] for _, op in calls)


@pytest.mark.parametrize("data,n", [
    ([{"LoginResultType": 0, "Message":"private error"}], 1),
    ([ok(1), {"LoginResultType": 0}], 2),
    ([ok(31), ok(42)], 2), ([ok(0)], 1)])
def test_failed_binding(data, n):
    calls = []
    with pytest.raises(Rejected) as exc:
        verify(data, calls)
    assert len(calls) == n and "private error" not in str(exc.value)


def test_one_use(monkeypatch, tmp_path):
    auth = SimpleNamespace(resource=ORIGIN + "/mcp")
    store = BindingStore(tmp_path / "test.db", "new")
    flow = BindingFlow(auth, None, store)
    from kingdee_mcp.binding import Login
    sid = flow.save("form", "good", Login("subject", None, {}, time.monotonic()+300))
    headers = {"Cookie": COOKIE + "=" + sid, "Origin": ORIGIN, "Content-Type":"application/x-www-form-urlencoded"}
    body = b"csrf=good&username=reader&password=dummy"
    monkeypatch.setattr("kingdee_mcp.binding.verify_account", lambda *args: 31)
    assert flow.handle("POST", BASE, {**headers, "Origin":"https://example.org"}, body)[0] == 400
    assert flow.handle("POST", BASE, headers, body)[0] == 200
    assert flow.handle("POST", BASE, headers, body)[0] == 400
    assert store.lookup("subject") == ("reader",31)
    assert BindingStore(tmp_path / "test.db", "old").lookup("subject") is None
    assert b"dummy" not in (tmp_path / "test.db").read_bytes()


def start(tmp_path, bound=False):
    from kingdee_mcp.binding import AUTHORIZE, CALLBACK, REDIRECT
    store = BindingStore(tmp_path / "flow.db", "new")
    if bound:
        store.add("employee", "reader", 31)
    def authenticate(header):
        assert header == "Bearer fake-access"
        return SimpleNamespace(operator="employee", kingdee_username="reader" if store.lookup("employee") else "")
    auth = SimpleNamespace(resource=ORIGIN + "/mcp", issuer="https://issuer.test",
                           client_id="test", authenticate=authenticate)
    cfg = SimpleNamespace(server_url=ORIGIN+"/k3cloud/", acct_id="test", app_id="app", app_secret="demo", lcid=2052)
    flow = BindingFlow(auth, cfg, store)
    flow.upstream = lambda **kw: {"access_token":"fake-access", "refresh_token":"fake-refresh", "expires_in":1800}
    verifier = "k" * 48
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    common = dict(client_id="test", redirect_uri=REDIRECT, resource=auth.resource)
    query = dict(common, state="codex-state", code_challenge=challenge, response_type="code", code_challenge_method="S256")
    for bad in [{"redirect_uri":"https://other.test"}, {"code_challenge_method":"plain"}, {"resource":"https://wrong.test"}]:
        assert flow.handle("GET", AUTHORIZE+"?"+urlencode(query | bad), {}, b"")[0] == 400
    status, sid, target = flow.handle("GET", AUTHORIZE+"?"+urlencode(query), {}, b"")
    assert status == 303
    state = parse_qs(urlsplit(target).query)["state"][0]
    cb = flow.handle("GET", CALLBACK+"?code=demo&state="+state, {"Cookie": COOKIE+"="+sid}, b"")
    return flow, cb, dict(common, grant_type="authorization_code", code_verifier=verifier)


def redeem(flow, result, params, expected=200):
    status, _, target = result
    assert status == 303 and target.startswith(params["redirect_uri"]+"?")
    query = parse_qs(urlsplit(target).query)
    assert query["state"] == ["codex-state"] and "fake-access" not in target
    body = urlencode(params | {"code":query["code"][0]}).encode()
    assert flow.exchange(body)[0] == expected
    assert flow.exchange(body)[0] == 400


def test_existing_binding(tmp_path):
    flow, result, params = start(tmp_path, True)
    redeem(flow, result, params)


def test_invalid_pkce(tmp_path):
    flow, result, params = start(tmp_path, True)
    redeem(flow, result, params | {"code_verifier":"x"*48}, 400)


def authorization():
    from kingdee_mcp.binding import REDIRECT
    return dict(client_id="test", redirect_uri=REDIRECT, resource=ORIGIN + "/mcp",
                scope="openid", response_type="code", state="private-state",
                code_challenge_method="S256", code_challenge="x" * 43)


@pytest.mark.parametrize("key", list(authorization()))
@pytest.mark.parametrize("problem", ["missing", "empty", "duplicate", "invalid"])
def test_authorization_issues(key, problem):
    from kingdee_mcp.binding import AUTHORIZE, BindingAudit
    flow = BindingFlow(SimpleNamespace(resource=ORIGIN + "/mcp", client_id="test",
                                       issuer="https://issuer.test"), None, None)
    params = authorization()
    if problem == "missing":
        del params[key]
    elif problem == "empty":
        params[key] = ""
    elif problem == "duplicate":
        params[key] = [params[key]] * 2
    else:
        params[key] = "private-marker" * (40 if key == "state" else 1)
    audit = BindingAudit()
    status, sid, body = flow.handle("GET", AUTHORIZE + "?" + urlencode(params, doseq=True), {}, b"", audit)
    if key == "scope" and problem == "missing":
        assert status == 303 and sid and body.startswith("https://issuer.test/")
        assert "oauth_errors" not in audit.event()
        return
    assert status == 400 and not sid and not flow.pending
    assert audit.event()["oauth_errors"] == {key: problem}
    assert key in body and audit.flow_id[:12] in body
    for secret in ("private-marker", "private-state", "x" * 43):
        assert secret not in body + json.dumps(audit.event())


@pytest.mark.parametrize("uri,reason", [
    ("http://127.0.0.1:18321/callback/generated-id", "path"),
    ("http://127.0.0.1:23456/callback", "port"),
    ("http://localhost:18321/callback", "host"),
    ("http://127.0.0.1:bad/callback", "invalid"),
    ("http://127.0.0.1:18321/callback?private-data", "invalid"),
])
def test_redirect_diagnostics(uri, reason):
    from kingdee_mcp.binding import AUTHORIZE, BindingAudit
    flow = BindingFlow(SimpleNamespace(resource=ORIGIN + "/mcp", client_id="test"), None, None)
    audit = BindingAudit()
    query = urlencode(authorization() | {"redirect_uri": uri})
    status, _, body = flow.handle("GET", AUTHORIZE + "?" + query, {}, b"", audit)
    assert status == 400 and audit.event()["oauth_errors"] == {"redirect_uri": reason}
    assert uri not in body + json.dumps(audit.event())


@pytest.mark.parametrize("raw,expected", [
    ("bad", "malformed"), ("x=1&" * 16 + "x=2", "too_many"),
    ("private-name=a&private-name=b", "duplicate"),
])
def test_untrusted_query_names(raw, expected):
    from kingdee_mcp.binding import AUTHORIZE, BindingAudit
    flow = BindingFlow(SimpleNamespace(resource=ORIGIN + "/mcp", client_id="test"), None, None)
    audit = BindingAudit()
    status, _, body = flow.handle("GET", AUTHORIZE + "?" + raw, {}, b"", audit)
    assert status == 400 and audit.event()["oauth_errors"]["query"] == expected
    assert "private-name" not in body + json.dumps(audit.event())


def test_http_binding_audit(tmp_path, monkeypatch, capsys):
    from kingdee_mcp.access_log import AccessLogConfig, JsonAccessLogger
    from kingdee_mcp.binding import CALLBACK
    from kingdee_mcp.mcp_lite import KingdeeLiteApplication, create_http_server

    log = tmp_path / "access.jsonl"
    bindings = tmp_path / "bindings.json"
    bindings.write_text("{}")
    for k, v in {
        "MCP_AUTH_MODE": "casdoor", "MCP_AUTH_ISSUER_URL": "https://issuer.test",
        "MCP_RESOURCE_SERVER_URL": ORIGIN + "/mcp", "MCP_OAUTH_CLIENT_ID": "test",
        "MCP_OAUTH_BINDINGS": str(bindings), "MCP_BINDING_DB": str(tmp_path / "new.db"),
        "KINGDEE_SERVER_URL": ORIGIN + "/k3cloud/", "KINGDEE_ACCT_ID": "test",
        "KINGDEE_APP_SEC": "hidden-application-secret",
    }.items():
        monkeypatch.setenv(k, v)
    logger = JsonAccessLogger(AccessLogConfig(str(log), audit_key=b"s"*32))
    app = KingdeeLiteApplication(access_logger=logger)
    flow = app.binding
    flow.upstream = lambda **kw: {"access_token": "private-access", "refresh_token": "private-refresh"}
    flow.auth.authenticate = lambda h: SimpleNamespace(operator="private-employee", kingdee_username="")
    answers = iter([{"Message": "密码错误: secret-detail"}, ok(31),
                    {"Message": "该用户未授权 secret-detail"}, ok(31), ok(31)])
    def fake(url, **kwargs):
        return httpx.Response(200, json=next(answers), request=httpx.Request("POST", url))
    monkeypatch.setattr("kingdee_mcp.binding.verify_account",
                        lambda *args: verify_account(*args, post=fake))
    server = create_http_server("127.0.0.1", 0, app)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    secrets = ["hidden-application-secret", "private-access", "private-refresh", "private-employee",
               "private-password", "private-code", "private-bearer", "secret-detail", "测试用户"]
    ids = []
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False,
                          headers={"Authorization":"Bearer private-bearer", "X-Real-IP":"192.0.2.45"}) as c:
            from kingdee_mcp.binding import AUTHORIZE, REDIRECT
            secrets.extend(["private-state", "private-suffix", "x" * 43, "private-token"])
            params = authorization()
            bad = params | {"redirect_uri": REDIRECT + "/private-suffix",
                            "resource": [params["resource"]] * 2, "access_token": "private-token"}
            r = c.get(AUTHORIZE, params=bad)
            assert r.status_code == 400 and "location" not in r.headers
            assert "redirect_uri" in r.text and "resource" in r.text and "重复" in r.text
            assert not any(s in r.text for s in secrets)
            failure_id = r.headers["X-Request-ID"]
            failure_page = r.text
            r = c.get(BASE)
            ids.append(r.headers["X-Request-ID"])
            state = parse_qs(urlsplit(r.headers["location"]).query)["state"][0]
            secrets.extend([state, r.cookies[COOKIE]])
            r = c.get(CALLBACK, params={"code":"private-code","state":state},
                      headers={"Cookie": COOKIE+"="+r.cookies[COOKIE]})
            ids.append(r.headers["X-Request-ID"])
            for _ in range(3):
                csrf = re.search('name="csrf" value="([^"]+)"', r.text)[1]
                secrets.extend([csrf, r.cookies[COOKIE]])
                r = c.post(BASE, headers={"Origin":ORIGIN,"Cookie":COOKIE+"="+r.cookies[COOKIE]},
                           data={"csrf":csrf,"username":"测试用户","password":"private-password"})
                ids.append(r.headers["X-Request-ID"])
                assert r.status_code == 200
    finally:
        server.shutdown()
        worker.join()
        server.server_close()
        app.close()
    saved = log.read_text(encoding="utf-8")
    out, err = capsys.readouterr()
    assert not any(s in saved + out + err for s in secrets)
    events = [json.loads(line) for line in saved.splitlines()]
    failure = events.pop(0)
    assert failure["request_id"] == failure_id and failure["flow_id"][:12] in failure_page
    assert failure["outcome"] == "invalid_request" and failure["http_status"] == 400
    assert failure["oauth_errors"] == {"resource": "duplicate", "redirect_uri": "path"}
    assert [e["outcome"] for e in events] == [
        "binding_started","binding_required","invalid_credentials","webapi_unauthorized","binding_success"]
    assert all(e["event"] == "kingdee_binding" and e["client_ip"] == "127.0.0.1" for e in events)
    assert len({e["flow_id"] for e in events}) == 1
    assert [e["request_id"] for e in events] == ids and len(set(ids)) == 5
    assert [e["status"] for e in events[-3:]] == ["error","error","success"]
    assert [e["binding_created"] for e in events] == [False]*4 + [True]
    assert len({e["subject_ref"] for e in events[1:]}) == 1
    assert len({e["account_ref"] for e in events[2:]}) == 1
    assert len(events[-1]["account_ref"]) == len(events[-1]["subject_ref"]) == 64


@pytest.mark.parametrize("reason,outcome", [
    (Rejected("redacted"), "invalid_request"),
    (httpx.ReadTimeout("redacted"), "upstream_timeout"),
    (httpx.ConnectError("redacted"), "upstream_error"),
])
def test_audit_failure_classes(tmp_path, monkeypatch, reason, outcome):
    from kingdee_mcp.binding import BindingAudit
    flow, (_, sid, markup), _ = start(tmp_path)
    def fail(*args):
        raise reason
    monkeypatch.setattr("kingdee_mcp.binding.verify_account", fail)
    csrf = re.search('name="csrf" value="([^"]+)"',markup)[1]
    headers = {"Cookie": COOKIE+"="+sid, "Origin": ORIGIN, "Content-Type":"application/x-www-form-urlencoded"}
    body = urlencode(dict(csrf=csrf, username="reader", password="dummy")).encode()
    audit = BindingAudit()
    assert flow.handle("POST", BASE, headers, body, audit)[0] == 200
    assert audit.event()["outcome"] == outcome
    assert audit.event()["account_ref"] is None and audit.event()["subject_ref"] is None
    assert "redacted" not in json.dumps(audit.event())
    replay = BindingAudit()
    assert flow.handle("POST", BASE, headers, body, replay)[0] == 400
    assert replay.event()["outcome"] == "expired_or_replayed"


@pytest.mark.parametrize("responses,message", [
    ([{"LoginResultType":0, "Message":"wrong private password"}], "账号验证未通过，原因未确认"),
    ([{"LoginResultType":0, "Message":"用户名或密码错误"}], "账号或密码错误"),
    ([ok(31), {"LoginResultType":0, "Message":"用户不在应用授权范围"}], "不在 WebAPI 应用授权范围"),
    ([ok(31), {"LoginResultType":0, "Message":"该用户未授权"}], "不在 WebAPI 应用授权范围"),
    ([ok(31), {"LoginResultType":0, "Message":"app config"}], "应用配置"),
    ([{"LoginResultType":0, "MessageCode":11}], "WebAPI 用户白名单"),
    ([ok(31), {"LoginResultType":0, "Message":"该第三方应用不允许用户登录"}], "指定用户登录"),
])
def test_retry_in_same_login(tmp_path, monkeypatch, responses, message):
    flow, first, params = start(tmp_path)
    answers = list(responses)
    calls = []
    def mock_post(url, **kw):
        calls.append(url)
        return httpx.Response(200,json=answers.pop(0),request=httpx.Request("POST",url))
    monkeypatch.setattr("kingdee_mcp.binding.verify_account",lambda *args:verify_account(*args,post=mock_post))
    def submit(result):
        status, sid, markup = result
        assert status == 200
        csrf = re.search('name="csrf" value="([^"]+)"',markup)[1]
        headers = {"Cookie": COOKIE+"="+sid, "Origin": ORIGIN, "Content-Type":"application/x-www-form-urlencoded"}
        return flow.handle("POST", BASE, headers, urlencode(dict(csrf=csrf, username="reader",password="dummy-pass")).encode())
    retry = submit(first)
    assert retry[0] == 200 and retry[1] != first[1] and message in retry[2]
    assert 'role="alert"' in retry[2] and 'value="reader"' in retry[2]
    assert all(x not in retry[2] for x in ("dummy-pass", "fake-access", "wrong private password"))
    assert not flow.store.lookup("employee") and len(calls) == len(responses)
    assert submit(first)[0] == 400
    answers.extend([ok(31),ok(31)])
    result = submit(retry)
    assert flow.store.lookup("employee") == ("reader",31)
    redeem(flow, result, params)
