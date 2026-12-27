"""First-use binding on a dedicated HTTPS route. No browser credentials in MCP."""
import base64
import hashlib
import hmac
import html
import re
from dataclasses import dataclass, field, replace
from enum import Enum
import secrets
import sqlite3
import threading
import time
import uuid
from contextlib import nullcontext
from contextvars import ContextVar
from http.cookies import SimpleCookie
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from . import ha_transport
from oauthlib.oauth2.rfc6749.grant_types.authorization_code import AuthorizationCodeGrant

from .auth import AuthError
from .centers import check_staff_access
from .kingdee_session import account_matches
from .site_config import SITE
from .oauth_clients import ClientStore, REGISTER, REVOKE, references

BASE = "/mcp/bind"
ACCOUNT = "/mcp/account"
CALLBACK = BASE + "/callback"
COOKIE = "__Host-kd_login"
ORIGIN = SITE.origin
K3 = ORIGIN + "/k3cloud/Kingdee.BOS.WebApi.ServicesStub.AuthService."
AUTHORIZE = "/mcp/oauth/authorize"
TOKEN = "/mcp/oauth/token"
REDIRECT = "http://127.0.0.1:18321/callback"


class Outcome(str, Enum):
    MANAGE = "account_view"
    REBOUND = "binding_replaced"
    REMOVED = "binding_removed"
    DEFAULT = "default_changed"
    DENIED = "account_denied"
    CONSENT = "client_authorized"
    STARTED = "binding_started"
    REQUIRED = "binding_required"
    EXISTING = "already_bound"
    CREATED = "binding_success"
    BAD_CREDENTIALS = "invalid_credentials"
    USER_FAILED = "user_validation_failed"
    ALLOWLIST_DENIED = "webapi_allowlist_denied"
    UNAUTHORIZED = "webapi_unauthorized"
    APP_FAILED = "webapi_login_failed"
    MISMATCH = "identity_mismatch"
    SYSTEM_ACCOUNT = "system_account_denied"
    RATE_LIMIT = "rate_limited"
    EXPIRED = "expired_or_replayed"
    BAD_ORIGIN = "invalid_origin"
    INVALID = "invalid_request"
    CONFLICT = "binding_conflict"
    AUTH_FAILED = "oauth_failed"
    TIMEOUT = "upstream_timeout"
    UNAVAILABLE = "upstream_error"
    STORAGE = "storage_error"
    INTERNAL = "internal_error"


@dataclass
class BindingAudit:
    key: bytes | None = field(default=None, repr=False)
    flow_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    outcome: Outcome = Outcome.INVALID
    subject_ref: str | None = None
    account_ref: str | None = None
    created: bool = False
    center_id: str | None = None
    oauth_errors: dict[str, str] = field(default_factory=dict)
    redirect: str = ""
    dynamic: bool = False
    refs: dict = field(default_factory=dict)

    def link(self, client, family=None, reason=None):
        self.refs.update(references(self.key, client, family))
        if reason:
            self.refs["oauth_reason"] = reason

    def identify(self, subject, username=""):
        if self.key:
            self.subject_ref = hmac.digest(self.key, ("subject:" + subject).encode(), "sha256").hex()
            if username:
                self.account_ref = hmac.digest(self.key, ("username:" + username).encode(), "sha256").hex()

    def event(self):
        # Never serialize the audit object, request, login, response or exception.
        ok = self.outcome in {Outcome.STARTED, Outcome.REQUIRED, Outcome.EXISTING, Outcome.CREATED,
                              Outcome.MANAGE, Outcome.REBOUND, Outcome.REMOVED, Outcome.DEFAULT, Outcome.CONSENT}
        return {"event": "kingdee_binding", "outcome": self.outcome.value, **self.refs,
                "status": "success" if ok else "error", "flow_id": self.flow_id,
                "subject_ref": self.subject_ref, "account_ref": self.account_ref,
                "binding_created": self.created,
                **({"oauth_errors": self.oauth_errors} if self.oauth_errors else {})}


@dataclass(frozen=True)
class Request:
    state: str
    challenge: str
    client: str
    redirect: str


@dataclass(frozen=True)
class Login:
    subject: str
    request: Request | None
    tokens: dict
    deadline: float
    flow_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    approved: str = ""
    family: str = ""


def fields(raw):
    values = parse_qs(raw, keep_blank_values=True, strict_parsing=True, max_num_fields=16)
    if any(len(v) != 1 for v in values.values()):
        raise ValueError("duplicate parameter")
    return {k: v[0] for k, v in values.items()}


class Rejected(Exception):
    def __init__(self, message, outcome=Outcome.INVALID):
        super().__init__(message)
        self.outcome = outcome


_REASONS = {
    "missing": "缺失", "empty": "为空", "duplicate": "重复传入",
    "invalid": "不符合要求", "path": "路径不匹配", "port": "端口不匹配",
    "host": "主机不匹配", "malformed": "格式错误", "too_many": "参数过多",
}


def redirect_issue(value):
    # Classification only. Never accept a normalized or partial match.
    try:
        actual, expected = urlsplit(value), urlsplit(REDIRECT)
        if actual.scheme == expected.scheme:
            if actual.hostname != expected.hostname:
                return "host"
            if actual.port != expected.port:
                return "port"
            if actual.path != expected.path:
                return "path"
    except ValueError:
        pass
    return "invalid"


def authorization_message(audit):
    errors = audit.oauth_errors
    lines = ["客户端授权参数有误，尚未进入钉钉登录。"]
    lines.extend(f"{name}：{_REASONS[reason]}" for name, reason in errors.items())
    if "redirect_uri" in errors and audit.dynamic:
        lines.append("回调地址与客户端注册不符，请在客户端重新授权。")
    elif "redirect_uri" in errors:
        lines.append(f"请同时设置回调端口 {urlsplit(REDIRECT).port} 和完整地址 {REDIRECT}，不要追加路径。")
    if errors.get("resource") == "duplicate":
        lines.append("只发送一次 resource。若 Codex 已自动添加，请移除额外的 oauth_resource。")
    if "scope" in errors:
        lines.append("权限范围仅使用 openid。")
    if "client_id" in errors and audit.dynamic:
        lines.append("客户端注册无效或已过期，请重新连接。")
    elif "client_id" in errors:
        lines.append("请使用管理员提供的预注册客户端 ID。")
    if "code_challenge_method" in errors or "code_challenge" in errors:
        lines.append("请启用 PKCE（S256）。")
    lines.append("请检查配置后从客户端重新登录。")
    lines.append(f"诊断编号：{audit.flow_id[:12]}")
    return "\n".join(lines)


class BindingStore:
    def __init__(self, filename, account):
        self.filename, self.account = filename, account
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS bindings (
                account TEXT, subject TEXT, username TEXT NOT NULL, uid INTEGER NOT NULL,
                created INTEGER NOT NULL, PRIMARY KEY(account, subject))""")

    def connect(self):
        return sqlite3.connect(self.filename, timeout=2)

    def lookup(self, subject):
        with self.connect() as db:
            return db.execute("SELECT username, uid FROM bindings WHERE account=? AND subject=?",
                              (self.account, subject)).fetchone()

    def add(self, subject, username, uid):
        with self.connect() as db:
            db.execute("INSERT INTO bindings VALUES (?, ?, ?, ?, ?)",
                       (self.account, subject, username, uid, int(time.time())))


_verifying_subject = ContextVar("verifying_subject", default=None)


def verify_for(subject, verifier, cfg, username, password):
    check_staff_access(subject)
    token = _verifying_subject.set(subject)
    try:
        return verifier(cfg, username, password)
    finally:
        _verifying_subject.reset(token)
        check_staff_access(subject)


def verify_account(cfg, username, password, post=httpx.post):
    if cfg.server_url.rstrip("/") + "/" != ORIGIN + "/k3cloud/" or not cfg.acct_id:
        raise Rejected("数据中心配置异常，请联系管理员。")
    if not username or len(username) > 100 or not password or len(password) > 256:
        raise Rejected("请填写有效的金蝶账号和密码。")
    if username.casefold() in {"administrator", "admin", "guest"}:
        raise Rejected("系统账号不能自助绑定。", Outcome.SYSTEM_ACCOUNT)
    def login(action, fields, error):
        subject = _verifying_subject.get()
        if subject is not None:
            check_staff_access(subject)
        trust = {"verify": ha_transport.trust()} if ha_transport.enabled() and post is httpx.post else {}
        response = post(K3 + action + ".common.kdsvc", **trust,
                        json={"parameters": [cfg.acct_id, username, *fields, cfg.lcid]},
                        follow_redirects=False, trust_env=False, timeout=10)
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict) or result.get("LoginResultType") != 1:
            if isinstance(result, dict):
                detail = "".join(str(result.get("Message", "")).split()).casefold()
                # Both login endpoints check the center's user list, independently of app grants.
                if str(result.get("MessageCode", "")).strip() == "11" or "未指定允许调用webapi接口" in detail:
                    raise Rejected(
                        "该账号未获当前数据中心的 WebAPI 调用许可。请联系金蝶管理员将账号加入该中心的 WebAPI 用户白名单后再试。",
                        Outcome.ALLOWLIST_DENIED,
                    )
                if action == "ValidateUser" and any(hint in detail for hint in (
                        "密码错误", "密码不正确", "密码有误", "密码不匹配", "用户名或密码无效")):
                    raise Rejected("金蝶账号或密码错误。请核对账号并重新输入密码。", Outcome.BAD_CREDENTIALS)
                app_denied = "第三方应用" in detail and "不允许用户" in detail and "登录" in detail
                if action == "LoginByAppSecret" and (app_denied or any(hint in detail for hint in (
                        "未授权", "没有授权", "不在授权", "未被授权", "不在指定用户",
                        "不允许此用户", "未获得授权", "未对该用户授权", "不在应用授权范围",
                        "未指定允许调用接口"))):
                    raise Rejected("账号和密码已验证，但该账号不在 WebAPI 应用授权范围。请联系管理员在当前数据中心的"
                                   "「第三方系统登录授权」中，将该账号添加到对应 MCP 应用的「指定用户登录」列表。", Outcome.UNAUTHORIZED)
            raise Rejected(error, Outcome.USER_FAILED if action == "ValidateUser" else Outcome.APP_FAILED)
        ctx = result.get("Context") or {}
        if not isinstance(ctx, dict) or str(ctx.get("UserName", "")).casefold() in {"administrator", "admin", "guest"}:
            raise Rejected("不能绑定系统账号。", Outcome.SYSTEM_ACCOUNT)
        uid = int(ctx.get("UserId") or 0)
        if uid <= 0 or not account_matches(ctx, cfg.acct_id, required=bool(getattr(cfg, "center_id", "")),
                                           expected_name=getattr(cfg, "expected_center_name", "")):
            raise Rejected("无法确认金蝶用户或数据中心，未绑定。", Outcome.MISMATCH)
        return uid
    uid = login("ValidateUser", [password], "金蝶账号验证未通过，原因未确认。请核对数据中心和账号，或联系管理员检查登录限制。")
    app_uid = login("LoginByAppSecret", [cfg.app_id, cfg.app_secret],
                    "金蝶登录成功，但 WebAPI 应用登录失败。请管理员核对指定用户授权和应用配置。")
    if uid != app_uid:
        raise Rejected("应用登录与密码验证返回的用户不一致，未绑定。", Outcome.MISMATCH)
    return uid


def page(message, csrf="", username="", *, error=False, title="金蝶账号绑定"):
    form = ""
    if csrf:
        form = f"""<form method="post" action="{BASE}" autocomplete="off">
        <input type="hidden" name="csrf" value="{csrf}">
        <label>金蝶账号<input name="username" maxlength="100" required autocomplete="off" value="{html.escape(username, quote=True)}"></label>
        <label>金蝶密码<input name="password" type="password" maxlength="256" required autocomplete="off"></label>
        <button>验证并绑定</button></form>
        <small>此页由企业 MCP 网关提供，非金蝶官方登录页。密码仅用于本次金蝶验证，不存储。</small>"""
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title>
    <style>body{{font:16px/1.65 system-ui;color:#183031;background:#f5f8f8;margin:0}}
    main{{width:min(88%,400px);margin:10vh auto}}b{{color:#087965}}h1{{font-size:26px}}
    label,small{{display:block;margin:16px 0}}input,button{{font:inherit;width:100%;box-sizing:border-box;
    padding:10px 12px;border:1px solid #b0c6c7;border-radius:6px;margin-top:5px}}
    button{{background:#086b5b;color:white;cursor:pointer}}small{{color:#506166}}
    [role=status]{{white-space:pre-line;overflow-wrap:anywhere}}
    [role=alert]{{color:#a02619;background:#fff0ed;padding:12px;border-left:3px solid #ba392e;
    white-space:pre-line;overflow-wrap:anywhere}}</style>
    <main><b>Kingdee MCP · MWE SSO</b><h1>{html.escape(title)}</h1>
    <p role="{'alert' if error else 'status'}">{html.escape(message)}</p>{form}</main></html>"""


class BindingFlow:
    def __init__(self, verifier, cfg, store):
        if verifier.resource != ORIGIN + "/mcp":
            raise ValueError("Binding requires the configured HTTPS MCP resource")
        self.auth, self.cfg, self.store = verifier, cfg, store
        self.clients = ClientStore.configured(verifier)
        self.centers = getattr(verifier, "centers", None)
        self.accounts = None
        self.fixed = None
        if self.centers:
            from .account import AccountFlow
            self.accounts = AccountFlow(self)
            self.fixed = self.clients or ClientStore.fixed_only(verifier, store.filename)
        self.pending = {}
        self.lock = threading.Lock()
        self.recent = {}

    def limit(self, key, count, window=300):
        with self.lock:
            now = time.monotonic()
            self.recent = {k: v for k, v in self.recent.items() if v[0] > now}
            until, used = self.recent.get(key, (now + window, 0))
            if used >= count or len(self.recent) >= 2000:
                raise Rejected("尝试次数过多，请稍后重试。", Outcome.RATE_LIMIT)
            self.recent[key] = until, used + 1

    def save(self, stage, secret, value, ttl=300):
        with self.lock:
            now = time.monotonic()
            self.pending = {k: v for k, v in self.pending.items() if v[0] > now}
            if len(self.pending) >= 512:
                raise Rejected("当前请求较多，请稍后重试。", Outcome.RATE_LIMIT)
            sid = secrets.token_urlsafe(32)
            self.pending[sid] = (now + ttl, stage, secret, value)
            return sid

    def take(self, headers, stage, secret):
        cookies = SimpleCookie(headers.get("Cookie", ""))
        try:
            sid = cookies[COOKIE].value
            with self.lock:
                exp, saved_stage, expected, value = self.pending[sid]
                if saved_stage != stage or not secrets.compare_digest(expected, secret):
                    raise Rejected("绑定请求失效，请重新开始。", Outcome.EXPIRED)
                del self.pending[sid]
        except KeyError:
            raise Rejected("绑定请求失效，请重新开始。", Outcome.EXPIRED) from None
        if exp <= time.monotonic():
            raise Rejected("绑定请求失效，请重新开始。", Outcome.EXPIRED)
        return value

    def form(self, login, message, username="", error=False):
        csrf = secrets.token_urlsafe(32)
        return 200, self.save("form", csrf, login), page(message, csrf, username, error=error)

    def metadata(self):
        return {**({"registration_endpoint": ORIGIN + REGISTER} if self.clients else {}),
                **({"revocation_endpoint": ORIGIN + REVOKE,
                    "revocation_endpoint_auth_methods_supported": ["none"]} if self.clients or self.fixed else {}),
                "issuer": self.auth.resource, "authorization_endpoint": ORIGIN + AUTHORIZE,
                "token_endpoint": ORIGIN + TOKEN, "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "authorization_response_iss_parameter_supported": True,
                "token_endpoint_auth_methods_supported": ["none"],
                "code_challenge_methods_supported": ["S256"], "scopes_supported": ["openid"]}

    def authorize(self, query, audit):
        errors = audit.oauth_errors
        try:
            values = parse_qs(query, keep_blank_values=True, strict_parsing=True, max_num_fields=16)
        except ValueError:
            errors["query"] = "too_many" if query.count("&") >= 16 else "malformed"
            raise Rejected(authorization_message(audit)) from None

        # Only server-defined names and reason codes may reach the page or audit log.
        expected = {"client_id": self.auth.client_id, "redirect_uri": REDIRECT,
                    "response_type": "code", "resource": self.auth.resource, "scope": "openid",
                    "code_challenge_method": "S256", "state": None, "code_challenge": None}
        client = values.get("client_id", [""])[0]
        redirect = values.get("redirect_uri", [""])[0]
        if self.clients and client.startswith("kd_") and client != self.auth.client_id:
            audit.dynamic = True
            if self.clients.redirects(client):
                expected["client_id"] = client
                if self.clients.allowed(client, redirect):
                    expected["redirect_uri"] = redirect
                else:
                    errors["redirect_uri"] = "invalid"
        for key, required in expected.items():
            items = values.get(key)
            if not items:
                if key != "scope":
                    errors[key] = "missing"
            elif len(items) != 1:
                errors[key] = "duplicate"
            elif not items[0]:
                errors[key] = "empty"
            elif required is not None and items[0] != required:
                errors[key] = redirect_issue(items[0]) if key == "redirect_uri" else "invalid"
            elif key == "state" and len(items[0]) > 512:
                errors[key] = "invalid"
            elif key == "code_challenge" and not re.fullmatch(r"[A-Za-z0-9_-]{43}", items[0]):
                errors[key] = "invalid"
        if any(len(v) > 1 for k, v in values.items() if k not in expected):
            errors["query"] = "duplicate"
        if errors:
            raise Rejected(authorization_message(audit))
        if audit.dynamic:
            audit.link(client, reason="authorization_started")
        return Request(values["state"][0], values["code_challenge"][0], client, redirect)

    def finish(self, login, audit):
        if not login.request:
            return 200, "", page("此员工已绑定金蝶账号。请返回 Codex。")
        if time.monotonic() >= login.deadline:
            raise Rejected("本次登录已过期，请从 Codex 重新登录。", Outcome.EXPIRED)
        if login.request.client != self.auth.client_id:
            audit.redirect = login.request.redirect
            stamp, permissions = self.clients.snapshot(login)
            login = replace(login, approved=stamp, family=secrets.token_urlsafe(24))
            audit.link(login.request.client, login.family, "consent_shown")
            csrf = secrets.token_urlsafe(32)
            sid = self.save("consent", csrf, login)
            prompt = page("仅在你本人刚从客户端发起登录时允许访问。\n授权的数据中心、账号和权限：\n"
                          + "\n".join(permissions) + "\n回调地址：" + login.request.redirect,
                          title="授权金蝶 MCP 客户端")
            form = (f'<form method="post" action="{BASE}"><input type="hidden" name="consent" value="{csrf}">'
                    '<button name="decision" value="allow">允许访问</button>'
                    '<button name="decision" value="deny">取消</button></form>')
            return 200, sid, prompt.replace("</main>", form + "</main>")
        return self.complete(login)

    def complete(self, login):
        code = self.save("code", "", login, ttl=60)
        destination = login.request.redirect + "?" + urlencode(dict(
            code=code, state=login.request.state, iss=self.auth.resource))
        # Cursor hands off via its web portal. A user-initiated navigation
        # survives browser restrictions on app launches after a form redirect.
        if login.request.redirect == "https://www.cursor.com/agents/mcp/oauth/callback":
            link = html.escape(destination, quote=True)
            message = page("授权已确认。请在 60 秒内点击下方链接，返回本机客户端。不要复制或转发链接。",
                           title="返回客户端")
            return 200, "", message.replace("</main>", (
                f'<a href="{link}" rel="noreferrer" referrerpolicy="no-referrer">返回 Cursor</a></main>'))
        return 303, "", destination

    def revoke(self, client, token, audit=None):
        if client == self.auth.client_id and self.fixed:
            self.fixed.revoke(self.fixed.fixed_client, token, audit)
        elif self.clients and client.startswith("kd_"):
            self.clients.revoke(client, token, audit)

    def exchange(self, body, audit=None):
        audit = audit or BindingAudit()
        try:
            q = fields(body.decode())
            client = q.get("client_id", "")
            dynamic = client != self.auth.client_id
            if dynamic and (not self.clients or not self.clients.redirects(client)):
                return 400, {"error": "invalid_client"}
            if (q.get("resource", self.auth.resource) != self.auth.resource
                    or q.get("scope", "openid") != "openid" or "client_secret" in q):
                return 400, {"error": "invalid_grant"}
            if q.get("grant_type") == "authorization_code":
                with self.lock:
                    exp, stage, _, login = self.pending[q["code"]]
                    if (stage != "code" or client != login.request.client
                            or q.get("redirect_uri") != login.request.redirect):
                        return 400, {"error": "invalid_grant"}
                    del self.pending[q["code"]]
                verifier = q.get("code_verifier", "")
                if (time.monotonic() >= min(exp, login.deadline)
                        or not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier)
                        or not AuthorizationCodeGrant(None).validate_code_challenge(
                            login.request.challenge, "S256", verifier)):
                    return 400, {"error": "invalid_grant"}
                tokens = login.tokens
                if self.accounts and not dynamic:
                    current = self.accounts.authorization_stamp(login)
                    if not current or login.approved != current:
                        return 400, {"error": "invalid_grant"}
                    family = secrets.token_urlsafe(24)
                    elapsed = int(time.monotonic() - login.deadline + 300)
                    result = self.fixed.issue(self.fixed.fixed_client, login.subject, tokens,
                                              elapsed=elapsed, family=family, approved=login.approved)
                    audit.flow_id = login.flow_id
                    audit.link(self.fixed.fixed_client, family, "issued")
                    return 200, result
                if dynamic:
                    audit.flow_id = login.flow_id
                    audit.link(client, login.family, "exchange_failed")
                    elapsed = int(time.monotonic() - login.deadline + 300)
                    result = self.clients.issue(client, login.subject, tokens, elapsed=elapsed,
                                                family=login.family, approved=login.approved)
                    audit.link(client, login.family, "issued")
                    return 200, result
            elif q.get("grant_type") == "refresh_token":
                self.limit("refresh:" + client, 90)
                if dynamic:
                    return 200, self.clients.refresh(client, q["refresh_token"], self.upstream, audit)
                if self.fixed:
                    return 200, self.fixed.refresh(self.fixed.fixed_client, q["refresh_token"], self.upstream, audit)
                if q["refresh_token"].startswith("kdr_"):
                    return 400, {"error": "invalid_grant"}
                tokens = self.upstream(grant_type="refresh_token", refresh_token=q["refresh_token"])
            else:
                return 400, {"error": "unsupported_grant_type"}
            ctx = self.auth.authenticate("Bearer " + tokens["access_token"])
            if not ctx.kingdee_username and not (self.centers and self.store.contexts(ctx.operator)):
                return 400, {"error": "invalid_grant"}
            result = {k: tokens[k] for k in ("access_token", "refresh_token", "scope", "expires_in") if k in tokens}
            result["token_type"] = "Bearer"
            if q["grant_type"] == "authorization_code" and "expires_in" in result:
                result["expires_in"] = max(1, int(result["expires_in"]) - int(time.monotonic() - login.deadline + 300))
            return 200, result
        except (KeyError, TypeError, ValueError, AuthError, Rejected, httpx.HTTPError):
            return 400, {"error": "invalid_grant"}

    def upstream(self, **params):
        resp = httpx.post(self.auth.issuer + "/api/login/oauth/access_token",
                          data=dict(client_id=self.auth.client_id, resource=self.auth.resource, **params),
                          follow_redirects=False, trust_env=False, timeout=10)
        resp.raise_for_status()
        return resp.json()

    def handle(self, method, target, headers, body, audit=None):
        audit = audit or BindingAudit()
        try:
            return self.process(method, target, headers, body, audit)
        except Rejected as exc:
            audit.outcome = exc.outcome
            if audit.oauth_errors:
                return 400, "", page(str(exc), error=True, title="MCP 登录未开始")
            return 400, "", page(str(exc))
        except (AuthError, KeyError, TypeError, ValueError) as exc:
            audit.outcome = Outcome.AUTH_FAILED if isinstance(exc, AuthError) else Outcome.INVALID
            return 400, "", page("绑定请求无效或已过期，请重新开始。")
        except Exception as exc:
            if isinstance(exc, sqlite3.Error):
                audit.outcome = Outcome.STORAGE
            elif isinstance(exc, httpx.HTTPError):
                audit.outcome = Outcome.TIMEOUT if isinstance(exc, httpx.TimeoutException) else Outcome.UNAVAILABLE
            else:
                audit.outcome = Outcome.INTERNAL
            return 503, "", page("暂时无法验证或保存，请先检查绑定状态。")

    def start_oauth(self, request, audit, account=None):
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        params = dict(response_type="code", redirect_uri=ORIGIN + CALLBACK,
                      client_id=self.auth.client_id, state=state, scope="openid",
                      resource=self.auth.resource, code_challenge=challenge, code_challenge_method="S256")
        if account and account.action in {"rebind", "remove"}:
            params["prompt"] = "login"
        audit.outcome = Outcome.STARTED
        sid = self.save("oauth", state, (verifier, request, audit.flow_id, account))
        return 303, sid, self.auth.issuer + "/login/oauth/authorize?" + urlencode(params)

    def process(self, method, target, headers, body, audit):
        path = urlsplit(target)
        if path.path == ACCOUNT and self.accounts:
            return self.accounts.handle(method, path, headers, body, audit)
        if method == "GET" and path.path in {BASE, AUTHORIZE}:
            request = self.authorize(path.query, audit) if path.path == AUTHORIZE else None
            return self.start_oauth(request, audit)
        if method == "GET" and path.path == CALLBACK:
            query = fields(path.query)
            if query.get("iss", self.auth.issuer) != self.auth.issuer:
                raise Rejected("身份提供商不匹配。")
            verifier, request, audit.flow_id, account = self.take(headers, "oauth", query["state"])
            if "error" in query:
                raise Rejected("钉钉授权未完成，请重新登录。", Outcome.AUTH_FAILED)
            tokens = self.upstream(code=query["code"], redirect_uri=ORIGIN + CALLBACK,
                                   grant_type="authorization_code", code_verifier=verifier)
            ctx = self.auth.authenticate("Bearer " + tokens["access_token"])
            audit.identify(ctx.operator, ctx.kingdee_username)
            if account is not None:
                return self.accounts.authenticated(ctx.operator, account, audit)
            audit.center_id = getattr(ctx, "center_id", "") or "production"
            login = Login(ctx.operator, request, tokens if request else {}, time.monotonic() + 300, audit.flow_id)
            if self.accounts:
                return self.accounts.start(login, audit)
            if ctx.kingdee_username or (self.centers and self.store.contexts(ctx.operator)):
                audit.outcome = Outcome.EXISTING
                return self.finish(login, audit)
            if self.centers and not self.centers.centers["production"].self_binding:
                raise Rejected("当前数据中心未开放自助绑定。")
            audit.outcome = Outcome.REQUIRED
            return self.form(login, "钉钉身份已确认。请输入本人的金蝶账号，绑定后按金蝶和 MCP 权限访问。")
        if method == "POST" and path.path == BASE:
            if (headers.get("Origin") != ORIGIN or path.query or
                    headers.get("Content-Type", "").split(";")[0] != "application/x-www-form-urlencoded"):
                raise Rejected("来源无效。", Outcome.BAD_ORIGIN)
            data = fields(body.decode())
            if "consent" in data:
                login = self.take(headers, "consent", data["consent"])
                audit.flow_id = login.flow_id
                audit.link(login.request.client, login.family, "consent_denied")
                audit.identify(login.subject)
                check_staff_access(login.subject)
                if (time.monotonic() >= login.deadline
                        or not self.clients.allowed(login.request.client, login.request.redirect)):
                    raise Rejected("未授权客户端，请重新登录。", Outcome.DENIED)
                audit.redirect = login.request.redirect
                if data.get("decision") == "deny":
                    audit.outcome = Outcome.DENIED
                    return 303, "", login.request.redirect + "?" + urlencode(dict(
                        error="access_denied", state=login.request.state, iss=self.auth.resource))
                if data.get("decision") != "allow":
                    raise Rejected("未授权客户端，请重新登录。", Outcome.DENIED)
                if self.clients.snapshot(login)[0] != login.approved:
                    raise Rejected("账号或权限已发生变化，请重新登录。", Outcome.DENIED)
                audit.link(login.request.client, login.family, "consent_accepted")
                audit.outcome = Outcome.CONSENT
                return self.complete(login)
            login = self.take(headers, "form", data["csrf"])
            check_staff_access(login.subject)
            audit.center_id = "production"
            audit.flow_id = login.flow_id
            audit.identify(login.subject, data.get("username", "").strip())
            if time.monotonic() >= login.deadline:
                raise Rejected("绑定已超时，请从 Codex 重新登录。", Outcome.EXPIRED)
            sub = login.subject
            username = data.get("username", "").strip()
            if not username or not data.get("password"):
                return self.form(login, "请填写金蝶账号和密码。", username, error=True)
            self.limit("sub:" + sub, 3)
            self.limit("account:" + username.casefold(), 3)
            self.limit("all", 30)
            if self.store.lookup(sub):
                audit.outcome = Outcome.CONFLICT
                return 409, "", page("已存在绑定，请勿重复操作。")
            try:
                with self.centers.budget.binding("production") if self.centers else nullcontext():
                    uid = verify_for(sub, verify_account, self.cfg, username, data["password"])
            except Rejected as exc:
                audit.outcome = exc.outcome
                return self.form(login, str(exc), username, error=True)
            except (httpx.HTTPError, TimeoutError, ValueError, TypeError) as exc:
                audit.outcome = Outcome.TIMEOUT if isinstance(exc, (httpx.TimeoutException, TimeoutError)) else Outcome.UNAVAILABLE
                return self.form(login, "金蝶服务暂时无法验证，未绑定。请稍后重试。", username, error=True)
            self.store.add(sub, username, uid)
            audit.created = True
            audit.outcome = Outcome.CREATED
            return self.finish(login, audit)
        return 405, "", page("请求方式不受支持。")
