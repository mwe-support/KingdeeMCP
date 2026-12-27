from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import os
import socket
import sqlite3
import stat
import sys
import threading
import time
import uuid
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .access_log import JsonAccessLogger, current_upstream_audit, load_access_log_config
from .auth import AuthError, OperatorContext, authenticate_authorization_header, load_token_records, local_operator_context
from .config import ServiceConfig, TransportConfig, load_service_config, load_transport_config
from .site_config import SITE
from .kingdee_client import KingdeeWebAPIClient
from .centers import CenterBindings, CenterRuntime, check_staff_access, load_centers
from . import dispatch, ha_store, ha_transport, metrics, query_policy, release_runtime
from .permissions import is_write, tool_allowed
from .routing import RouteError, catalog, resolve
from .casdoor_auth import CasdoorAuth, IDENTITY, WHOAMI
from .oauth_clients import REGISTER, REVOKE, references
from .binding import Rejected, fields
from .binding import ACCOUNT, AUTHORIZE, BASE, CALLBACK, COOKIE, REDIRECT, TOKEN, BindingAudit, BindingFlow, BindingStore
from .light_tools import (
    ALL_LIGHTWEIGHT_TOOL_NAMES,
    MATERIAL_IMAGE_TOOL_NAME,
    build_core_read_tools,
)

SERVER_NAME = "kingdee-mcp-lite"
SERVER_VERSION = "0.2.0"
PROTOCOL_VERSION = "2025-03-26"


class KingdeeThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = int(os.getenv("MCP_HTTP_REQUEST_QUEUE_SIZE", "128") or "128")


class CloudflareOriginServer(KingdeeThreadingHTTPServer):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        if not hasattr(socket, "AF_UNIX") or not hasattr(os, "geteuid"):
            raise RuntimeError("The trusted origin socket requires POSIX Unix sockets")
        self.address_family = socket.AF_UNIX
        super().__init__(*args, **kwargs)

    def server_bind(self) -> None:
        parent = Path(self.server_address).parent.stat()
        if parent.st_uid != os.geteuid() or stat.S_IMODE(parent.st_mode) != 0o700:
            raise PermissionError("Cloudflare origin socket directory must be owned by the service and have mode 0700")
        self.socket.bind(self.server_address)
        os.chmod(self.server_address, 0o600)
        self.server_name = "localhost"
        self.server_port = 0


class AsyncLoopRunner:
    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, name="kingdee-mcp-async", daemon=True)
        self._thread.start()

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_forever()
        finally:
            jobs = asyncio.all_tasks(self._loop)
            for job in jobs:
                job.cancel()
            if jobs:
                self._loop.run_until_complete(asyncio.gather(*jobs, return_exceptions=True))
            self._loop.run_until_complete(ha_transport.shutdown())
            self._loop.close()

    def run(self, coro, *, timeout: float | None = None) -> Any:
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return future.result(timeout=timeout)
        except FutureTimeoutError:
            future.cancel()
            raise

    def close(self) -> None:
        if self._loop.is_closed():
            return
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5)


@dataclass
class AuthConfig:
    token_config: str
    auth_disabled: bool
    default_kingdee_username: str
    records: dict[str, Any]
    fingerprint: tuple[int, int, int, int] | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @classmethod
    def load(cls, transport: TransportConfig, service: ServiceConfig) -> "AuthConfig":
        records: dict[str, Any] = {}
        fingerprint: tuple[int, int, int, int] | None = None
        if transport.token_config and not transport.auth_disabled:
            records = load_token_records(transport.token_config)
            fingerprint = cls._fingerprint_for_path(transport.token_config)
        return cls(
            token_config=transport.token_config,
            auth_disabled=transport.auth_disabled,
            default_kingdee_username=service.default_username,
            records=records,
            fingerprint=fingerprint,
        )

    @staticmethod
    def _fingerprint_for_path(path: str) -> tuple[int, int, int, int] | None:
        try:
            stat_result = Path(path).stat()
        except FileNotFoundError:
            return None
        return (stat_result.st_mtime_ns, stat_result.st_ctime_ns, stat_result.st_size, stat_result.st_ino)

    def records_for_request(self) -> dict[str, Any]:
        if self.auth_disabled or not self.token_config:
            return self.records
        fingerprint = self._fingerprint_for_path(self.token_config)
        if fingerprint == self.fingerprint:
            return self.records
        with self._lock:
            fingerprint = self._fingerprint_for_path(self.token_config)
            if fingerprint == self.fingerprint:
                return self.records
            try:
                records = load_token_records(self.token_config)
            except Exception as exc:
                raise AuthError(f"token config reload failed: {exc}") from exc
            self.records = records
            self.fingerprint = fingerprint
            return self.records

    def summary(self) -> dict[str, Any]:
        records = self.records
        try:
            records = self.records_for_request()
        except AuthError:
            records = {}
        return {
            "auth_disabled": self.auth_disabled,
            "token_configured": bool(self.token_config),
            "active_tokens": len([record for record in records.values() if getattr(record, "enabled", False)]),
        }


class KingdeeLiteApplication:
    def __init__(
        self,
        service_config: ServiceConfig | None = None,
        transport_config: TransportConfig | None = None,
        client: KingdeeWebAPIClient | None = None,
        access_logger: JsonAccessLogger | None = None,
    ) -> None:
        self.runtime = None
        registry = os.getenv("MCP_CENTER_CONFIG")
        if registry:
            if os.getenv("MCP_AUTH_MODE") != "casdoor" or service_config or client:
                raise ValueError("Configured centers require the Casdoor HTTP gateway")
            centers = load_centers(registry, os.environ["CREDENTIALS_DIRECTORY"])
            service_config = centers["production"].config
        self.service_config = service_config or load_service_config()
        self.transport_config = transport_config or load_transport_config()
        self.auth = AuthConfig.load(self.transport_config, self.service_config)
        if ha_store.enabled() != ha_transport.enabled() or (ha_store.enabled() and not registry):
            raise ValueError("HA requires configured centers, shared state and the guarded direct ERP transport")
        self.release = None
        if ha_store.enabled():
            if not sys.dont_write_bytecode:
                raise ValueError("HA requires PYTHONDONTWRITEBYTECODE=1")
            self.release = release_runtime.capture()
        max_kingdee = int(os.getenv("MCP_MAX_CONCURRENT_KINGDEE_REQUESTS", "4") or "4")
        if registry:
            if self.transport_config.issuer_url != SITE.issuer:
                raise ValueError("Casdoor issuer differs from site policy")
            if self.transport_config.transport != "streamable-http" or self.auth.auth_disabled:
                raise ValueError("Configured centers require authenticated HTTP")
            if not os.getenv("MCP_BINDING_DB"):
                raise ValueError("Configured centers require the persisted authorization store")
            if json.loads(Path(os.environ["MCP_OAUTH_BINDINGS"]).read_text(encoding="utf-8")) != {}:
                raise ValueError("Migrate legacy manual rules before enabling centers")
            store = CenterBindings(os.environ["MCP_BINDING_DB"], self.transport_config.issuer_url, centers)
            self.runtime = CenterRuntime(centers, store, max(1, max_kingdee))
            self.client = self.runtime.clients["production"]
            self.tools = dict(self.runtime.tools["production"])
        else:
            self.client = client or KingdeeWebAPIClient(self.service_config, max_concurrent_requests=max_kingdee)
            self.tools = build_core_read_tools(self.client)
        self.oauth = None
        self.binding = None
        if os.getenv("MCP_AUTH_MODE", "bearer") != "bearer":
            if os.environ["MCP_AUTH_MODE"] != "casdoor" or self.auth.auth_disabled:
                raise ValueError("Invalid authentication mode")
            self.oauth = CasdoorAuth(self.transport_config.issuer_url, self.transport_config.resource_server_url,
                                     os.environ["MCP_OAUTH_CLIENT_ID"], os.environ["MCP_OAUTH_BINDINGS"])
            self.tools[WHOAMI] = IDENTITY
            if db := os.getenv("MCP_BINDING_DB"):
                self.oauth.centers = self.runtime
                self.oauth.store = self.runtime.store if self.runtime else BindingStore(db, self.service_config.acct_id)
                self.binding = BindingFlow(self.oauth, self.service_config, self.oauth.store)
        self.access_logger = access_logger or JsonAccessLogger(load_access_log_config())
        if self.binding and self.binding.clients:
            audit = self.access_logger.config
            if not audit.enabled or not audit.audit_key or len(audit.audit_key) != 32:
                self.access_logger.close()
                raise ValueError("DCR requires an audit path and a 32-byte audit key")
        self._runner = AsyncLoopRunner()
        self._tool_semaphore = threading.BoundedSemaphore(max(1, int(os.getenv("MCP_MAX_CONCURRENT_TOOLS", "8") or "8")))
        self._fair = dispatch.Fair(self._tool_semaphore)
        self._reads = query_policy.Reads()
        self._material_image_semaphore = threading.BoundedSemaphore(
            max(1, int(os.getenv("MCP_MAX_CONCURRENT_MATERIAL_IMAGE_TRANSFERS", "1") or "1"))
        )

    def ha_readiness(self):
        if not self.release or not (
            ha_store.enabled() and ha_transport.enabled() and self.runtime and self.oauth and self.binding
        ):
            return HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False}
        try:
            centers = self.runtime.centers
            if (not self.binding.fixed or not {"production", "history"} <= centers.keys()
                    or centers["production"].environment != "production"
                    or centers["history"].environment not in {"historical", "active_legacy"}):
                return HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False}
            database = ha_store.ready()
            if not database:
                return HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False}
            ha_transport.trust()
        except (OSError, ValueError, LookupError, sqlite3.Error, RuntimeError):
            return HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False}
        policy = {key: {"environment": center.environment, "ceiling": center.ceiling,
                        "max_concurrent": center.limit} for key, center in centers.items()}
        return HTTPStatus.OK, {**self.release, "ok": True, "store": "postgres",
                               "schema": os.environ["MWE_PG_SCHEMA"], "schema_version": 2,
                               "primary": True, "directory_ready": True, "direct_erp": True,
                               "database_id": database, "claim_probe": "rollback_ok",
                               "oauth_mode": "fixed+dcr" if self.binding.clients else "fixed",
                               "centers": policy}

    def close(self) -> None:
        self._runner.close()
        self.access_logger.close()

    def context_from_headers(self, headers: dict[str, str] | None = None) -> OperatorContext:
        headers = headers or {}
        if self.oauth:
            header = next((v for k, v in headers.items() if k.lower() == "authorization"), "")
            scheme, _, token = header.partition(" ")
            if self.binding and self.binding.fixed:
                if scheme.lower() != "bearer" or not token.startswith("kda_"):
                    raise AuthError("MCP authorization must be renewed")
                return self.binding.fixed.authenticate(token, allow_dynamic=bool(self.binding.clients))
            if self.binding and self.binding.clients and scheme.lower() == "bearer" and token.startswith("kda_"):
                return self.binding.clients.authenticate(token)
            return self.oauth.authenticate(header)
        if self.auth.auth_disabled:
            return local_operator_context(self.auth.default_kingdee_username)
        if not self.auth.token_config:
            raise AuthError("MCP_TOKEN_CONFIG is required unless MCP_AUTH_DISABLED=true")
        authorization = next((value for key, value in headers.items() if key.lower() == "authorization"), "")
        context = authenticate_authorization_header(self.auth.records_for_request(), authorization)
        if context is None:
            raise AuthError("missing or invalid Bearer token")
        return context

    def local_context(self) -> OperatorContext:
        return local_operator_context(self.auth.default_kingdee_username)

    def initialize_result(self) -> dict[str, Any]:
        return {"protocolVersion": PROTOCOL_VERSION, "capabilities": {"tools": {"listChanged": False}}, "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION}}

    def list_tools(self, context: OperatorContext) -> list[dict[str, Any]]:
        if self.runtime:
            return catalog(self.runtime, context, self.tools)
        return [tool.as_mcp_tool() for tool in self.tools.values() if tool_allowed(tool.name, context.allowed_tools)]

    def dispatch(self, request: dict[str, Any], context: OperatorContext) -> dict[str, Any] | None:
        method = request.get("method")
        request_id = request.get("id")
        params = request.get("params") or {}

        if method == "notifications/initialized":
            return None
        if method == "initialize":
            return jsonrpc_result(request_id, self.initialize_result())
        if method == "ping":
            return jsonrpc_result(request_id, {})
        if method == "tools/list":
            return jsonrpc_result(request_id, {"tools": self.list_tools(context)})
        if method == "resources/list":
            return jsonrpc_result(request_id, {"resources": []})
        if method == "resources/templates/list":
            return jsonrpc_result(request_id, {"resourceTemplates": []})
        if method == "prompts/list":
            return jsonrpc_result(request_id, {"prompts": []})
        if method == "tools/call":
            name = str(params.get("name") or "").strip()
            arguments = params.get("arguments") or {}
            return jsonrpc_result(request_id, self.call_tool(name, arguments, context))
        if request_id is None:
            return None
        return jsonrpc_error(request_id, -32601, f"Method not found: {method}")

    def call_tool(self, name: str, arguments: dict[str, Any], context: OperatorContext) -> dict[str, Any]:
        metrics.mark("dispatch", 1)
        tool = self.tools.get(name)
        if self.runtime and tool and name != WHOAMI:
            try:
                tool, arguments, context = resolve(self.runtime, name, arguments, context)
            except AuthError:
                return withheld()
            except RouteError as exc:
                return tool_result({"ok": False, "error": {"type": str(exc)}})
            if audit := current_upstream_audit.get():
                audit.operator_context = context
        if tool is None:
            return tool_result({"ok": False, "error": {"type": "unknown_tool", "message": f"Unknown tool: {name}"}}, is_error=True)
        if not tool_allowed(name, context.allowed_tools):
            return tool_result({"ok": False, "error": {"type": "disallowed_tool", "message": f"Tool is not allowed for this token: {name}"}}, is_error=True)
        try:
            if name == "kingdee_generate_vouchers":
                from .voucher_preflight import validate
                validate(arguments)
            if name == "kingdee_workflow_terminate_unaudit":
                if not isinstance(arguments, dict) or type(arguments.get("dry_run", False)) is not bool:
                    raise ValueError("dry_run must be a boolean")
                for key in ("form_id", "bill_id", "instance_id", "instance_code", "opinion"):
                    if key in arguments and not (isinstance(arguments[key], str)
                                                 or (key == "bill_id" and type(arguments[key]) is int)):
                        raise ValueError(f"Invalid {key}")
            coerced = coerce_arguments(tool.input_schema, arguments)
            if name == "kingdee_query_bills":
                coerced.setdefault("field_keys","FID,FBillNo,FDate,FDocumentStatus")
                coerced.setdefault("order_string","FID DESC")
                try:
                    query_policy.normalize(coerced, arguments)
                except ValueError as exc:
                    metrics.mark("failure", "query_validation")
                    return tool_result({"ok": False, "error": {"type": "invalid_arguments", "message": str(exc)}}, is_error=True)
        except Exception as exc:
            return tool_result({"ok": False, "error": {"type": "invalid_arguments", "message": str(exc)}}, is_error=True)
        if name in {"kingdee_workflow_task", "kingdee_workflow_approve"}:
            if audit := current_upstream_audit.get():
                audit.task_ref = audit.fingerprint("workflow-task", coerced.get("task_id"))
        kind = dispatch.category(name, coerced, is_write(name, coerced))
        metrics.mark("kind", kind)
        with metrics.measure("tool_wait_ms"):
            acquired = self._fair.acquire(context.operator, kind, float(os.getenv("MCP_TOOL_QUEUE_TIMEOUT_SECONDS", "3") or "3"))
        if not acquired:
            metrics.mark("rejected","tool")
            if name in {"kingdee_workflow_terminate_unaudit", "kingdee_generate_vouchers"}:
                return tool_result({"success": False, "outcome": "not_executed", "retry_write": False,
                                    "error": {"type": "server_busy", "message": "服务繁忙，未执行，请勿自动重试"}})
            if kind == "write":
                return tool_result({"ok": False, "outcome": "not_executed", "retry_write": False,
                                    "error": {"type": "server_busy", "message": "Busy; no automatic write retry"}}, is_error=True)
            return tool_result({"ok": False, "error": {"type": "server_busy", "message": "Server is busy; retry later"}}, is_error=True)
        image_acquired = False
        try:
            if name == MATERIAL_IMAGE_TOOL_NAME:
                image_acquired = self._material_image_semaphore.acquire(
                    timeout=float(os.getenv("MCP_MATERIAL_IMAGE_QUEUE_TIMEOUT_SECONDS", "15") or "15")
                )
                if not image_acquired:
                    return tool_result(
                        {"ok": False, "error": {"type": "server_busy", "message": "Material image transfer is busy; retry later"}},
                        is_error=True,
                    )
            self.check_delivery(context)
            with metrics.measure("handler_ms"):
                async def run_handler(params, actor):
                    return await self._reads.call(name, params, actor, tool.handler)
                payload = self._runner.run(dispatch.execute(kind, run_handler, coerced, context), timeout=float(os.getenv("MCP_TOOL_CALL_TIMEOUT_SECONDS", "120") or "120"))
            self.check_delivery(context)
            if self.runtime and name == WHOAMI:
                choices = self.runtime.store.contexts(context.operator)
                payload = {**payload, "kingdee_bound": bool(choices), "data_centers": [
                    {"data_center": key, "name": self.runtime.centers[key].name,
                     "access": "write" if "write" in choice.allowed_tools else "read",
                     "default": key == context.center_id}
                    for key, choice in choices.items()]}
                self.check_delivery(context, choices)
                if audit := current_upstream_audit.get():
                    audit.center_snapshot = choices
            if self.runtime and name != WHOAMI and isinstance(payload, dict):
                payload = {**payload, "source": {"data_center": context.center_id,
                                                "name": self.runtime.centers[context.center_id].name}}
            return tool_result(payload)
        except AuthError:
            return withheld()
        except dispatch.GuardBusy:
            metrics.mark("rejected", "guard")
            return tool_result({"ok": False, "outcome": "not_executed", "retry_write": False,
                                "error": {"type": "server_busy", "message": "Write in progress. Do not replay."}}, is_error=True)
        except Exception as exc:
            metrics.mark("failure", metrics.classify(exc))
            if kind == "write":
                metrics.mark("check_write")
            try:
                self.check_delivery(context)
            except AuthError:
                return withheld()
            if name == "kingdee_generate_vouchers":
                return tool_result({"success": False, "outcome": "unknown", "retry_write": False,
                                    "error": {"type": "unverified", "message": "请核对收款单与凭证，禁止自动重试"}})
            if name == "kingdee_workflow_terminate_unaudit":
                return tool_result({"success": False, "outcome": "unknown", "retry_write": False,
                                    "error": {"type": "unverified", "message": "请回查单据和实例，禁止自动重试"}})
            flags = {"retry_write": False, "outcome_unknown": True} if kind == "write" else {}
            return tool_result({"ok": False, **flags, "error": {"type": type(exc).__name__, "message": str(exc)[:500]}}, is_error=True)
        finally:
            if image_acquired:
                self._material_image_semaphore.release()
            self._fair.release(context.operator, kind)

    def check_delivery(self, context, center_snapshot=None):
        if context and (not self.runtime or not context.center_id):
            context.check_grant()
        if self.runtime and context:
            if context.center_id:
                self.runtime.store.check(context)
            else:
                check_staff_access(context.operator)
            if center_snapshot is not None and self.runtime.store.contexts(context.operator) != center_snapshot:
                raise AuthError("center permissions changed")


def withheld():
    return tool_result({"ok": False, "retry_write": False, "outcome_unknown": True,
                        "error": {"type": "access_revoked", "message":
                                  "Access changed. Result withheld. Do not retry writes; verify their outcome separately."}},
                       is_error=True)


def coerce_arguments(schema: dict[str, Any], arguments: dict[str, Any] | None) -> dict[str, Any]:
    arguments = dict(arguments or {})
    properties = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    unknown = sorted(set(arguments).difference(properties))
    if unknown and schema.get("additionalProperties") is False:
        raise ValueError("unknown arguments: " + ", ".join(unknown))
    result: dict[str, Any] = {}
    for name, prop in properties.items():
        if name in arguments:
            value = arguments[name]
        elif "default" in prop:
            value = prop["default"]
        elif name in required:
            raise ValueError(f"missing required argument: {name}")
        else:
            continue
        result[name] = coerce_value(name, value, prop)
    return result


def coerce_value(name: str, value: Any, prop: dict[str, Any]) -> Any:
    expected = prop.get("type", "string")
    if expected == "integer":
        try:
            ivalue = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{name} must be an integer") from exc
        if "minimum" in prop and ivalue < int(prop["minimum"]):
            raise ValueError(f"{name} must be >= {prop['minimum']}")
        if "maximum" in prop and ivalue > int(prop["maximum"]):
            raise ValueError(f"{name} must be <= {prop['maximum']}")
        return ivalue
    if expected == "boolean":
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}
    if expected == "array":
        return value if isinstance(value, list) else [value]
    if expected == "object":
        if isinstance(value, dict):
            return value
        raise ValueError(f"{name} must be an object")
    svalue = str(value or "").strip()
    enum = prop.get("enum")
    if enum and svalue not in enum:
        raise ValueError(f"{name} must be one of: {', '.join(enum)}")
    return svalue


def tool_result(payload: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
    is_error = is_error or payload.get("success") is False or payload.get("ok") is False
    result = payload.get("Result")
    if isinstance(result, dict):
        status = result.get("ResponseStatus")
        if isinstance(status, dict) and status.get("IsSuccess") is False:
            is_error = True
    image_base64 = payload.get("image_base64")
    if not is_error and isinstance(image_base64, str) and image_base64:
        metadata = {key: value for key, value in payload.items() if key != "image_base64"}
        return {
            "content": [
                {"type": "text", "text": json.dumps(metadata, ensure_ascii=False, indent=2)},
                {
                    "type": "image",
                    "data": image_base64,
                    "mimeType": str(metadata.get("mime_type") or "image/png"),
                },
            ],
            "structuredContent": metadata,
            "isError": False,
        }
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}], "structuredContent": payload, "isError": is_error}


def jsonrpc_result(request_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def jsonrpc_error(request_id: Any, code: int, message: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"code": code, "message": message}
    if data:
        payload["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": payload}


_ROLE_PRECEDENCE = ("high", "all", "*", "ops", "write", "full-read", "read-all", "read", "core")
_MCP_METHODS = {"initialize", "ping", "tools/list", "tools/call", "resources/list",
                "resources/templates/list", "prompts/list", "notifications/initialized"}


def access_role(context: OperatorContext | None) -> str | None:
    if context is None:
        return None
    for role in _ROLE_PRECEDENCE:
        if role not in context.allowed_tools:
            continue
        if role in {"*", "all"}:
            return "all"
        if role in {"full-read", "read-all"}:
            return "full-read"
        if role in {"read", "core"}:
            return "read"
        return role
    return "custom" if context.allowed_tools else "none"


def access_request_metadata(body: bytes | None) -> tuple[str | None, str | None]:
    if not body:
        return None, None
    try:
        request = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, None
    if not isinstance(request, dict):
        return None, None
    method = request.get("method")
    if not isinstance(method, str) or method not in _MCP_METHODS:
        return "unknown_method", None
    params = request.get("params")
    if method != "tools/call" or not isinstance(params, dict):
        return method, "unknown_tool" if method == "tools/call" else None
    tool_name = str(params.get("name") or "").strip()
    return method, tool_name if tool_name in ALL_LIGHTWEIGHT_TOOL_NAMES or tool_name == WHOAMI else "unknown_tool"


def access_response_status(
    http_status: int,
    payload: dict[str, Any],
    mcp_method: str | None,
) -> tuple[str, str | None]:
    if http_status >= HTTPStatus.BAD_REQUEST:
        error_type = str(payload.get("error") or "http_error")
        return "error", error_type
    if "error" in payload:
        return "error", "jsonrpc_error"
    if mcp_method != "tools/call":
        return "success", None
    result = payload.get("result")
    if not isinstance(result, dict):
        return "success", None
    structured = result.get("structuredContent")
    error = structured.get("error") if isinstance(structured, dict) else None
    business_failure = isinstance(error, dict) and (
        structured.get("success") is False or structured.get("ok") is False
    )
    if not result.get("isError") and not business_failure:
        return "success", None
    error_type = str(error.get("type") or "tool_error") if isinstance(error, dict) else "kingdee_business_error"
    return "error", error_type


def process_http_request(app: KingdeeLiteApplication, *, method: str, path: str, headers: dict[str, str] | None = None, body: bytes | None = None) -> tuple[int, dict[str, Any]]:
    headers = {str(k): str(v) for k, v in (headers or {}).items()}
    if method == "GET" and path == "/healthz":
        if ha_store.enabled():
            try:
                with ha_store.connect() as db:
                    mwe_state_ready = db.execute("""SELECT s.enabled, s.last_ok IS NOT NULL, NOT pg_is_in_recovery(),
                           (SELECT version FROM schema_info WHERE id=1) FROM staff_sync.schedule s WHERE s.id=1""").fetchone()
                    if not mwe_state_ready or not all(mwe_state_ready[1:3]) or mwe_state_ready[3] != 2 or (
                            os.environ["MWE_PG_SCHEMA"] == "mcp_live" and not mwe_state_ready[0]):
                        return HTTPStatus.SERVICE_UNAVAILABLE, {"ok":False}
            except Exception:
                return HTTPStatus.SERVICE_UNAVAILABLE, {"ok":False}
        return HTTPStatus.OK, {"ok": True, "server": SERVER_NAME, "version": SERVER_VERSION, "auth": app.auth.summary()}
    if app.binding and method == "GET" and path in {"/.well-known/oauth-authorization-server/mcp",
            "/mcp/.well-known/openid-configuration", "/mcp/.well-known/oauth-authorization-server"}:
        return HTTPStatus.OK, app.binding.metadata()
    if app.oauth and method == "GET" and path in {"/.well-known/oauth-protected-resource", app.oauth.metadata_path, "/mcp/resource-metadata", "/mcp/.well-known/oauth-protected-resource"}:
        return HTTPStatus.OK, app.oauth.metadata()
    if path != app.transport_config.path:
        return HTTPStatus.NOT_FOUND, {"error": "not_found"}
    if method == "OPTIONS":
        return HTTPStatus.NO_CONTENT, {}
    try:
        context = app.context_from_headers(headers)
    except AuthError as exc:
        return HTTPStatus.UNAUTHORIZED, {"error": "missing_or_invalid_bearer", "message": str(exc)}
    if audit := current_upstream_audit.get():
        audit.operator_context = context
    if app.oauth and method == "GET":
        return HTTPStatus.METHOD_NOT_ALLOWED, {"error": "post_required"}
    if method == "GET":
        return HTTPStatus.OK, {"ok": True, **app.initialize_result(), "auth": {"operator": context.operator, "kingdee_username": context.kingdee_username}}
    if method != "POST":
        return HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method_not_allowed"}
    try:
        request = json.loads((body or b"").decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return HTTPStatus.BAD_REQUEST, {"error": "invalid_json"}
    if not isinstance(request, dict):
        return HTTPStatus.BAD_REQUEST, {"error": "invalid_jsonrpc"}
    try:
        response = app.dispatch(request, context)
    except AuthError:
        return HTTPStatus.FORBIDDEN, {"error": "access_revoked"}
    if response is None:
        return HTTPStatus.ACCEPTED, {"ok": True}
    return HTTPStatus.OK, response


def _build_http_handler(app: KingdeeLiteApplication) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "KingdeeMCPLite/1.0"
        cors_allow_headers = "Authorization, Content-Type, Accept, X-Request-ID, CF-Access-Client-Id, CF-Access-Client-Secret, Mcp-Session-Id, mcp-session-id"
        cors_allow_methods = "GET, POST, OPTIONS"
        timeout = 30

        def address_string(self) -> str:
            return self.client_address[0] if isinstance(self.client_address, tuple) else "unix"

        def _source(self) -> dict[str, str | None]:
            if not isinstance(self.server, CloudflareOriginServer):
                return {"peer_ip": self.address_string(), "client_ip": self.address_string(),
                        "source": "direct"}
            values = self.headers.get_all("X-Real-IP" if app.binding else "CF-Connecting-IP") or []
            client_ip = None
            if len(values) == 1 and "%" not in values[0]:
                try:
                    client_ip = str(ipaddress.ip_address(values[0]))
                except ValueError:
                    pass
            return {"peer_ip": None, "client_ip": client_ip, "source": "edge_unix" if app.binding else "cloudflare_unix"}

        def _cors_origin(self) -> str | None:
            origin = self.headers.get("Origin")
            if not origin:
                return None
            allowed = app.transport_config.cors_allow_origins
            if not allowed:
                return None
            if "*" in allowed:
                return "*"
            return origin if origin in allowed else None

        def _send_cors_headers(self) -> None:
            allow_origin = self._cors_origin()
            if not allow_origin:
                return
            self.send_header("Access-Control-Allow-Origin", allow_origin)
            if allow_origin != "*":
                self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers", self.cors_allow_headers)
            self.send_header("Access-Control-Allow-Methods", self.cors_allow_methods)
            self.send_header("Access-Control-Max-Age", "300")
            self.send_header("Access-Control-Expose-Headers", "X-Request-ID")

        def _send_json(self, status: int, payload: dict[str, Any], request_id: str, *,
                       context=None, center_snapshot=None) -> tuple[int, bool]:
            body = b"" if status == HTTPStatus.NO_CONTENT else json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if context is not None:
                app.check_delivery(context, center_snapshot)
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("X-Request-ID", request_id)
                self.send_header("Cache-Control", "no-store")
                if app.oauth and status == HTTPStatus.UNAUTHORIZED:
                    meta = (app.oauth.resource + "/resource-metadata"
                            if app.binding and not app.binding.clients else app.oauth.metadata_url)
                    self.send_header("WWW-Authenticate", f'Bearer resource_metadata="{meta}"')
                self._send_cors_headers()
                self.end_headers()
                if body:
                    self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
                return len(body), False
            return len(body), True

        def _handle_json_request(self, method: str, body: bytes | None = None) -> None:
            started = time.monotonic()
            headers = {key: value for key, value in self.headers.items()}
            request_id = uuid.uuid4().hex
            mcp_method, tool_name = access_request_metadata(body)
            audit = app.access_logger.upstream_audit(request_id)
            audit_token = current_upstream_audit.set(audit)
            perf = {}
            perf_token = metrics.current.set(perf)
            scope_token = query_policy.scope.set(query_policy.request_scope(headers))
            error_type: str | None = None
            try:
                http_status, payload = process_http_request(
                    app,
                    method=method,
                    path=self.path,
                    headers=headers,
                    body=body,
                )
                status, error_type = access_response_status(http_status, payload, mcp_method)
            except Exception as exc:
                http_status = HTTPStatus.INTERNAL_SERVER_ERROR
                payload = {"error": "internal_error"}
                status = "error"
                error_type = type(exc).__name__
                print(
                    json.dumps(
                        {
                            "event": "mcp_internal_error",
                            "request_id": request_id,
                            "error_type": error_type,
                        },
                        ensure_ascii=False,
                    ),
                    file=sys.stderr,
                    flush=True,
                )
            finally:
                current_upstream_audit.reset(audit_token)
                query_policy.scope.reset(scope_token)
                metrics.current.reset(perf_token)

            context = audit.operator_context
            try:
                response_bytes, delivered = self._send_json(http_status, payload, request_id,
                    context=context if app.runtime and http_status == HTTPStatus.OK else None,
                    center_snapshot=audit.center_snapshot)
            except (AuthError, sqlite3.Error):
                status, error_type = "error", "access_revoked"
                if mcp_method == "tools/call":
                    payload = jsonrpc_result(payload.get("id"), withheld())
                else:
                    http_status, payload = HTTPStatus.FORBIDDEN, {"error": "access_revoked"}
                response_bytes, delivered = self._send_json(http_status, payload, request_id)
            if not delivered:
                status = "client_disconnected"
                error_type = "connection_closed"
            if perf.get("kind") == "write":
                result = payload.get("result") if isinstance(payload, dict) else None
                content = result.get("structuredContent") if isinstance(result, dict) else None
                if (isinstance(content, dict) and (content.get("outcome_unknown") or content.get("outcome") == "unknown")) or (
                    status == "client_disconnected" or error_type == "access_revoked"):
                    perf["check_write"] = 1
            if tool_name is not None or status != "success":
                app.access_logger.write(
                    {
                        "request_id": request_id,
                        **self._source(),
                        "user": context.operator if context else None,
                        "kingdee_username": context.kingdee_username if context else None,
                        "role": access_role(context),
                        "data_center": context.center_id if context else None,
                        "binding_version": context.binding_version if context else None,
                        **(references(audit.key, context.grant.client, context.grant.family)
                           if context and context.grant else {}),
                        "tool_name": tool_name,
                        "mcp_method": mcp_method,
                        "duration_ms": round((time.monotonic() - started) * 1000, 3),
                        "response_bytes": response_bytes,
                        "status": status,
                        "http_status": int(http_status),
                        "error_type": error_type,
                        "task_ref": audit.task_ref,
                        "upstream": [dict(event) for event in audit.events],
                        "perf": dict(perf),
                        "upstream_truncated": audit.total > len(audit.events),
                    }
                )

        def _binding_response(self, method, body=b""):
            started = time.monotonic()
            request_id = uuid.uuid4().hex
            audit = BindingAudit(app.access_logger.config.audit_key)
            status, sid, payload = app.binding.handle(method, self.path, self.headers, body, audit)
            # Persist the business outcome even if the browser disconnects after commit.
            app.access_logger.write({
                **audit.event(), **self._source(), "request_id": request_id,
                "data_center": audit.center_id,
                "step": "submit" if method == "POST" else
                        "callback" if self.path.partition("?")[0] == CALLBACK else "start",
                "http_status": int(status),
                "duration_ms": round((time.monotonic() - started) * 1000, 3),
            })
            self.send_response(status)
            self.send_header("X-Request-ID", request_id)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer" if status == 303 else "same-origin")
            # Chromium also checks the destination of a redirect after a form POST.
            extra = audit.redirect or ("" if self.path.partition("?")[0] == ACCOUNT else REDIRECT)
            self.send_header("Content-Security-Policy", f"default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; form-action 'self' {extra}; base-uri 'none'")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Set-Cookie", f"{COOKIE}={sid}; Path=/; Max-Age={300 if sid else 0}; Secure; HttpOnly; SameSite=Lax")
            if status == 303:
                self.send_header("Location", payload)
                payload = ""
            output = payload.encode()
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(output)))
            self.end_headers()
            self.wfile.write(output)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/__kingdee_ha_ready":
                # The trusted edge transports Unix-socket requests. Never expose
                # local process details over that channel or the public proxy.
                host = self.headers.get("Host", "")
                local = (self.connection.family in (socket.AF_INET, socket.AF_INET6)
                         and self.client_address[0] == "127.0.0.1"
                         and host == f"127.0.0.1:{self.server.server_port}")
                status, payload = app.ha_readiness() if local else (HTTPStatus.NOT_FOUND, {"ok": False})
                self._send_json(status, payload, uuid.uuid4().hex)
                return
            if app.binding and self.path.partition("?")[0] in {ACCOUNT, BASE, CALLBACK, AUTHORIZE}:
                return self._binding_response("GET")
            self._handle_json_request("GET")

        def _oauth_post(self, body):
            rid = uuid.uuid4().hex
            flow = app.binding
            content = self.headers.get_content_type()
            source = self._source()
            audit = BindingAudit(app.access_logger.config.audit_key)
            status, data = 400, {"error": "invalid_request"}
            try:
                if self.path == REGISTER and content == "application/json":
                    flow.limit("register-total", 120, window=60)
                    flow.limit("register:" + str(source["client_ip"]), 30, window=60)
                    status, data = flow.clients.register(body, audit)
                elif self.path == REVOKE and content == "application/x-www-form-urlencoded":
                    q = fields(body.decode())
                    flow.revoke(q["client_id"], q["token"], audit)
                    status, data = 200, {}
                elif self.path == TOKEN and content == "application/x-www-form-urlencoded":
                    status, data = flow.exchange(body, audit)
            except Rejected:
                status, data = 429, {"error": "temporarily_unavailable"}
            except (KeyError, TypeError, ValueError):
                pass
            except Exception:
                status, data = 503, {"error": "temporarily_unavailable"}
            app.access_logger.write({"event": "kingdee_oauth", "request_id": rid, **source,
                **audit.refs, **({"flow_id":audit.flow_id} if audit.refs.get("oauth_reason") in
                                {"issued", "exchange_failed"} else {}),
                "step": self.path.rsplit("/", 1)[1], "http_status": status,
                "status": "success" if status < 300 else "error", "error_type": data.get("error")})
            return self._send_json(status, data, rid)

        def do_POST(self) -> None:  # noqa: N802
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
                if length < 0:
                    raise ValueError
                if app.binding and length > (4096 if self.path.startswith((BASE, ACCOUNT)) else 32768 if self.path in (TOKEN, REGISTER, REVOKE) else 1048576):
                    self.send_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                    return
            except ValueError:
                self.send_error(HTTPStatus.BAD_REQUEST)
                return
            try:
                body = self.rfile.read(length)
            except TimeoutError:
                self.send_error(HTTPStatus.REQUEST_TIMEOUT)
                return
            except ConnectionError:
                self.send_error(HTTPStatus.BAD_REQUEST)
                return
            if len(body) != length:
                self.send_error(HTTPStatus.BAD_REQUEST)
                return
            if app.binding and self.path.partition("?")[0] in {BASE, ACCOUNT}:
                return self._binding_response("POST", body)
            if app.binding and (self.path == TOKEN or (app.binding.clients and self.path == REGISTER)
                                or ((app.binding.clients or app.binding.fixed) and self.path == REVOKE)):
                return self._oauth_post(body)
            self._handle_json_request("POST", body)

        def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
            request_id = uuid.uuid4().hex
            if not hasattr(self, "headers"):
                self.headers = self.MessageClass()
            if not hasattr(self, "requestline"):
                self.requestline = ""
            self.close_connection = True
            size, delivered = self._send_json(code, {"error": "http_rejected"}, request_id)
            app.access_logger.write({
                "request_id": request_id, **self._source(), "user": None, "kingdee_username": None,
                "role": None, "tool_name": None, "mcp_method": None, "duration_ms": None,
                "response_bytes": size, "status": "error" if delivered else "client_disconnected",
                "http_status": int(code),
                "error_type": "request_timeout" if code == HTTPStatus.REQUEST_TIMEOUT else "http_rejected",
            })

        def do_OPTIONS(self) -> None:  # noqa: N802
            self._handle_json_request("OPTIONS")

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
            return

    return Handler


def create_http_server(host: str, port: int, app: KingdeeLiteApplication | None = None) -> ThreadingHTTPServer:
    application = app or KingdeeLiteApplication()
    return KingdeeThreadingHTTPServer((host, port), _build_http_handler(application))


def run_http_server(host: str, port: int, app: KingdeeLiteApplication | None = None) -> int:
    application = app or KingdeeLiteApplication()
    server = create_http_server(host, port, application)
    socket_path = os.getenv("MCP_EDGE_SOCKET") or os.getenv("MCP_CLOUDFLARE_SOCKET", "")
    origin = None
    origin_thread = None
    try:
        if socket_path:
            origin = CloudflareOriginServer(socket_path, _build_http_handler(application))
            origin_thread = threading.Thread(target=origin.serve_forever, daemon=True)
            origin_thread.start()
        print(json.dumps({"server": SERVER_NAME, "mode": "http", "host": host, "port": port,
                          "cloudflare_socket": bool(origin), "path": application.transport_config.path,
                          "auth": application.auth.summary()}, ensure_ascii=False), flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if origin is not None and origin_thread is not None:
            origin.shutdown()
            origin.server_close()
            Path(socket_path).unlink(missing_ok=True)
        server.server_close()
        application.close()
    return 0


def _read_stdio_message(stream: Any) -> dict[str, Any] | None:
    headers: dict[str, str] = {}
    while True:
        line = stream.readline()
        if not line:
            return None
        if line in (b"\r\n", b"\n"):
            break
        key, _, value = line.decode("utf-8").partition(":")
        headers[key.strip().lower()] = value.strip()
    content_length = int(headers.get("content-length", "0") or "0")
    if content_length <= 0:
        return None
    body = stream.read(content_length)
    return json.loads(body.decode("utf-8")) if body else None


def _write_stdio_message(stream: Any, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    stream.write(f"Content-Length: {len(body)}\r\nContent-Type: application/json\r\n\r\n".encode("ascii"))
    stream.write(body)
    stream.flush()


def run_stdio_server(app: KingdeeLiteApplication | None = None) -> int:
    application = app or KingdeeLiteApplication()
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    try:
        context = application.local_context()
        while True:
            message = _read_stdio_message(stdin)
            if message is None:
                return 0
            response = application.dispatch(message, context)
            if response is not None:
                _write_stdio_message(stdout, response)
    finally:
        application.close()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Kingdee MCP lightweight gateway")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--check", action="store_true", help="check local Kingdee login with KINGDEE_USERNAME")
    return parser


def run_check() -> int:
    app = KingdeeLiteApplication()
    try:
        context = app.local_context()
        app._runner.run(app.client.ensure_session(context), timeout=35)
        print(json.dumps({"ok": True, "server": SERVER_NAME, "kingdee_username": context.kingdee_username}, ensure_ascii=False))
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {str(exc)}"}, ensure_ascii=False), file=sys.stderr)
        return 1
    finally:
        app.close()


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.check:
        return run_check()
    transport = load_transport_config()
    if transport.transport == "stdio":
        return run_stdio_server()
    if transport.transport in {"streamable-http", "sse"}:
        return run_http_server(args.host or transport.host, args.port or transport.port)
    raise SystemExit(f"unsupported MCP_TRANSPORT: {transport.transport}")
