from __future__ import annotations

import hmac
import json
import logging
import os
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from typing import Any

from .auth import OperatorContext

MAX_ACCESS_LOG_RETENTION_DAYS = 30
_WRITE_OPERATIONS = {"save", "submit", "audit", "unaudit", "delete", "push", "workflow_audit",
                     "workflow_terminate_unaudit", "voucher_generate", "voucher_start"}
_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:/-]{1,128}")
_MAX_UPSTREAM_EVENTS = 16


@dataclass(frozen=True)
class AccessLogConfig:
    path: str
    retention_days: int = MAX_ACCESS_LOG_RETENTION_DAYS
    audit_key: bytes | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.path)


def load_access_log_config() -> AccessLogConfig:
    path = os.getenv("MCP_ACCESS_LOG_PATH", "").strip()
    raw_retention = os.getenv(
        "MCP_ACCESS_LOG_RETENTION_DAYS",
        str(MAX_ACCESS_LOG_RETENTION_DAYS),
    ).strip()
    try:
        retention_days = int(raw_retention)
    except ValueError as exc:
        raise ValueError("MCP_ACCESS_LOG_RETENTION_DAYS must be an integer") from exc
    if not 1 <= retention_days <= MAX_ACCESS_LOG_RETENTION_DAYS:
        raise ValueError(
            f"MCP_ACCESS_LOG_RETENTION_DAYS must be between 1 and {MAX_ACCESS_LOG_RETENTION_DAYS}"
        )
    credentials = os.getenv("CREDENTIALS_DIRECTORY")
    key_path = Path(credentials) / "audit-key" if credentials else None
    audit_key = bytes.fromhex(key_path.read_text(encoding="ascii").strip()) if key_path and key_path.is_file() else None
    if audit_key is not None and len(audit_key) != 32:
        raise ValueError("audit-key must contain 32 bytes encoded as hex")
    return AccessLogConfig(path=path, retention_days=retention_days, audit_key=audit_key)


class UpstreamAudit:
    def __init__(self, request_id: str, key: bytes | None):
        self.request_id = request_id
        self.key = key
        self.operator_context: OperatorContext | None = None
        self.task_ref: str | None = None
        self.center_snapshot: dict[str, OperatorContext] | None = None
        self.events: list[dict[str, Any]] = []
        self.total = 0

    def fingerprint(self, category: str, value: Any) -> str | None:
        if self.key is None or type(value) not in (str, int):
            return None
        text = str(value)
        if not _IDENTIFIER.fullmatch(text):
            return None
        return hmac.digest(self.key, f"{category}:{text}".encode("ascii"), "sha256").hex()

    def add(self, operation: str, data: Any, form_id: Any, upstream_id: str) -> None:
        self.total += 1
        if len(self.events) >= _MAX_UPSTREAM_EVENTS:
            if operation not in {"voucher_generate", "voucher_start"}:
                return
            # Keep the one-shot commands even when the read-only checks filled the buffer.
            self.events.pop(0)
        event: dict[str, Any] = {"action": operation, "request_id": upstream_id}
        data = data if isinstance(data, dict) else {}
        if form := self.fingerprint("form", form_id or data.get("FormId")):
            event["form_ref"] = form
        if operation in _WRITE_OPERATIONS or operation == "view":
            model = data.get("Model")
            model = model if isinstance(model, dict) else {}
            refs: dict[str, list[str]] = {}
            for field, category, source in (
                ("Ids", "id", data), ("Id", "id", data), ("Numbers", "number", data),
                ("FID", "id", model), ("Id", "id", model), ("FMaterialId", "id", model),
                ("FBillNo", "number", model), ("FNumber", "number", model),
            ):
                values = source.get(field)
                if values is None:
                    continue
                values = values if isinstance(values, list) else [values]
                for value in values[:8]:
                    parts = value.split(",", 8)[:8] if field == "Ids" and isinstance(value, str) else [value]
                    for part in parts:
                        if ref := self.fingerprint(category, part):
                            group = refs.setdefault(category, [])
                            if ref not in group and len(group) < 8:
                                group.append(ref)
            if refs:
                event["bill_refs"] = refs
        if operation == "workflow_audit":
            approval_type = data.get("ApprovalType")
            if type(approval_type) is int and approval_type in (1, 2):
                event["workflow_action"] = "approve" if approval_type == 1 else "reject"
        self.events.append(event)


current_upstream_audit: ContextVar[UpstreamAudit | None] = ContextVar("current_upstream_audit", default=None)


def upstream_request_headers(
    operation: str, headers: dict[str, str], data: Any, *, form_id: Any = None, rid: str | None = None
) -> dict[str, str]:
    audit = current_upstream_audit.get()
    if audit is None:
        return headers
    # The suffix distinguishes individual HTTP attempts under the same MCP request.
    upstream_id = rid or f"{audit.request_id}.{audit.total + 1}"
    audit.add(operation, data, form_id, upstream_id)
    return {**headers, "X-Request-ID": upstream_id}


def record_upstream_status(request_id: str | None, status: int, body: Any = None) -> None:
    audit = current_upstream_audit.get()
    if audit is None or not audit.events or not request_id:
        return
    event = audit.events[-1]
    if event["request_id"] != request_id:
        return
    event["http_status"] = status
    if event["action"] not in _WRITE_OPERATIONS or not isinstance(body, dict):
        return
    result = body.get("Result")
    if not isinstance(result, dict):
        return
    response_status = result.get("ResponseStatus")
    if isinstance(response_status, dict) and type(response_status.get("IsSuccess")) is bool:
        event["business_success"] = response_status["IsSuccess"]
    refs = []
    for field, category in (("Id", "id"), ("FID", "id"), ("Number", "number"), ("FBillNo", "number")):
        if ref := audit.fingerprint(category, result.get(field)):
            if ref not in refs:
                refs.append(ref)
    if refs:
        event["result_bill_refs"] = refs


class RetentionTimedRotatingFileHandler(TimedRotatingFileHandler):
    def __init__(self, filename: str, retention_days: int) -> None:
        self.retention_seconds = retention_days * 86400
        super().__init__(
            filename,
            when="midnight",
            interval=1,
            backupCount=retention_days,
            encoding="utf-8",
            delay=True,
            utc=True,
            errors="backslashreplace",
        )
        self.prune_expired()

    def doRollover(self) -> None:  # noqa: N802
        super().doRollover()
        self.prune_expired()

    def prune_expired(self) -> None:
        cutoff = time.time() - self.retention_seconds
        base_path = Path(self.baseFilename)
        for candidate in base_path.parent.glob(f"{base_path.name}.*"):
            try:
                if candidate.is_file() and candidate.stat().st_mtime < cutoff:
                    candidate.unlink()
            except FileNotFoundError:
                continue


class JsonAccessLogger:
    def __init__(self, config: AccessLogConfig) -> None:
        self.config = config
        self._logger: logging.Logger | None = None
        self._handler: RetentionTimedRotatingFileHandler | None = None
        if not config.enabled:
            return

        log_path = Path(config.path)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handler = RetentionTimedRotatingFileHandler(
            str(log_path),
            retention_days=config.retention_days,
        )
        handler.setFormatter(logging.Formatter("%(message)s"))

        logger = logging.Logger(f"kingdee_mcp.access.{id(self)}", level=logging.INFO)
        logger.propagate = False
        logger.addHandler(handler)
        self._logger = logger
        self._handler = handler

    def write(self, event: dict[str, Any]) -> None:
        if self._logger is None:
            return
        payload = {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "event": "mcp_access",
            **event,
        }
        self._logger.info(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))

    def upstream_audit(self, request_id: str) -> UpstreamAudit:
        return UpstreamAudit(request_id, self.config.audit_key)

    def close(self) -> None:
        if self._logger is None or self._handler is None:
            return
        self._logger.removeHandler(self._handler)
        self._handler.close()
        self._handler = None
        self._logger = None
