"""Fail-closed data center configuration and account-scoped authorization."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sqlite3
from . import ha_store, metrics
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .auth import AuthError, OperatorContext
from .config import ServiceConfig
from .kingdee_client import KingdeeWebAPIClient
from .light_tools import build_core_read_tools
from .permissions import effective_profile
from .site_config import SITE


def check_staff_access(subject):
    """Use the local, atomic deny list even for JWTs issued before offboarding."""
    if ha_store.enabled():
        try:
            ha_store.check_denied(hashlib.sha256(subject.encode()).hexdigest())
        except (sqlite3.Error, ValueError, OSError) as exc:
            raise AuthError("Directory state unavailable or access revoked") from exc
    path = os.environ.get("MCP_DIRECTORY_REVOCATIONS")
    ledger = os.getenv("MCP_REVOCATION_LEDGER")
    if not path:
        if ledger:
            raise AuthError("Revocation list not configured")
        return
    try:
        entries = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(entries, dict):
            raise ValueError()
        key = hashlib.sha256(subject.encode()).hexdigest()
        if ledger:
            root = Path(ledger)
            (root / "initialized").stat()
            try:
                (root / key).stat()
            except FileNotFoundError:
                (root / "initialized").stat()
            else:
                raise AuthError("Employee access revoked")
        if key in entries:
            raise AuthError("Employee access revoked")
    except (OSError, ValueError) as exc:
        raise AuthError("Revocation state unavailable") from exc


@dataclass(frozen=True)
class Center:
    config: ServiceConfig
    name: str
    environment: str
    ceiling: str
    self_binding: bool
    limit: int


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate configuration key")
        result[key] = value
    return result


def load_centers(path, credentials):
    data = json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=_unique)
    entries = data["centers"]
    if data["default_center"] != "production" or not isinstance(entries, dict):
        raise ValueError("production must be the system default")
    centers = {}
    accounts, apps = set(), set()
    for key, entry in entries.items():
        env = entry["environment"]
        if (not re.fullmatch("[a-z][a-z0-9_-]{0,39}", key)
                or type(entry["enabled"]) is not bool or type(entry["self_binding"]) is not bool
                or env not in {"production", "historical", "active_legacy", "test"}
                or (key == "history" and env not in {"active_legacy", "historical"})
                or (env == "active_legacy" and key != "history")
                or env != {"production": "production", "sandbox": "test"}.get(key, env)
                or entry["access_ceiling"] not in {"read", "write"}
                or (env == "historical" and entry["access_ceiling"] != "read")
                or (env == "test" and entry["self_binding"])):
            raise ValueError("invalid center policy")
        if not entry["enabled"]:
            continue
        try:
            lines = (Path(credentials) / (key + ".env")).read_text(encoding="utf-8").splitlines()
            values = _unique(line.split("=", 1) for line in lines if line.strip() and not line.lstrip().startswith("#"))
            url = values["KINGDEE_SERVER_URL"].rstrip("/") + "/"
            acct, app, secret = (values["KINGDEE_" + k] for k in ("ACCT_ID", "APP_ID", "APP_SEC"))
            if (url != SITE.origin + "/k3cloud/" or not all(s.strip() == s and s for s in (acct, app, secret))
                    or acct in accounts or app in apps):
                raise ValueError
            version, limit = entry["credential_version"], entry["max_concurrent"]
            ttl = float(values.get("KINGDEE_SESSION_TTL_SECONDS", 1200))
            if (type(version) is not int or version < 1 or type(limit) is not int
                    or not 1 <= limit <= 32 or not 0 < ttl <= 86400):
                raise ValueError
            config = ServiceConfig(url, acct, app, secret, int(values.get("KINGDEE_LCID", 2052)),
                                   session_ttl_seconds=ttl, center_id=key, credential_version=version,
                                   expected_center_name=entry["name"] if env in {"historical", "active_legacy"} else "")
            centers[key] = Center(config, entry["name"], env, entry["access_ceiling"], entry["self_binding"], limit)
            accounts.add(acct)
            apps.add(app)
        except (KeyError, TypeError, OSError, ValueError):
            raise ValueError(f"invalid or missing credentials for {key}") from None
    if "production" not in centers:
        raise ValueError("production must be enabled")
    return centers


class RequestBudget:
    """Share slots between threaded binding verification and asynchronous ERP operations."""
    def __init__(self, total, centers):
        self.waiters = []
        self.global_slots = threading.BoundedSemaphore(total)
        self.local = {k: threading.BoundedSemaphore(c.limit) for k, c in centers.items()}

    def acquire(self, key):
        if not self.local[key].acquire(False):
            return False
        if self.global_slots.acquire(False):
            return True
        self.local[key].release()
        return False

    def release(self, key):
        self.local[key].release()
        self.global_slots.release()

    @contextmanager
    def binding(self, key):
        if not self.acquire(key):
            raise TimeoutError("WebAPI busy")
        try:
            yield
        finally:
            self.release(key)

    @asynccontextmanager
    async def slot(self, key):
        started = time.monotonic()
        deadline = started + float(os.getenv("MCP_TOOL_QUEUE_TIMEOUT_SECONDS", "3"))
        # FIFO per ledger. Blocked ledgers must not starve other ledgers.
        ticket = (key, object())
        self.waiters.append(ticket)
        try:
            while True:
                first = next(t for t in self.waiters if t[0] == key)
                if first is ticket and self.acquire(key):
                    break
                if time.monotonic() >= deadline:
                    metrics.mark("rejected","api")
                    raise TimeoutError("WebAPI busy")
                await asyncio.sleep(0.01)
        finally:
            self.waiters.remove(ticket)
            metrics.elapsed("api_wait_ms", started)
        try:
            yield
        finally:
            self.release(key)


class CenterBindings:
    """One database, no global active account. Migrate only the verified production AcctID."""
    def __init__(self, filename, issuer, centers):
        self.filename, self.issuer, self.centers = filename, issuer, centers
        self.account = centers["production"].config.acct_id
        if ha_store.enabled():
            ha_store.validate("bindings")
            with self.connect() as conn:
                if self._active_history():
                    conn.execute("BEGIN IMMEDIATE")
                if conn.execute("SELECT 1 FROM bindings WHERE issuer<>? LIMIT 1",(issuer,)).fetchone():
                    raise RuntimeError("Mismatched issuer")
                self._normalize_legacy_roles(conn)
            return
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 2):
                raise RuntimeError("unsupported binding database version")
            db.execute("""CREATE TABLE IF NOT EXISTS test_grants(
                issuer TEXT NOT NULL, subject TEXT NOT NULL, center_id TEXT NOT NULL,
                account TEXT NOT NULL, username TEXT NOT NULL, uid INTEGER NOT NULL CHECK(uid>0),
                PRIMARY KEY(issuer,subject,center_id))""")
            db.execute("""CREATE TABLE IF NOT EXISTS released_bindings(
                issuer TEXT NOT NULL, subject TEXT NOT NULL, center_id TEXT NOT NULL,
                profile TEXT NOT NULL CHECK(profile IN ('read','write')), version INTEGER NOT NULL,
                PRIMARY KEY(issuer,subject,center_id))""")
            if version == 2:
                if db.execute("SELECT DISTINCT issuer FROM bindings WHERE issuer<>?", (issuer,)).fetchone():
                    raise RuntimeError("unexpected binding issuer")
                self._normalize_legacy_roles(db)
                return
            legacy = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bindings'").fetchone()
            if legacy:
                if db.execute("SELECT 1 FROM bindings WHERE account IS NULL OR account<>? LIMIT 1", (self.account,)).fetchone():
                    raise RuntimeError("legacy bindings do not match production")
                db.execute("ALTER TABLE bindings RENAME TO legacy_bindings")
            db.execute("""CREATE TABLE bindings (
                issuer TEXT NOT NULL, subject TEXT NOT NULL CHECK(length(trim(subject))>0),
                center_id TEXT NOT NULL, account TEXT NOT NULL,
                username TEXT NOT NULL CHECK(length(trim(username))>0), uid INTEGER NOT NULL CHECK(uid>0),
                created INTEGER NOT NULL, verified_at INTEGER NOT NULL,
                profile TEXT NOT NULL DEFAULT 'write' CHECK(profile IN ('read','write')),
                enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
                binding_version INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY(issuer,subject,center_id))""")
            db.execute("""CREATE TABLE preferences(issuer TEXT NOT NULL, subject TEXT NOT NULL,
                        center_id TEXT NOT NULL, PRIMARY KEY(issuer,subject))""")
            db.execute("""CREATE TABLE permission_changes(id INTEGER PRIMARY KEY, changed INTEGER NOT NULL,
                        issuer TEXT NOT NULL, subject TEXT NOT NULL, center_id TEXT NOT NULL,
                        old_role TEXT NOT NULL, new_role TEXT NOT NULL, version INTEGER NOT NULL)""")
            if legacy:
                db.execute("""INSERT INTO bindings(issuer,subject,center_id,account,username,uid,created,verified_at)
                            SELECT ?,subject,'production',account,username,uid,created,created FROM legacy_bindings""",
                           (issuer,))
                db.execute("DROP TABLE legacy_bindings")
            db.execute("PRAGMA user_version=2")

    def _active_history(self):
        center = self.centers.get("history")
        return center is not None and center.environment == "active_legacy"

    def _normalize_legacy_roles(self, db):
        if not self._active_history():
            return
        # Only a recorded administrator decision for the current generation is
        # evidence of a write grant. The old default was stored, not effective.
        db.execute("""UPDATE bindings SET profile='read',binding_version=binding_version+1
            WHERE issuer=? AND center_id='history' AND profile='write' AND NOT EXISTS(
                SELECT 1 FROM permission_changes p WHERE p.issuer=bindings.issuer
                  AND p.subject=bindings.subject AND p.center_id=bindings.center_id
                  AND p.version=bindings.binding_version AND p.new_role='write')""", (self.issuer,))
        db.execute("""UPDATE released_bindings SET profile='read',version=version+1
            WHERE issuer=? AND center_id='history' AND profile='write'""", (self.issuer,))

    def connect(self):
        return ha_store.connect() if ha_store.enabled() else sqlite3.connect(self.filename, timeout=2)

    def add(self, subject, username, uid, center_id="production"):
        self.update_account(subject, center_id, "add", 0, username, uid)

    def test_grant(self, db, subject, key):
        return db.execute("""SELECT username,uid FROM test_grants
            WHERE issuer=? AND subject=? AND center_id=? AND account=?""",
            (self.issuer, subject, key, self.centers[key].config.acct_id)).fetchone()

    def visible(self, subject, *, choices=None):
        check_staff_access(subject)
        if choices is None:
            choices = self.contexts(subject)
        with self.connect() as db:
            rows = db.execute("""SELECT center_id, account, username, enabled, binding_version, profile
                FROM bindings WHERE issuer=? AND subject=?""", (self.issuer, subject)).fetchall()
            existing = {key: (account, user, enabled, version, profile)
                        for key, account, user, enabled, version, profile in rows}
            result = {}
            for key, center in self.centers.items():
                grant = self.test_grant(db, subject, key) if center.environment == "test" else None
                if center.environment == "test" and not grant:
                    continue
                default = "read" if key == "history" else "write"
                account, user, enabled, version, profile = existing.get(key, (None, "", 1, 0, default))
                if not version and key != "history":
                    prior = db.execute("""SELECT profile FROM released_bindings WHERE
                        issuer=? AND subject=? AND center_id=?""", (self.issuer, subject, key)).fetchone()
                    if prior:
                        profile = prior[0]
                editable = bool(enabled and (center.self_binding or grant) and
                                (not version or account == center.config.acct_id))
                access = choices.get(key)
                if not version and not editable and not access:
                    continue
                if access:
                    user, version = access.kingdee_username, access.binding_version
                    profile = "write" if "write" in access.allowed_tools else "read"
                result[key] = dict(name=center.name, environment=center.environment, username=user,
                                   editable=editable, version=version, grant_name=grant[0] if grant else "",
                                   accessible=access is not None,
                                   role=effective_profile(profile, center))
            return result

    def update_account(self, subject, key, action, version, username="", uid=0):
        check_staff_access(subject)
        center = self.centers.get(key)
        if not center or action not in {"default", "add", "rebind", "remove"}:
            raise AuthError("invalid action")
        pk = (self.issuer, subject, key)
        account = center.config.acct_id
        now = int(time.time())
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            check_staff_access(subject)
            row = db.execute("""SELECT account,enabled,binding_version,profile FROM bindings
                WHERE issuer=? AND subject=? AND center_id=?""", pk).fetchone()
            if (row and (not row[1] or row[0] != account or row[2] != version)) or (
                    bool(row) != (action != "add")) or (not row and version != 0):
                raise AuthError("stale or disabled binding")
            if action == "default":
                if center.environment == "test":
                    raise ValueError("test center cannot be the default")
                db.execute("INSERT OR REPLACE INTO preferences VALUES(?,?,?)", pk)
                check_staff_access(subject)
                return
            if center.environment == "test":
                grant = self.test_grant(db, subject, key)
                if not grant or (action != "remove" and grant != (username, uid)):
                    raise AuthError("test access denied")
            elif not center.self_binding:
                raise AuthError("self binding disabled")
            if action == "remove":
                db.execute("INSERT OR REPLACE INTO released_bindings VALUES(?,?,?,?,?)",
                           (*pk, "read" if key == "history" else row[3], version + 1))
                db.execute("DELETE FROM bindings WHERE issuer=? AND subject=? AND center_id=?", pk)
                db.execute("DELETE FROM preferences WHERE issuer=? AND subject=? AND center_id=?", pk)
            elif action == "rebind":
                db.execute("""UPDATE bindings SET username=?,uid=?,verified_at=?,profile=?,binding_version=binding_version+1
                    WHERE issuer=? AND subject=? AND center_id=?""",
                           (username, uid, now, "read" if key == "history" else row[3], *pk))
            else:
                prior = db.execute("""SELECT profile,version FROM released_bindings
                    WHERE issuer=? AND subject=? AND center_id=?""", pk).fetchone()
                role, generation = prior or ("write", 0)
                if key == "history":
                    role = "read"
                db.execute("""INSERT INTO bindings(issuer,subject,center_id,account,username,uid,created,
                    verified_at,profile,binding_version) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (*pk, account, username, uid, now, now, role, generation+1))
                db.execute("DELETE FROM released_bindings WHERE issuer=? AND subject=? AND center_id=?", pk)
            check_staff_access(subject)

    def lookup(self, subject):
        check_staff_access(subject)
        # Disabled and stale records also block replacement via self-service.
        with self.connect() as db:
            return db.execute("SELECT username,uid FROM bindings WHERE issuer=? AND subject=? AND center_id='production'",
                              (self.issuer, subject)).fetchone()

    def contexts(self, subject):
        check_staff_access(subject)
        with self.connect() as db:
            rows = db.execute("""SELECT b.center_id,b.account,b.username,b.uid,b.profile,b.binding_version,
                              g.uid IS NOT NULL, EXISTS (SELECT 1 FROM permission_changes p
                                  WHERE p.issuer=b.issuer AND p.subject=b.subject AND p.center_id=b.center_id
                                    AND p.version=b.binding_version AND p.new_role='write')
                              FROM bindings b LEFT JOIN test_grants g
                              ON (b.issuer,b.subject,b.center_id,b.account,b.username,b.uid)=
                                 (g.issuer,g.subject,g.center_id,g.account,g.username,g.uid)
                              WHERE b.issuer=? AND b.subject=? AND b.enabled=1""", (self.issuer, subject)).fetchall()
        result = {}
        for key, account, username, uid, role, version, granted, approved in rows:
            center = self.centers.get(key)
            if not center or account != center.config.acct_id or (center.environment == "test" and not granted):
                continue
            role = effective_profile("read" if key == "history" and not approved else role, center)
            result[key] = OperatorContext(subject, username, frozenset({"kingdee_whoami", role}),
                                          expected_user_id=uid, center_id=key, binding_version=version)
        return result

    def preferred(self, subject):
        with self.connect() as db:
            row = db.execute("SELECT center_id FROM preferences WHERE issuer=? AND subject=?",
                             (self.issuer, subject)).fetchone()
        return row[0] if row else "production"

    def select(self, subject, key=None, *, choices=None):
        check_staff_access(subject)
        if choices is None:
            choices = self.contexts(subject)
        if key is not None:
            if not isinstance(key, str) or key not in choices:
                raise AuthError("center unavailable or not bound")
            return choices[key]
        if not choices:
            if self.lookup(subject):
                raise AuthError("production binding disabled or changed")
            return OperatorContext(subject, "", frozenset({"kingdee_whoami"}))
        preferred = self.preferred(subject)
        if preferred in choices and self.centers[preferred].environment != "test":
            return choices[preferred]
        # Do not silently forward reads to another ledger when a default is missing.
        return OperatorContext(subject, "", frozenset({"kingdee_whoami"}))

    @metrics.measure("auth_ms")
    def check(self, context):
        context.check_grant()
        check_staff_access(context.operator)
        if self.select(context.operator, context.center_id) != context:
            raise AuthError("binding changed; retry with current permissions")

    def set_default(self, subject, center_id):
        ctx = self.select(subject, center_id)
        self.update_account(subject, center_id, "default", ctx.binding_version)

    def change_role(self, subject, center_id, role, version):
        if role not in ("read", "write", "disabled"):
            raise ValueError("invalid role")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            key = (self.issuer, subject, center_id)
            row = db.execute("""SELECT profile,enabled,binding_version,account FROM bindings
                             WHERE issuer=? AND subject=? AND center_id=?""", key).fetchone()
            if not row or row[2] != version:
                raise ValueError("binding missing or version changed")
            if role != "disabled":
                center = self.centers.get(center_id)
                if not center or center.config.acct_id != row[3] or (role == "write" and (
                        center.ceiling != "write" or center.environment == "historical")):
                    raise ValueError("center unavailable, stale or read-only")
            old = row[0] if row[1] else "disabled"
            if center_id == "history" and old == "write" and not db.execute("""
                    SELECT 1 FROM permission_changes WHERE issuer=? AND subject=? AND center_id=?
                    AND version=? AND new_role='write'""", (*key, version)).fetchone():
                old = "read"
            if old == role:
                return version
            db.execute("""UPDATE bindings SET enabled=?,profile=?,binding_version=binding_version+1
                        WHERE issuer=? AND subject=? AND center_id=?""",
                       (int(role != "disabled"), role if role != "disabled" else row[0], *key))
            db.execute("""INSERT INTO permission_changes(changed,issuer,subject,center_id,old_role,new_role,version)
                        VALUES(?,?,?,?,?,?,?)""", (int(time.time()), *key, old, role, version+1))
            return version+1


class CenterRuntime:
    def __init__(self, centers, store, total):
        self.centers, self.store = centers, store
        self.budget = RequestBudget(total, centers)
        self.clients = {}
        self.tools = {}
        for key, center in centers.items():
            client = KingdeeWebAPIClient(center.config, budget=self.budget, check=store.check)
            self.clients[key] = client
            self.tools[key] = build_core_read_tools(client)
