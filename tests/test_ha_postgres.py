"""Use only a disposable PostgreSQL service and a mocked ERP sender."""
import asyncio
import hashlib
import os
import sqlite3
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from kingdee_mcp import dispatch, ha_store, voucher_generation
from kingdee_mcp.auth import AuthError, OperatorContext
from kingdee_mcp.oauth_clients import ClientStore, binding_stamp
from kingdee_mcp.centers import check_staff_access
from kingdee_mcp.workflow_termination import ProcessManager


pytestmark = pytest.mark.skipif(
    os.getenv("KINGDEE_CI_POSTGRES") != "1", reason="requires disposable postgres CI service"
)


@pytest.fixture(scope="module")
def pool():
    from psycopg import connect
    from psycopg_pool import ConnectionPool

    kwargs = dict(host="127.0.0.1", port=15433, dbname="kingdee_ci", user="postgres",
                  connect_timeout=3)
    with connect(**kwargs) as db:
        db.execute("""
            CREATE SCHEMA mcp_verify;
            CREATE SCHEMA staff_sync;
            CREATE TABLE mcp_verify.schema_info(id int PRIMARY KEY, version int NOT NULL);
            INSERT INTO mcp_verify.schema_info VALUES (1, 2);
            CREATE TABLE mcp_verify.claims(ref text PRIMARY KEY, created bigint NOT NULL);
            CREATE TABLE mcp_verify.clients(id text PRIMARY KEY, audience text, redirects text,
                expires bigint, active bigint DEFAULT 0);
            CREATE TABLE mcp_verify.grants(id text PRIMARY KEY, client text REFERENCES mcp_verify.clients(id)
                ON DELETE CASCADE, subject text, binding text, access text UNIQUE, refresh text UNIQUE,
                credentials bytea, deadline bigint, expires bigint, busy bigint DEFAULT 0);
            CREATE TABLE mcp_verify.spent(token text PRIMARY KEY,
                family text REFERENCES mcp_verify.grants(id) ON DELETE CASCADE);
            CREATE TABLE staff_sync.schedule(id int PRIMARY KEY, enabled boolean, last_ok timestamptz);
            CREATE TABLE staff_sync.denied(subject_hash text PRIMARY KEY);
            INSERT INTO staff_sync.schedule VALUES(1, true, now());
        """)
    with ConnectionPool(kwargs={**kwargs, "options": "-c search_path=mcp_verify,pg_catalog -c client_encoding=UTF8",
                                "row_factory": ha_store.record_factory},
                        min_size=1, max_size=4, timeout=3, open=False) as pool:
        yield pool


@pytest.fixture(autouse=True)
def shared_state(monkeypatch, pool):
    monkeypatch.setattr(ha_store, "_enabled", True)
    monkeypatch.setattr(ha_store, "get_pool", lambda: pool)
    monkeypatch.setenv("MWE_PG_SCHEMA", "mcp_verify")
    monkeypatch.delenv("MCP_DIRECTORY_REVOCATIONS", raising=False)
    monkeypatch.delenv("MCP_REVOCATION_LEDGER", raising=False)


def test_contending_write_cannot_dispatch_but_can_after_release(pool):
    sent = []

    async def fake_erp(args, ctx):
        dispatch.check_write_link()
        sent.append(1)

    with pool.connection() as other_node:
        other_node.execute("SELECT pg_advisory_xact_lock(22611229)")
        with pytest.raises(dispatch.GuardBusy):
            asyncio.run(dispatch.execute("write", fake_erp, {}, None))
        assert not sent
    asyncio.run(dispatch.execute("write", fake_erp, {}, None))
    assert sent == [1]


def test_claims_survive_connections_and_conflict_rolls_back_batch():
    assert not voucher_generation.claimed("fixture", 10, [31, 33])
    voucher_generation.reserve("fixture", 10, [31])
    with pytest.raises(voucher_generation.Refused, match="Do not repeat"):
        voucher_generation.reserve("fixture", 10, [33, 31])
    assert voucher_generation.claimed("fixture", 10, [31])
    assert not voucher_generation.claimed("fixture", 10, [33])
    assert not voucher_generation.claimed("different-ledger", 10, [31])
    with pytest.raises(sqlite3.IntegrityError):
        with ha_store.connect(write=True) as db:
            db.reserve([("synthetic", 0), ("synthetic", 0)])


def test_staff_revocation_blocks_other_connection(pool):
    subject = "fixture-employee"
    check_staff_access(subject)
    with pool.connection() as other_node:
        other_node.execute("INSERT INTO staff_sync.denied VALUES (%s)",
                           (hashlib.sha256(subject.encode()).hexdigest(),))
    with pytest.raises(AuthError, match="revoked"):
        check_staff_access(subject)


def test_driver_preserves_named_and_positional_rows():
    with ha_store.connect() as db:
        row = db.execute("SELECT version FROM schema_info WHERE id=?", (1,)).fetchone()
    assert row == (2,)
    assert row[0] == row["version"] == 2
    assert dict(row) == {"version": 2}


def test_readiness_proves_unique_claim_and_rolls_it_back(pool, monkeypatch):
    monkeypatch.setattr(ha_store, "_DATABASE", "kingdee_ci")
    monkeypatch.setattr(ha_store, "_ROLE", "postgres")
    with pool.connection() as db:
        count = db.execute("SELECT count(*) FROM claims").fetchone()
    identity = ha_store.ready()
    assert len(identity) == 64 and ha_store.ready() == identity
    with pool.connection() as db:
        assert db.execute("SELECT count(*) FROM claims").fetchone() == count
        db.execute("SELECT pg_advisory_xact_lock(22611231)")
        assert not ha_store.ready()
    with pool.connection() as db:
        db.execute("ALTER TABLE claims DROP CONSTRAINT claims_pkey")
    try:
        with pytest.raises(sqlite3.OperationalError):
            ha_store.ready()
    finally:
        with pool.connection() as db:
            db.execute("ALTER TABLE claims ADD PRIMARY KEY(ref)")
    assert ha_store.ready() == identity


def test_readiness_requires_cooldown_timestamp_permission(pool, monkeypatch):
    from uuid import uuid4
    from psycopg import sql

    role = "ci_claims_" + uuid4().hex
    name = sql.Identifier(role)
    monkeypatch.setattr(ha_store, "_DATABASE", "kingdee_ci")
    monkeypatch.setattr(ha_store, "_ROLE", role)
    connect = ha_store.connect

    @contextmanager
    def limited_connection():
        with connect() as db:
            db.conn.execute(sql.SQL("SET LOCAL ROLE {}").format(name))
            yield db

    monkeypatch.setattr(ha_store, "connect", limited_connection)
    with pool.connection() as db:
        db.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(name))
        db.execute(sql.SQL("GRANT USAGE ON SCHEMA mcp_verify, staff_sync TO {}").format(name))
        db.execute(sql.SQL("GRANT SELECT ON schema_info, staff_sync.schedule, staff_sync.denied TO {}").format(name))
        db.execute(sql.SQL("GRANT EXECUTE ON FUNCTION pg_catalog.pg_control_system() TO {}").format(name))
        db.execute(sql.SQL("GRANT INSERT(ref,created), SELECT(ref) ON claims TO {}").format(name))
    try:
        with pytest.raises(sqlite3.OperationalError):
            ha_store.ready()
        with pool.connection() as db:
            db.execute(sql.SQL("GRANT SELECT(created) ON claims TO {}").format(name))
        assert ha_store.ready()
    finally:
        with pool.connection() as db:
            db.execute(sql.SQL("DROP OWNED BY {}").format(name))
            db.execute(sql.SQL("DROP ROLE {}").format(name))


def test_fixed_grant_rotates_across_shared_database_and_rechecks_history():
    from dataclasses import replace

    key = Fernet.generate_key()
    actor = OperatorContext("employee", "fixture", frozenset({"read"}), center_id="history",
                            expected_user_id=12, binding_version=1)
    centers = {"history": SimpleNamespace(config=SimpleNamespace(acct_id="fixture"))}
    store = SimpleNamespace(centers=centers, contexts=lambda subject: {"history": actor},
                            select=lambda subject, choices: choices["history"])

    def node():
        auth = SimpleNamespace(issuer="https://issuer.invalid", resource="https://fixture.invalid/mcp",
                               client_id="fixed", centers=centers, store=store, authenticate=lambda _: actor)
        return ClientStore(auth, None, key)

    a, b = node(), node()
    upstream = dict(access_token="synthetic", refresh_token="synthetic-refresh", expires_in=300)
    stamp = binding_stamp(actor, store.contexts(actor.operator), centers)
    pair = a.issue(a.fixed_client, actor.operator, upstream, family="fixture-family", approved=stamp)
    original = b.authenticate(pair["access_token"])
    original.check_grant()
    next_pair = b.refresh(b.fixed_client, pair["refresh_token"], lambda **kwargs: upstream.copy())
    with pytest.raises(AuthError):
        original.check_grant()
    reopened = node()
    active = reopened.authenticate(next_pair["access_token"])
    actor = replace(actor, allowed_tools=frozenset({"write"}), binding_version=2)
    with pytest.raises(AuthError):
        active.check_grant()
    with pytest.raises(AuthError):
        a.authenticate(next_pair["access_token"])
    with pytest.raises(AuthError):
        b.refresh(b.fixed_client, next_pair["refresh_token"], lambda **kw: pytest.fail("unexpected refresh"))


@pytest.mark.parametrize("failure", ("revoked", "lost_lock"))
def test_termination_denies_send_after_committed_claim(monkeypatch, pool, failure):
    subject = f"fixture-{failure}"
    sent = []
    claimed = dispatch.claim_termination

    def claim_then_change(account, pid):
        assert claimed(account, pid)
        with pool.connection() as other_node:
            if failure == "revoked":
                other_node.execute("INSERT INTO staff_sync.denied VALUES (%s)",
                                   (hashlib.sha256(subject.encode()).hexdigest(),))
            else:
                holder = dispatch.guard.get().conn
                assert other_node.execute("SELECT pg_terminate_backend(%s)", (holder.info.backend_pid,)).fetchone()[0]
        return True

    async def post(*args, **kwargs):
        sent.append(args)
        pytest.fail("must not attempt a write")

    client = SimpleNamespace(check=lambda ctx: check_staff_access(ctx.operator),
                             config=SimpleNamespace(acct_id=subject))
    ctx = SimpleNamespace(operator=subject)
    manager = ProcessManager(client, ctx, SimpleNamespace(post=post), "synthetic",
                             {"form_id": "FIXTURE", "bill_id": "75"})
    manager.target = SimpleNamespace(pid="75", fid="75")
    monkeypatch.setattr(dispatch, "claim_termination", claim_then_change)

    async def run(args, actor):
        await manager.post("fixture", {}, mutation=True)

    with pytest.raises(AuthError if failure == "revoked" else sqlite3.OperationalError):
        asyncio.run(dispatch.execute("write", run, {}, ctx))
    assert not sent and not manager.sent

    async def recheck(args, actor):
        assert claimed(subject, "75") is False

    asyncio.run(dispatch.execute("write", recheck, {}, ctx))
