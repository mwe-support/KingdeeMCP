"""Bounded, non-identifying stage metrics added to the existing per-request audit."""
import time
from contextvars import ContextVar
from contextlib import contextmanager

current = ContextVar("mcp_perf", default=None)


def mark(key, value=1):
    record = current.get()
    if record is not None:
        record[key] = value


def elapsed(stage, start):
    record = current.get()
    if record is not None:
        record[stage] = round(record.get(stage, 0) + (time.monotonic()-start)*1000, 3)


@contextmanager
def measure(stage):
    start = time.monotonic()
    try:
        yield
    finally:
        elapsed(stage, start)


def classify(error):
    message = str(error).lower()
    if any(s in message for s in ('无效字段', '无效 field', '字段不存在', 'invalid field', '不存在的字段')):
        return 'invalid_field'
    if any(s in message for s in ('没有权限', '无权限', 'permission denied')):
        return 'erp_denied'
    if isinstance(error, TimeoutError):
        return 'timeout'
    return 'runtime' if isinstance(error, RuntimeError) else 'other'
