"""Shared state for the two Kingdee runtimes; only the v2 schema is supported."""
import ipaddress
import hashlib
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import metrics

_DB_NETWORKS = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")))

_DATABASE = "kingdee_mcp"
_ROLE = "mcp_app"
_mode = os.getenv("MWE_STORE", "sqlite")
if _mode not in {"postgres", "sqlite"}:
    raise RuntimeError("MWE_STORE must be postgres or sqlite")
_enabled = _mode == "postgres"
_pool = None
_guard = threading.Lock()

def enabled():
    return _enabled


def record_factory(cursor):
    if not cursor.description:
        return tuple
    names = tuple(column.name for column in cursor.description)
    positions = {name: index for index, name in enumerate(names)}

    class Record(tuple):
        def keys(self):
            return names

        def __getitem__(self, key):
            return super().__getitem__(positions[key] if isinstance(key, str) else key)

    return Record


def get_pool():
    from psycopg_pool import ConnectionPool

    global _pool
    with _guard:
        if _pool is None:
            endpoint = os.environ["MWE_PG_HOST"]
            schema = os.environ["MWE_PG_SCHEMA"]
            # The endpoint is administrator-owned. Permit plaintext only on a
            # private address or a loopback database relay.
            address = ipaddress.ip_address(endpoint)
            private = address.is_loopback or any(address in network for network in _DB_NETWORKS)
            if not private or schema not in ("mcp_live", "mcp_verify"):
                raise RuntimeError("Unexpected database scope")
            password = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "mcp-db").read_text().strip()
            _pool = ConnectionPool(kwargs=dict(host=endpoint,port=15433,dbname=_DATABASE,user=_ROLE,
                  password=password,sslmode='disable',connect_timeout=3,application_name='kingdee-mcp-ha',
                  options=f"-c search_path={schema},pg_catalog -c statement_timeout=5000 -c lock_timeout=2000 -c idle_in_transaction_session_timeout=10000",
                  row_factory=record_factory), min_size=1,max_size=12, timeout=3,max_idle=120,
                  reconnect_timeout=30,check=ConnectionPool.check_connection,open=True)
        return _pool

class Database:
    def __init__(self,conn):
        self.conn=conn
    def execute(self,sql,params=None):
        if sql=="BEGIN IMMEDIATE":
            return self.conn.execute("SELECT pg_advisory_xact_lock(22611227)")
        if sql=="INSERT OR REPLACE INTO preferences VALUES(?,?,?)":
            sql="INSERT INTO preferences VALUES(?,?,?) ON CONFLICT (issuer,subject) DO UPDATE SET center_id=EXCLUDED.center_id"
        if sql=="INSERT OR REPLACE INTO released_bindings VALUES(?,?,?,?,?)":
            sql="INSERT INTO released_bindings VALUES(?,?,?,?,?) ON CONFLICT (issuer,subject,center_id) DO UPDATE SET profile=EXCLUDED.profile,version=EXCLUDED.version"
        return self.conn.execute(sql.replace('?', '%s'),params)
    def reserve(self,refs):
        with self.conn.cursor() as cur:
            cur.executemany('INSERT INTO claims(ref,created) VALUES(%s,%s)',refs)

@contextmanager
def connect(write=False):
    if not enabled():
        raise RuntimeError("Shared HA state is not configured")
    import psycopg
    from psycopg_pool import PoolTimeout

    try:
        started = time.monotonic()
        with get_pool().connection() as conn:
            metrics.elapsed("pg_wait_ms",started)
            with conn.transaction():
                db=Database(conn)
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
    except psycopg.IntegrityError:
        raise sqlite3.IntegrityError("Constraint violation") from None
    except (psycopg.Error, PoolTimeout):
        raise sqlite3.OperationalError("HA state unavailable") from None

def check_denied(digest):
    with connect() as db:
        row = db.execute("""SELECT enabled, last_ok IS NOT NULL,
              NOT EXISTS(SELECT 1 FROM staff_sync.denied WHERE subject_hash=?)
              FROM staff_sync.schedule WHERE id=1""",(digest,)).fetchone()
    if row is None or not row[1] or not row[2] or (not row[0] and os.environ['MWE_PG_SCHEMA']=='mcp_live'):
        raise ValueError('staff status denied or missing')

def ready():
    schema = os.environ.get("MWE_PG_SCHEMA")
    if not enabled() or schema not in {"mcp_live", "mcp_verify"}:
        return False
    with connect() as db:
        row = db.execute("""SELECT current_database(),current_user,current_schema(),
               NOT pg_is_in_recovery() AND current_setting('transaction_read_only')='off',
               (SELECT version FROM schema_info WHERE id=1), enabled, last_ok IS NOT NULL
               FROM staff_sync.schedule WHERE id=1""").fetchone()
        if not (row and row[:5] == (_DATABASE, _ROLE, schema, True, 2) and row[5] and row[6]):
            return None
        db.execute("SELECT subject_hash FROM staff_sync.denied LIMIT 0")
        identity = db.execute("""SELECT system_identifier::text,
            (SELECT oid FROM pg_database WHERE datname=current_database())
            FROM pg_catalog.pg_control_system()""").fetchone()
        if not identity or not all(identity):
            return None
        # A separate advisory key avoids disrupting business write traffic. A
        # savepoint rolls back the probe even when its assertions fail.
        if not db.execute("SELECT pg_try_advisory_xact_lock(?)", (22611231,)).fetchone()[0]:
            return None
        ref = secrets.token_hex(32)
        # psycopg creates a nested savepoint and also handles SQL errors without
        # masking the original exception on a failed transaction.
        with db.conn.transaction(force_rollback=True):
            args = (ref, 0)
            first = db.execute("INSERT INTO claims(ref,created) VALUES(?,?) ON CONFLICT(ref) DO NOTHING", args)
            if first.rowcount != 1:
                return None
            if db.execute("SELECT ref,created FROM claims WHERE ref=?", (ref,)).fetchone() != args:
                return None
            duplicate = db.execute("INSERT INTO claims(ref,created) VALUES(?,?) ON CONFLICT(ref) DO NOTHING", args)
            if duplicate.rowcount != 0:
                return None
    return hashlib.sha256(f"{identity[0]}:{identity[1]}:{schema}".encode("ascii")).hexdigest()

def validate(kind):
    with connect() as db:
        if db.execute("SELECT version FROM schema_info WHERE id=1").fetchone() != (2,):
            raise RuntimeError("Unsupported state schema")
        if kind=='oauth':
            db.execute('SELECT id,active FROM clients LIMIT 0')
            db.execute('SELECT access,refresh,credentials,busy FROM grants LIMIT 0')
            db.execute('SELECT token,family FROM spent LIMIT 0')
        if kind=='bindings':
            db.execute('SELECT binding_version,enabled,profile FROM bindings LIMIT 0')
            db.execute('SELECT ref FROM claims LIMIT 0')
