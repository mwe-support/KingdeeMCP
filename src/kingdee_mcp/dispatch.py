"""Admission is per verified operator, never per browser connection."""
import hashlib
import json
import time
import threading
import collections
from contextlib import contextmanager
from contextvars import ContextVar
from . import metrics, ha_store

lane = ContextVar("work_class", default="read")
guard = ContextVar("write_guard", default=None)
WRITE_LOCK = 22611229


def category(name, args, mutation):
    if mutation:
        return "write"
    if name in ("kingdee_whoami", "kingdee_list_forms"):
        return "local"
    if (name in ("kingdee_query_subledger", "kingdee_material_image",
                 "kingdee_query_purchase_order_progress")
            or any(isinstance(args.get(k), int) and args[k] >= cap for k, cap in
                   (("limit", 80), ("start_row", 1000)))
            or len(args.get("field_keys") or "") > 512
            or (name == "kingdee_query_bills" and not args.get("filter_string")
                and args.get("limit", 0) >= 40)):
        return "heavy"
    return "read"


class Fair:
    """One FIFO per user with blocked-lane bypass, round robin between users."""
    def __init__(self, slots):
        self.slots = slots
        self.cv = threading.Condition()
        self.waiting = collections.OrderedDict()
        self.users = collections.Counter()
        self.active = collections.Counter()
        self.last = None

    def eligible(self, user, kind):
        if kind == "local":
            return self.active["local"] < 1
        if kind in ("heavy", "write") and self.active[kind]:
            return False
        if kind != "write" and self.users[user] >= 2:
            return False
        return True

    def pick(self, local):
        # Separate capacity for operations which do not access the ERP.
        for u in sorted(self.waiting, key=lambda key: key == self.last):
            for token, kind in self.waiting[u]:
                if (kind == "local") == local and self.eligible(u, kind):
                    return token
        return None

    def acquire(self, user, kind, timeout):
        until = time.monotonic() + timeout
        token = object()
        local = kind == "local"
        with self.cv:
            if sum(map(len, self.waiting.values())) >= 64 or len(self.waiting.get(user, ())) >= 12:
                return False
            q = self.waiting.setdefault(user, [])
            q.append((token, kind))
            try:
                while True:
                    if self.pick(local) is token and (local or self.slots.acquire(False)):
                        self.last = user
                        self.waiting.move_to_end(user)
                        self.active[kind] += 1
                        if kind in ("read","heavy"):
                            self.users[user] += 1
                        return True
                    left = until - time.monotonic()
                    if left <= 0:
                        return False
                    self.cv.wait(left)
            finally:
                q.remove((token, kind))
                if not q:
                    del self.waiting[user]
                self.cv.notify_all()

    def release(self, user, kind):
        with self.cv:
            if kind != "local":
                self.slots.release()
            if kind in ("read","heavy"):
                self.users[user] -= 1
                if not self.users[user]:
                    del self.users[user]
            self.active[kind] -= 1
            self.cv.notify_all()


class GuardBusy(Exception):
    pass


@contextmanager
def write_guard():
    # All write workflows share one advisory key, distinct from grant transactions.
    # Keep ownership until the coroutine itself has exited, even on cancellation.
    if not ha_store.enabled():
        yield
        return
    with ha_store.connect() as db:
        db.execute("SET LOCAL idle_in_transaction_session_timeout='75s'")
        if not db.execute("SELECT pg_try_advisory_xact_lock(?) AND NOT pg_is_in_recovery()", (WRITE_LOCK,)).fetchone()[0]:
            raise GuardBusy()
        token = guard.set(db)
        try:
            yield
        finally:
            guard.reset(token)


def check_write_link():
    if lane.get() == "write" and ha_store.enabled():
        db = guard.get()
        if db is None or not db.execute("""SELECT NOT pg_is_in_recovery() AND EXISTS (
              SELECT 1 FROM pg_locks WHERE locktype='advisory' AND pid=pg_backend_pid()
              AND classid=0 AND objid=? AND objsubid=1 AND mode='ExclusiveLock' AND granted
            )""", (WRITE_LOCK,)).fetchone()[0]:
            raise RuntimeError("Write coordination unavailable")


def claim_termination(account, pid):
    """Mirror the existing 600 second workflow cooldown across both nodes."""
    if not ha_store.enabled():
        return True
    check_write_link()
    if guard.get() is None:
        raise RuntimeError("No workflow write guard")
    with ha_store.connect(write=True) as db:
        now = db.execute("SELECT floor(extract(epoch FROM clock_timestamp()))::bigint").fetchone()[0]
        def reference(bucket):
            raw = json.dumps(["workflow-terminate-v1",str(account),str(pid),bucket]).encode()
            return hashlib.sha256(raw).hexdigest()
        refs = [reference(now//600),reference(now//600-1)]
        if db.execute("SELECT 1 FROM claims WHERE ref=ANY(?) AND created>? LIMIT 1", (refs,now-600)).fetchone():
            return False
        db.reserve([(refs[0],now)])
        return True


async def execute(kind, handler, args, context):
    token = lane.set(kind)
    try:
        if kind == "write":
            with write_guard():
                return await handler(args, context)
        return await handler(args, context)
    finally:
        lane.reset(token)
