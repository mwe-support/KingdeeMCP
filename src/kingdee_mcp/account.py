"""Browser-only, short-lived self-service. No credentials in URLs or hidden fields."""
from dataclasses import dataclass, replace
from html import escape
from http.cookies import SimpleCookie
import secrets
import time

import httpx

from .auth import AuthError
from .binding import ACCOUNT, COOKIE, ORIGIN, Outcome, Rejected, fields, verify_account, verify_for


@dataclass(frozen=True)
class Screen:
    subject: str = ""
    action: str = "list"
    center: str = ""
    version: int = 0
    deadline: float = 0
    flow_id: str = ""
    message: str = ""
    error: bool = False
    username: str = ""


CSS = """
*{box-sizing:border-box}body{margin:0;background:#f5f7fa;color:#162e37;font:15px/1.55 system-ui,"Microsoft YaHei",sans-serif}
header{background:white;border-bottom:1px solid #dce4e9}nav,main{max-width:860px;padding:0 24px;margin:auto}
nav,.pair,.actions,.title{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
nav{height:64px}nav strong{font-size:18px}nav span{margin-left:auto;color:#46616d;font-size:14px}
.logo{width:28px;height:28px;background:#006d69;color:white;display:grid;place-items:center;border-radius:6px}
main{padding-top:40px;padding-bottom:40px}h1{font-size:26px;margin:0 0 22px}h2{font-size:18px;margin:0}
article{background:white;border:1px solid #d7e0e6;border-radius:8px;padding:22px;margin:14px 0}
.pair{justify-content:space-between}small,.muted{color:#526673}p{margin:8px 0 0}
.tag{font-size:13px;color:#00645c;background:#e1f4ef;padding:2px 8px;border-radius:4px}
.test{background:#fff0cd;color:#855000}.actions{gap:10px;margin-top:22px}form{margin:0}
button,a,input{font:inherit}button,a{cursor:pointer;text-decoration:none;color:#006b65;background:white;
padding:8px 14px;border:1px solid #a5c5c1;border-radius:6px}button:hover,a:hover{background:#eef9f7}
.primary{background:#006b65;color:white;border-color:#006b65}.primary:hover{background:#005750}
.danger{border-color:#efc5c5;color:#ac2831}.danger:hover{background:#fff0f0}
input{display:block;width:100%;padding:10px 12px;border:1px solid #93aab5;border-radius:6px;margin:6px 0}
label{display:block;margin:16px 0}input:read-only{background:#f5f7fa}bdi{overflow-wrap:anywhere}
[role=status],[role=alert]{padding:12px 16px;border-left:3px solid #008279;background:#e2f5f0;margin-bottom:18px}
[role=alert]{color:#96232b;background:#ffebeb;border-color:#b23338}
.detail{max-width:510px;margin:0 auto}.end{font-size:14px;margin:0 0 0 auto}
@media(max-width:540px){nav,main{padding-left:16px;padding-right:16px}main{padding-top:26px}
article{padding:16px}.actions{gap:8px}button{font-size:14px;padding:8px 11px}.end{margin-left:0}}
"""


def layout(title, content, message="", error=False):
    notice = f'<div role="{"alert" if error else "status"}">{escape(message)}</div>' if message else ""
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{title} · Kingdee MCP</title><style>{CSS}</style></head>
    <body><header><nav><strong class="logo">K</strong><strong>Kingdee MCP</strong>
    <span>钉钉身份已验证</span></nav></header><main><h1>{title}</h1>{notice}{content}</main></body></html>"""


def render(screen, centers, preferred, csrf):
    hidden = f'<input type="hidden" name="csrf" value="{csrf}">'
    def button(action, title, style=""):
        return f'<button class="{style}" name="action" value="{action}">{title}</button>'

    if screen.action == "list":
        blocks = []
        for key, item in centers.items():
            bound = bool(item["version"])
            test = item["environment"] == "test"
            tag = '<span class="tag test">测试环境</span>' if test else ""
            if key == preferred and bound and item["editable"]:
                tag += '<span class="tag">默认查询</span>'
            name = escape(item["name"])
            user = escape(item["username"])
            role = "读写" if item["role"] == "write" else "只读"
            actions = ""
            if not item["editable"]:
                info = "暂不可用，请联系管理员"
            elif bound:
                info = f'金蝶账号：<bdi>{user}</bdi>　·　{role}'
                if not test and key != preferred:
                    actions += button("default", "设为默认")
                actions += button("rebind", "重新绑定") + button("remove", "解除绑定", "danger")
            else:
                info = f"未绑定　·　{role}"
                actions = button("add", "绑定账号", "primary")
            if actions:
                actions = f"""<form class="actions" method="post" action="{ACCOUNT}">{hidden}
                <input type="hidden" name="center" value="{escape(key)}">
                <input type="hidden" name="version" value="{item['version']}">{actions}</form>"""
            blocks.append(f"""<article><div class="title"><h2>{name}</h2>{tag}</div>
                <p class="muted">{info}</p>{actions}</article>""")
        content = "".join(blocks) or "<p>暂无可绑定的数据中心。</p>"
        content += f'<form class="actions" method="post" action="{ACCOUNT}">{hidden}{button("end", "结束管理", "end")}</form>'
        return layout("数据中心账号", content, screen.message, screen.error)

    item = centers[screen.center]
    title = {"add":"绑定账号", "rebind":"重新绑定", "remove":"解除绑定"}[screen.action]
    user = escape(item["username"])
    if screen.action == "remove":
        body = f'<p>确认解除 <bdi>{user}</bdi> 的绑定？该中心将无法通过 MCP 访问，金蝶账号本身不受影响。</p>'
        submit = button("confirm", "确认解除", "danger")
    else:
        value = escape(item["grant_name"] or screen.username)
        locked = "readonly" if item["grant_name"] else ""
        old = f"<p>当前账号：<bdi>{user}</bdi>，验证成功后才会替换。</p>" if user else ""
        body = f"""{old}<label>金蝶账号<input name="username" value="{value}" {locked}
             required maxlength="100" autocomplete="off"></label>
             <label>金蝶密码<input name="password" type="password" required maxlength="256" autocomplete="off"></label>
             <small>密码仅用于所选数据中心的身份验证，不会保存。</small>"""
        submit = button("confirm", "验证并绑定", "primary")
    content = f"""<article class="detail"><h2>{escape(item['name'])}</h2>
        <form method="post" action="{ACCOUNT}" autocomplete="off">{hidden}{body}
        <div class="actions">{submit}<button name="action" value="cancel" formnovalidate>取消</button></div>
        </form></article>"""
    return layout(title, content, screen.message, screen.error)


class AccountFlow:
    def __init__(self, flow):
        self.flow, self.store = flow, flow.store

    def redirect(self, screen):
        remaining = screen.deadline - time.monotonic()
        if remaining <= 0:
            raise Rejected("本次账号管理已过期，请重新进入。", Outcome.EXPIRED)
        sid = self.flow.save("account", secrets.token_urlsafe(32), screen, ttl=remaining)
        return 303, sid, ACCOUNT

    def authenticated(self, subject, screen, audit):
        if screen.subject and screen.subject != subject:
            raise Rejected("钉钉身份不一致，未修改绑定。", Outcome.DENIED)
        audit.outcome = Outcome.MANAGE
        return self.redirect(replace(screen, subject=subject, flow_id=audit.flow_id,
                                     deadline=time.monotonic()+300))

    def handle(self, method, path, headers, body, audit):
        try:
            if path.query:
                raise AuthError()
            if method == "GET":
                cookie = SimpleCookie(headers.get("Cookie", "")).get(COOKIE)
                with self.flow.lock:
                    item = self.flow.pending.get(cookie.value) if cookie else None
                if item and item[1] == "recheck" and item[0] > time.monotonic():
                    next_screen = self.flow.take(headers, "recheck", item[2])
                    audit.flow_id = next_screen.flow_id
                    audit.center_id = next_screen.center
                    return self.flow.start_oauth(None, audit, next_screen)
                if not item or item[0] <= time.monotonic() or item[1] != "account":
                    return self.flow.start_oauth(None, audit, Screen())
                _, _, csrf, screen = item
                visible = self.store.visible(screen.subject)
                audit.flow_id = screen.flow_id
                audit.identify(screen.subject)
                audit.outcome = Outcome.MANAGE
                if screen.center:
                    self.check(visible, screen.center, screen.version)
                    audit.center_id = screen.center
                return 200, cookie.value, render(screen, visible, self.store.preferred(screen.subject), csrf)
            if (method != "POST" or headers.get("Origin") != ORIGIN or
                    headers.get("Content-Type","").split(";")[0] != "application/x-www-form-urlencoded"):
                raise Rejected("来源无效。", Outcome.BAD_ORIGIN)
            data = fields(body.decode())
            screen = self.flow.take(headers, "account", data["csrf"])
            audit.flow_id = screen.flow_id
            audit.identify(screen.subject)
            return self.submit(screen, data, audit)
        except (AuthError, ValueError, KeyError):
            audit.outcome = Outcome.DENIED
            return 400, "", layout("无法继续操作", f'<a href="{ACCOUNT}">重新进入账号管理</a>',
                                   "账号状态已更新或无权访问，本次未修改绑定。", True)

    @staticmethod
    def check(visible, key, version):
        item = visible.get(key)
        if not item or not item["editable"] or item["version"] != version:
            raise AuthError()
        return item

    def submit(self, screen, data, audit):
        subject = screen.subject
        action = data["action"]
        home = Screen(subject=subject, deadline=screen.deadline, flow_id=screen.flow_id)
        audit.outcome = Outcome.MANAGE
        if action == "end":
            return 200, "", layout("已结束账号管理", f'<a href="{ACCOUNT}">重新进入</a>')
        if action == "cancel":
            return self.redirect(home)
        visible = self.store.visible(subject)
        if screen.action == "list":
            key, version = data["center"], int(data["version"])
            item = self.check(visible, key, version)
            audit.center_id = key
            if action == "default" and version:
                self.store.update_account(subject, key, action, version)
                audit.outcome = Outcome.DEFAULT
                return self.redirect(replace(home, message="已更新默认查询中心。"))
            if action == "add" and not version:
                return self.redirect(replace(home, action=action, center=key))
            if action in {"rebind", "remove"} and version:
                next_screen = replace(home, action=action, center=key, version=version)
                sid = self.flow.save("recheck", secrets.token_urlsafe(32), next_screen, ttl=120)
                label = "重新绑定" if action == "rebind" else "解除绑定"
                return 200, sid, layout("确认钉钉身份", f"""<article>
                    <h2>{escape(item['name'])} · {label}</h2>
                    <p>请使用同一钉钉身份验证。验证完成后仍需确认操作。</p>
                    <div class="actions"><a class="primary" href="{ACCOUNT}">前往钉钉验证</a></div></article>""")
            raise AuthError()
        if action != "confirm":
            raise AuthError()
        key, version = screen.center, screen.version
        item = self.check(visible, key, version)
        audit.center_id = key
        if screen.action == "remove":
            audit.identify(subject, item["username"])
            self.store.update_account(subject, key, "remove", version)
            audit.outcome = Outcome.REMOVED
            return self.redirect(replace(home, message="已解除绑定。"))
        username = data.get("username","").strip()
        audit.identify(subject, username)
        try:
            if item["grant_name"] and item["grant_name"] != username:
                raise AuthError()
            if not username or not data.get("password"):
                raise Rejected("请填写账号和密码。")
            self.flow.limit("sub:"+subject, 3)
            self.flow.limit("account:"+username.casefold(), 3)
            self.flow.limit("all", 30)
            with self.flow.centers.budget.binding(key):
                uid = verify_for(subject, verify_account, self.store.centers[key].config, username, data["password"])
        except Rejected as exc:
            audit.outcome = exc.outcome
            return self.redirect(replace(screen, message=str(exc), username=username, error=True))
        except (httpx.HTTPError, TimeoutError, TypeError, ValueError) as exc:
            audit.outcome = Outcome.TIMEOUT if isinstance(exc, (TimeoutError,httpx.TimeoutException)) else Outcome.UNAVAILABLE
            return self.redirect(replace(screen, message="金蝶服务暂时不可用，请稍后重试。", error=True))
        self.store.update_account(subject, key, screen.action, version, username, uid)
        audit.created = screen.action == "add"
        audit.outcome = Outcome.CREATED if audit.created else Outcome.REBOUND
        return self.redirect(replace(home, message="绑定已更新，请在 MCP 客户端刷新工具列表。"))
