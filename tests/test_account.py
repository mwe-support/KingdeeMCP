import re
import threading
from urllib.parse import parse_qs, urlencode, urlsplit
from dataclasses import replace

import pytest

from kingdee_mcp.auth import AuthError
from kingdee_mcp.binding import ACCOUNT, CALLBACK, COOKIE, ORIGIN, BindingAudit, Outcome, Rejected
from tests.test_centers import gateway


class Browser:
    def __init__(self, gateway, monkeypatch):
        self.flow = gateway.binding
        self.store = self.flow.store
        self.user = "employee"
        self.sid = ""
        self.html = ""
        monkeypatch.setattr(self.flow, "upstream", lambda **kwargs: {"access_token":"hidden-access"})
        monkeypatch.setattr(self.flow.auth, "authenticate", lambda token: self.store.select(self.user))

    def request(self, path=ACCOUNT, data=None, origin=ORIGIN):
        self.audit = BindingAudit(b"a"*32)
        headers = {"Cookie": COOKIE+"="+self.sid, "Origin":origin,
                   "Content-Type":"application/x-www-form-urlencoded"}
        code, self.sid, self.html = self.flow.handle("GET" if data is None else "POST",
            path, headers, urlencode(data or {}).encode(), self.audit)
        assert "hidden-access" not in self.html and "fake-password" not in self.html
        return code

    def sign_in(self, expect=303, switch=None):
        assert self.request()==303
        q = parse_qs(urlsplit(self.html).query)
        assert q["code_challenge_method"] == ["S256"]
        if switch:
            self.user=switch
        assert self.request(CALLBACK+"?code=test&state="+q["state"][0]) == expect
        if expect == 303:
            assert self.html == ACCOUNT
            assert self.request() == 200
        return q

    def submit(self, action, **kwargs):
        csrf = re.search('name="csrf" value="([^"]+)"', self.html)[1]
        return self.request(data=dict(action=action, csrf=csrf, **kwargs))

    def reload(self):
        assert self.html == ACCOUNT and self.request() == 200


@pytest.fixture
def browser(gateway, monkeypatch):
    b = Browser(gateway,monkeypatch)
    history = b.store.centers["history"]
    gateway.runtime.budget.local["sandbox"] = threading.BoundedSemaphore(1)
    b.store.centers["sandbox"] = replace(history, name="测试中心", environment="test", self_binding=False,
        config=replace(history.config, center_id="sandbox", acct_id="test-db"))
    return b


def grant(b):
    with b.store.connect() as db:
        db.execute("INSERT INTO test_grants VALUES(?,?,?,?,?,?)",
                   (b.store.issuer,b.user,"sandbox","test-db","tester",87))


def test_account_add_set_default(browser,monkeypatch):
    b=browser
    b.sign_in()
    assert "测试中心" not in b.html and "正式中心" in b.html
    assert b.submit("add",center="history",version=0)==303
    b.reload()
    calls=[]
    def verify(cfg,user,password):
        calls.append(cfg.center_id)
        if len(calls)==1:
            raise Rejected("账号或密码错误",Outcome.BAD_CREDENTIALS)
        return 65
    monkeypatch.setattr("kingdee_mcp.account.verify_account",verify)
    assert b.submit("confirm",username="other",password="fake-password")==303
    b.reload()
    assert "账号或密码错误" in b.html and 'value="other"' in b.html
    assert "history" not in b.store.contexts(b.user)
    assert b.submit("confirm",username="other",password="fake-password")==303
    b.reload()
    assert calls==["history","history"]
    assert b.submit("default",center="history",version=1)==303
    b.reload()
    assert b.store.select(b.user).center_id=="history"
    assert b.submit("end")==200 and not b.sid


def test_no_sandbox_by_forgery(browser):
    browser.sign_in()
    assert browser.submit("add",center="sandbox",version=0)==400
    assert browser.audit.outcome == Outcome.DENIED


def test_pilot_account_and_uid(browser,monkeypatch):
    b=browser
    grant(b)
    b.sign_in()
    assert "测试中心" in b.html
    assert b.submit("add",center="sandbox",version=0)==303
    b.reload()
    assert "readonly" in b.html
    monkeypatch.setattr("kingdee_mcp.account.verify_account", lambda *args: 86)
    assert b.submit("confirm",username="tester",password="fake-password")==400
    assert "sandbox" not in b.store.contexts(b.user)
    b.sign_in()
    assert b.submit("add",center="sandbox",version=0)==303
    b.reload()
    monkeypatch.setattr("kingdee_mcp.account.verify_account",lambda *args:87)
    assert b.submit("confirm",username="tester",password="fake-password")==303
    b.reload()
    assert "read" in b.store.select(b.user,"sandbox").allowed_tools
    assert b.submit("default",center="sandbox",version=1)==400
    assert b.store.preferred(b.user)=="production"
    with b.store.connect() as db:
        db.execute("DELETE FROM test_grants")
    assert "sandbox" not in b.store.contexts(b.user)


def test_rebind_failure_preserves_previous_and_success_rotates(browser,monkeypatch):
    b=browser
    b.sign_in()
    old=b.store.select(b.user)
    assert b.submit("rebind",center="production",version=1)==200
    assert b.sign_in()["prompt"] == ["login"]
    def failed(*args):
        raise Rejected("不在授权范围",Outcome.UNAUTHORIZED)
    monkeypatch.setattr("kingdee_mcp.account.verify_account",failed)
    assert b.submit("confirm",username="new",password="fake-password")==303
    assert b.store.select(b.user)==old
    b.reload()
    monkeypatch.setattr("kingdee_mcp.account.verify_account",lambda *args:82)
    assert b.submit("confirm",username="new",password="fake-password")==303
    assert b.audit.outcome==Outcome.REBOUND
    assert b.store.select(b.user).expected_user_id == 82
    with pytest.raises(AuthError):
        b.store.check(old)


def test_remove_preserves_permission_and_no_replay(browser):
    b=browser
    b.store.change_role(b.user,"production","read",1)
    b.sign_in()
    assert b.submit("remove",center="production",version=2)==200
    b.sign_in()
    before=b.sid,b.html
    assert b.submit("confirm")==303
    assert not b.store.contexts(b.user)
    assert b.audit.outcome==Outcome.REMOVED
    b.sid,b.html=before
    assert b.submit("confirm")==400
    b.store.add(b.user,"other",987)
    ctx=b.store.select(b.user)
    assert "read" in ctx.allowed_tools and ctx.binding_version==4


def test_wrong_user_on_reauth(browser):
    browser.sign_in()
    assert browser.submit("remove",center="production",version=1)==200
    browser.sign_in(expect=400,switch="other")
    assert browser.audit.outcome==Outcome.DENIED
    assert browser.store.lookup("employee")==("shared",123)


def test_csrf_origin_and_stale_admin_change(browser):
    b=browser
    b.sign_in()
    orig=b.sid,b.html
    assert b.request(data={"csrf":"fake","action":"end"})==400
    b.sid,b.html=orig
    assert b.request(data={"action":"end"},origin="https://other.test")==400
    b.sid,b.html=orig
    assert b.submit("remove",center="production",version=1)==200
    b.sign_in()
    b.store.change_role(b.user,"production","disabled",1)
    assert b.submit("confirm")==400
    assert b.store.lookup(b.user)==("shared",123)


def test_disabled_cannot_unbind_or_escalate(browser):
    b=browser
    b.sign_in()
    b.store.change_role(b.user,"production","disabled",1)
    assert b.submit("remove",center="production",version=1)==400
    assert b.store.lookup(b.user)==("shared",123)
    with pytest.raises(AuthError):
        b.store.update_account(b.user,"production","rebind",2,"other",12)


def test_pilot_cannot_choose_another_account(browser,monkeypatch):
    b=browser
    grant(b)
    b.sign_in()
    assert b.submit("add",center="sandbox",version=0)==303
    b.reload()
    monkeypatch.setattr("kingdee_mcp.account.verify_account",lambda *args:pytest.fail("must not call ERP"))
    assert b.submit("confirm",username="not-allowed",password="fake-password")==400
    assert "sandbox" not in b.store.contexts(b.user)
