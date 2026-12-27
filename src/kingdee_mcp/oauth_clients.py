"""Public MCP clients. Registrations do not grant access to an ERP account."""
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
from . import ha_store
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from .auth import AuthError
from .centers import check_staff_access

REGISTER = "/mcp/oauth/register"
REVOKE = "/mcp/oauth/revoke"
LOOPBACK = re.compile(r"http://(127\.0\.0\.1|localhost|\[::1\]):([1-9][0-9]{0,4})"
                      r"(/callback|/mcp/oauth/callback)")
# Provider callbacks are exact, administrator opt-in entries, never arbitrary HTTPS.
PROVIDERS = {
    "antigravity": {"https://antigravity.google/oauth-callback"},
    "antigravity-remote": {"https://antigravity.google.com/oauth/callback"},
    "cursor": {"cursor://anysphere.cursor-mcp/oauth/callback",
               "https://www.cursor.com/agents/mcp/oauth/callback"},
}
GRANTS = ["authorization_code", "refresh_token"]
CURSOR_DESKTOP = {"https://www.cursor.com/agents/mcp/oauth/callback", "http://localhost:8787/callback"}
DAY = 86400
PENDING_LIMIT = 512
ACTIVE_LIMIT = 4096
PENDING_TTL = 15 * 60


def references(key, client, family=None):
    if not key:
        return {}
    return {name: hmac.digest(key, (name + ":" + value).encode(), "sha256").hex()
            for name, value in (("client_ref", client), ("grant_ref", family)) if value}


@dataclass(frozen=True, repr=False)
class GrantGuard:
    store: "ClientStore"
    family: str
    client: str
    access_hash: str
    binding: str

    def check(self, context):
        try:
            with self.store.db() as db:
                row = db.execute("""SELECT * FROM grants WHERE id=? AND client=? AND subject=?
                    AND access=? AND binding=? AND deadline>?""", (self.family, self.client,
                    context.operator, self.access_hash, self.binding, time.time())).fetchone()
            if not row or not self.store.client_enabled(self.client):
                raise AuthError("Grant revoked")
            ctx, stamp, choices = self.store.identity(self.store.credentials(row)["access"], context.operator)
            actual = choices.get(context.center_id) if context.center_id else ctx
            if stamp != self.binding or context != actual:
                raise AuthError("Authorization changed")
            # JWKS and binding checks above can block. Re-read both records in
            # one fresh snapshot after the wait, immediately before dispatch.
            check_staff_access(context.operator)
            with self.store.db() as db:
                now = time.time()
                valid = db.execute("""SELECT 1 FROM grants g JOIN clients c ON g.client=c.id
                    WHERE g.id=? AND g.client=? AND g.subject=? AND g.access=? AND g.binding=?
                    AND g.deadline>? AND g.expires>? AND c.expires>? AND c.active=1 AND c.audience=?""",
                    (self.family,self.client,context.operator,self.access_hash,self.binding,
                     now,now,now,self.store.audience)).fetchone()
            if not valid:
                raise AuthError("Grant changed before dispatch")
        except (InvalidToken, sqlite3.Error, ValueError, KeyError, TypeError, OSError):
            raise AuthError("Grant unavailable") from None


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def binding_stamp(context, choices, centers):
    # Preserve the existing DCR grant format; unbound centers are not permissions.
    stamp = sorted((key, ctx.binding_version, ctx.expected_user_id, ctx.kingdee_username,
                    sorted(ctx.allowed_tools), centers[key].config.acct_id if centers else "")
                   for key, ctx in choices.items())
    return digest(json.dumps([context.center_id, stamp]))


def strict_object(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError
    return result


def local(uri):
    match = LOOPBACK.fullmatch(uri)
    if match and 1 <= int(match[2]) <= 65535:
        return match[1], match[3]
    return None


def registration(body, providers):
    doc = json.loads(body.decode(), object_pairs_hook=strict_object)
    if not isinstance(doc, dict):
        raise ValueError
    uris = doc.get("redirect_uris")
    if (not isinstance(uris, list) or not 1 <= len(uris) <= 4
            or not all(isinstance(uri, str) and len(uri) <= 256 for uri in uris)
            or len(set(uris)) != len(uris)):
        raise ValueError
    if not (all(local(uri) for uri in uris) or any(set(uris) <= PROVIDERS[k] for k in providers)
            or ("cursor" in providers and set(uris) == CURSOR_DESKTOP)):
        raise ValueError
    grants = doc.get("grant_types", GRANTS)
    if (any(k in doc for k in ("client_secret", "client_id", "software_statement", "jwks", "jwks_uri"))
            or doc.get("token_endpoint_auth_method", "none") != "none"
            or doc.get("response_types", ["code"]) != ["code"]
            or not isinstance(grants, list) or sorted(grants) != GRANTS
            or doc.get("scope", "openid") != "openid"):
        raise ValueError
    return uris


class ClientStore:
    @classmethod
    def configured(cls, auth):
        directory = os.getenv("MCP_DCR_DIRECTORY")
        if not directory:
            return None
        root = Path(directory)
        if not root.is_absolute() or not root.is_dir() or root.is_symlink():
            raise ValueError("DCR requires a private absolute directory")
        if os.name == "posix" and (root.stat().st_mode & 0o077 or root.stat().st_uid != os.geteuid()):
            raise ValueError("DCR requires a private service-owned directory")
        key = Path(os.environ["CREDENTIALS_DIRECTORY"]) / "oauth-fernet.key"
        providers = set(os.getenv("MCP_DCR_PROVIDERS", "").split())
        return cls(auth, root / "clients.sqlite3", key.read_bytes().strip(), providers)

    @classmethod
    def fixed_only(cls, auth, binding_path):
        key = Path(os.environ["CREDENTIALS_DIRECTORY"]) / "oauth-fernet.key"
        return cls(auth, Path(binding_path).with_name("fixed-oauth.sqlite3"), key.read_bytes().strip())

    def __init__(self, auth, path, key, providers=frozenset()):
        if not providers <= PROVIDERS.keys():
            raise ValueError("Unknown callback provider")
        self.auth, self.path, self.providers = auth, path, providers
        self.cipher = Fernet(key)
        self.audience = digest(json.dumps([auth.issuer, auth.resource, auth.client_id]))
        self.fixed_client = "fixed:" + self.audience
        if ha_store.enabled():
            ha_store.validate("oauth")
            return
        with self.db() as db:
            db.executescript("""
              CREATE TABLE IF NOT EXISTS clients (
                id TEXT PRIMARY KEY, audience TEXT, redirects TEXT, expires INTEGER, active INTEGER DEFAULT 0);
              CREATE TABLE IF NOT EXISTS grants (
                id TEXT PRIMARY KEY, client TEXT REFERENCES clients(id) ON DELETE CASCADE,
                subject TEXT, binding TEXT, access TEXT UNIQUE, refresh TEXT UNIQUE,
                credentials BLOB, deadline INTEGER, expires INTEGER, busy INTEGER DEFAULT 0);
              CREATE TABLE IF NOT EXISTS spent (
                token TEXT PRIMARY KEY, family TEXT REFERENCES grants(id) ON DELETE CASCADE);
            """)
            if "active" not in {r["name"] for r in db.execute("PRAGMA table_info(clients)")}:
                raise ValueError("Incompatible DCR store; use a new private directory")

    @contextmanager
    def db(self, write=False):
        if ha_store.enabled():
            with ha_store.connect(write) as con:
                yield con
            return
        db = sqlite3.connect(self.path, timeout=2)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    def register(self, body, audit=None):
        try:
            uris = registration(body, self.providers)
        except (ValueError, TypeError, RecursionError):
            return 400, {"error": "invalid_client_metadata"}
        now = int(time.time())
        client = "kd_" + secrets.token_urlsafe(24)
        with self.db(True) as db:
            db.execute("DELETE FROM clients WHERE expires<=?", (now,))
            db.execute("DELETE FROM grants WHERE expires<=?", (now,))
            if db.execute("SELECT count(*) FROM clients WHERE active=0").fetchone()[0] >= PENDING_LIMIT:
                return 429, {"error": "temporarily_unavailable"}
            db.execute("INSERT INTO clients(id,audience,redirects,expires) VALUES(?,?,?,?)",
                       (client, self.audience, json.dumps(uris), now + PENDING_TTL))
        if audit:
            audit.link(client, reason="registered")
        return 201, dict(client_id=client, client_id_issued_at=now, redirect_uris=uris,
                         grant_types=GRANTS, response_types=["code"], scope="openid",
                         token_endpoint_auth_method="none")

    def redirects(self, client):
        if not client.startswith("kd_"):
            return []
        with self.db() as db:
            row = db.execute("SELECT redirects FROM clients WHERE id=? AND audience=? AND expires>?",
                             (client, self.audience, time.time())).fetchone()
        if not row:
            return []
        uris = json.loads(row[0])
        if set(uris) == CURSOR_DESKTOP and "cursor" not in self.providers:
            return []
        return [uri for uri in uris if local(uri) or any(uri in PROVIDERS[k] for k in self.providers)]

    def client_enabled(self, client):
        if client != self.fixed_client:
            return bool(self.redirects(client))
        with self.db() as db:
            return bool(db.execute("""SELECT 1 FROM clients WHERE id=? AND audience=?
                AND active=1 AND expires>?""", (client, self.audience, time.time())).fetchone())

    def allowed(self, client, uri):
        target = local(uri)
        return any(uri == registered or (target and target == local(registered))
                   for registered in self.redirects(client))

    def identity(self, upstream, subject):
        check_staff_access(subject)
        ctx = self.auth.authenticate("Bearer " + upstream)
        if ctx.operator != subject:
            raise AuthError("Subject changed")
        if getattr(self.auth, "centers", None):
            choices = self.auth.store.contexts(subject)
        else:
            choices = {"production": ctx} if ctx.kingdee_username else {}
        if not choices:
            raise AuthError("Binding required")
        centers = self.auth.store.centers if getattr(self.auth, "centers", None) else None
        return ctx, binding_stamp(ctx, choices, centers), choices

    def snapshot(self, login):
        _, stamp, choices = self.identity(login.tokens["access_token"], login.subject)
        lines = []
        for key, ctx in sorted(choices.items()):
            name = self.auth.store.centers[key].name if getattr(self.auth,"centers",None) else key
            role = "可读写" if "write" in ctx.allowed_tools else "只读"
            lines.append(f"{name} ({key}) · {ctx.kingdee_username} · {role}")
        return stamp, lines

    def credentials(self, row):
        data = json.loads(self.cipher.decrypt(row["credentials"]))
        if data["family"] != row["id"] or data["client"] != row["client"]:
            raise AuthError("Grant mismatch")
        return data

    def issue(self, client, subject, tokens, *, family, approved, elapsed=0, prior=None):
        fixed = client == self.fixed_client
        if (not fixed or prior) and not self.client_enabled(client):
            raise AuthError("Registration expired")
        _, stamp, _ = self.identity(tokens["access_token"], subject)
        ttl = min(int(tokens["expires_in"]) - elapsed, 1800)
        if ttl <= 0 or not tokens.get("refresh_token") or stamp != approved:
            raise AuthError("Grant unavailable")
        access, refresh = "kda_" + secrets.token_urlsafe(32), "kdr_" + secrets.token_urlsafe(32)
        encrypted = self.cipher.encrypt(json.dumps(dict(family=family, client=client,
            access=tokens["access_token"], refresh=tokens["refresh_token"])).encode())
        now = int(time.time())
        expires = prior["expires"] if prior else now + 30 * DAY
        ttl = min(ttl, expires - now)
        if ttl <= 0:
            raise AuthError("Grant expired")
        values = (digest(access), digest(refresh), encrypted, now + ttl)
        with self.db(True) as db:
            if prior:
                updated = db.execute("""UPDATE grants SET access=?, refresh=?, credentials=?,
                    deadline=?, busy=0 WHERE id=? AND refresh=? AND busy>0""",
                    (*values, family, prior["refresh"]))
                if not updated.rowcount:
                    raise AuthError("Grant no longer active")
                db.execute("INSERT INTO spent VALUES(?,?)", (prior["refresh"], family))
            else:
                if fixed:
                    # The reserved ID is not a DCR registration and is never advertised.
                    db.execute("""INSERT INTO clients(id,audience,redirects,expires,active)
                        VALUES(?,?,?,?,1) ON CONFLICT (id) DO UPDATE SET expires=excluded.expires""",
                               (client, self.audience, "[]", now + 90 * DAY))
                registration = db.execute("SELECT active FROM clients WHERE id=? AND audience=? AND expires>?",
                                          (client, self.audience, now)).fetchone()
                if not registration:
                    raise AuthError("Registration expired")
                if not registration[0]:
                    if db.execute("SELECT count(*) FROM clients WHERE active=1 AND expires>?", (now,)).fetchone()[0] >= ACTIVE_LIMIT:
                        raise AuthError("Client capacity reached")
                    db.execute("UPDATE clients SET active=1,expires=? WHERE id=?", (now + 90 * DAY,client))
                db.execute("""INSERT INTO grants
                    (id,client,subject,binding,access,refresh,credentials,deadline,expires)
                    VALUES(?,?,?,?,?,?,?,?,?)""", (family, client, subject, stamp, *values, expires))
        return dict(access_token=access, refresh_token=refresh, token_type="Bearer",
                    scope="openid", expires_in=ttl)

    def authenticate(self, token, *, allow_dynamic=True):
        try:
            with self.db() as db:
                row = db.execute("SELECT * FROM grants WHERE access=? AND deadline>?",
                                 (digest(token), time.time())).fetchone()
            if (not row or (not allow_dynamic and row["client"] != self.fixed_client)
                    or not self.client_enabled(row["client"])):
                raise AuthError("No active grant")
            ctx, stamp, _ = self.identity(self.credentials(row)["access"], row["subject"])
            if stamp != row["binding"]:
                raise AuthError("Binding changed")
            return replace(ctx, grant=GrantGuard(self,row["id"],row["client"],row["access"],stamp))
        except (AuthError, InvalidToken, sqlite3.Error, ValueError, KeyError, TypeError):
            raise AuthError("Invalid MCP grant") from None

    def refresh(self, client, token, upstream, audit=None):
        key = digest(token)
        with self.db(True) as db:
            # A crashed worker might already have consumed the upstream token.
            # Retire its grant instead of resending the same refresh.
            db.execute("DELETE FROM grants WHERE busy>0 AND busy<?", (time.time()-60,))
            row = db.execute("SELECT * FROM grants WHERE refresh=? AND client=? AND expires>?",
                             (key, client, time.time())).fetchone()
            if not row:
                # A spent credential presented by its client invalidates only that family.
                replay = db.execute("SELECT g.id FROM grants g JOIN spent s ON s.family=g.id WHERE g.client=? AND s.token=?",
                                    (client,key)).fetchone()
                if replay:
                    db.execute("DELETE FROM grants WHERE id=?", (replay[0],))
                    if audit:
                        audit.link(client,replay[0],"refresh_replay_revoked")
            elif not row["busy"]:
                db.execute("UPDATE grants SET busy=? WHERE id=?", (int(time.time()),row["id"]))
        if row and audit:
            audit.link(client,row["id"],"refresh_busy" if row["busy"] else "refresh_failed")
        if not row or row["busy"]:
            raise AuthError("Invalid refresh grant")
        try:
            check_staff_access(row["subject"])
            if client == self.fixed_client:
                store = self.auth.store
                choices = store.contexts(row["subject"])
                current = store.select(row["subject"], choices=choices)
                if binding_stamp(current, choices, store.centers) != row["binding"]:
                    raise AuthError("Fixed grant permissions changed")
            previous = self.credentials(row)["refresh"]
            fresh = upstream(grant_type="refresh_token", refresh_token=previous)
            fresh.setdefault("refresh_token", previous)
            result = self.issue(client, row["subject"], fresh, prior=row,
                                family=row["id"], approved=row["binding"])
            if audit:
                audit.link(client,row["id"],"refreshed")
            return result
        except Exception:
            # Never repeat a possibly consumed upstream refresh.
            with self.db(True) as db:
                db.execute("DELETE FROM grants WHERE id=?", (row["id"],))
            raise

    def revoke(self, client, token, audit=None):
        key = digest(token)
        with self.db(True) as db:
            row = db.execute("SELECT id FROM grants WHERE client=? AND (access=? OR refresh=?)",
                             (client, key, key)).fetchone()
            if row:
                db.execute("DELETE FROM grants WHERE id=?", (row[0],))
                if audit:
                    audit.link(client,row[0],"revoked")
