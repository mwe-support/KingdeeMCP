from __future__ import annotations

import json
import http.client
import os
import re
import socket
import threading
import time
import urllib.request
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from kingdee_mcp.access_log import (
    AccessLogConfig,
    JsonAccessLogger,
    load_access_log_config,
)
from kingdee_mcp.kingdee_client import KingdeeWebAPIClient
from kingdee_mcp.light_tools import build_core_read_tools
from kingdee_mcp.mcp_lite import (
    CloudflareOriginServer, _build_http_handler, access_response_status, create_http_server,
)
from tests.test_lightweight_mcp import make_app, service_config, write_token_config


def test_structured_access_log_records_tool_call_and_request_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log_path = tmp_path / "logs" / "access.jsonl"
    monkeypatch.setenv("MCP_ACCESS_LOG_PATH", str(log_path))
    monkeypatch.setenv("MCP_ACCESS_LOG_RETENTION_DAYS", "30")
    app, _fake, token = make_app(tmp_path)
    server = create_http_server("127.0.0.1", 0, app)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    response_body = b""
    try:
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_address[1]}/mcp",
            data=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "kingdee_smoke_test",
                        "arguments": {"run_query": False},
                    },
                }
            ).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "X-Request-ID": token,
                "CF-Connecting-IP": "203.0.113.99",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            response_body = response.read()
            request_id = response.headers["X-Request-ID"]
            assert re.fullmatch(r"[0-9a-f]{32}", request_id)
    finally:
        server.shutdown()
        server.server_close()
        app.close()

    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    event = json.loads(lines[0])
    assert event["event"] == "mcp_access"
    assert event["request_id"] == request_id
    assert event["peer_ip"] == event["client_ip"] == "127.0.0.1"
    assert event["source"] == "direct"
    assert "203.0.113.99" not in lines[0]
    assert event["user"] == "alice"
    assert event["kingdee_username"] == "kingdee-alice"
    assert event["role"] == "read"
    assert event["tool_name"] == "kingdee_smoke_test"
    assert event["mcp_method"] == "tools/call"
    assert event["duration_ms"] >= 0
    assert event["response_bytes"] == len(response_body)
    assert event["status"] == "success"
    assert event["http_status"] == 200
    assert event["error_type"] is None
    assert event["perf"]["kind"] == "read"
    assert all(event["perf"][stage] >= 0 for stage in ("tool_wait_ms", "handler_ms"))
    assert "valid-token" not in lines[0]
    assert "Authorization" not in lines[0]


def test_unknown_write_outcome_is_not_logged_as_success():
    result = {"result": {"isError": False, "structuredContent": {
        "success": False, "outcome": "unknown", "retry_write": False,
        "error": {"type": "unverified", "message": "synthetic"},
    }}}
    assert access_response_status(200, result, "tools/call") == ("error", "unverified")


def test_invalid_request_id_is_replaced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log_path = tmp_path / "access.jsonl"
    monkeypatch.setenv("MCP_ACCESS_LOG_PATH", str(log_path))
    app, _fake, token = make_app(tmp_path)
    server = create_http_server("127.0.0.1", 0, app)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_address[1]}/mcp",
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8"),
            headers={"Authorization": f"Bearer {token}", "X-Request-ID": "invalid id!"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            request_id = response.headers["X-Request-ID"]
            response.read()
        assert request_id != "invalid id!"
        assert re.fullmatch(r"[0-9a-f]{32}", request_id)
    finally:
        server.shutdown()
        server.server_close()
        app.close()
    assert not log_path.exists()


def test_access_log_prunes_files_older_than_retention(tmp_path: Path) -> None:
    log_path = tmp_path / "access.jsonl"
    expired = tmp_path / "access.jsonl.2026-01-01"
    expired.write_text("{}\n", encoding="utf-8")
    old = time.time() - 31 * 86400
    os.utime(expired, (old, old))

    logger = JsonAccessLogger(AccessLogConfig(str(log_path), retention_days=30))
    logger.close()
    assert not expired.exists()


def test_access_log_retention_cannot_exceed_30_days(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MCP_ACCESS_LOG_PATH", "/tmp/access.jsonl")
    monkeypatch.setenv("MCP_ACCESS_LOG_RETENTION_DAYS", "31")
    with pytest.raises(ValueError, match="between 1 and 30"):
        load_access_log_config()


@pytest.mark.skipif(os.name != "posix", reason="production Unix socket on Linux")
def test_cloudflare_socket_only_accepts_one_valid_client_ip(tmp_path, monkeypatch):
    log_path = tmp_path / "access.jsonl"
    monkeypatch.setenv("MCP_ACCESS_LOG_PATH", str(log_path))
    app, _, _ = make_app(tmp_path)
    tmp_path.chmod(0o700)
    socket_path = str(tmp_path / "http.sock")
    server = CloudflareOriginServer(socket_path, _build_http_handler(app))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert (os.stat(socket_path).st_mode & 0o777) == 0o600
        for headers in (
            b"CF-Connecting-IP: 2001:db8::1\r\n",
            b"CF-Connecting-IP: 203.0.113.1\r\nCF-Connecting-IP: 203.0.113.2\r\n",
            b"CF-Connecting-IP: 203.0.113.1, 203.0.113.2\r\n",
            b"X-Forwarded-For: 203.0.113.1\r\n",
        ):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(5)
                connection.connect(socket_path)
                connection.sendall(b"POST /mcp HTTP/1.0\r\nHost: localhost\r\n" + headers + b"\r\n")
                with connection.makefile("rb") as response:
                    assert b"401 Unauthorized" in response.readline()
                    response.read()
    finally:
        server.shutdown()
        server.server_close()
        app.close()
    events = [json.loads(line) for line in log_path.read_text().splitlines()]
    assert [event["client_ip"] for event in events] == ["2001:db8::1", None, None, None]
    assert all(event["source"] == "cloudflare_unix" and event["peer_ip"] is None for event in events)


def test_write_audit_records_redacted_upstream_attempts_and_errors(tmp_path, monkeypatch):
    log_path = tmp_path / "access.jsonl"
    monkeypatch.setenv("MCP_ACCESS_LOG_PATH", str(log_path))
    (tmp_path / "audit-key").write_text("01" * 32, encoding="ascii")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    app, _, token = make_app(tmp_path, allowed_tools=["write"])
    client = KingdeeWebAPIClient(service_config())
    client.cookie_header = AsyncMock(return_value="private-session-cookie")
    app.tools = build_core_read_tools(client)
    attempts = []
    real_client = httpx.AsyncClient

    def upstream(request):
        attempts.append(request.headers["X-Request-ID"])
        if len(attempts) == 2:
            raise httpx.ReadTimeout("private-upstream-error", request=request)
        return httpx.Response(200, json={"Result": {"Id": 123456, "ResponseStatus": {"IsSuccess": True}}})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: real_client(transport=httpx.MockTransport(upstream)))
    server = create_http_server("127.0.0.1", 0, app)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    params = {"name": "kingdee_save_bill", "arguments": {
        "form_id": "BD_Test", "model": {"FID": 123456, "FNumber": "BILL-SECRET", "Name": "private-model-text"},
    }}
    try:
        def post(auth, call_params):
            with closing(http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)) as connection:
                body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call_params})
                connection.request("POST", "/mcp", body, {"Authorization": f"Bearer {auth}"})
                response = connection.getresponse()
                return response.status, response.getheader("X-Request-ID"), json.loads(response.read())

        assert post("private-invalid-bearer", params)[0] == 401
        write_token_config(tmp_path / "tokens.json", allowed_tools=["read"])
        assert post(token, params)[2]["result"]["isError"]
        write_token_config(tmp_path / "tokens.json", allowed_tools=["write"])
        assert post(token, {"name": "private-malicious-tool"})[2]["result"]["isError"]
        _, request_id, response = post(token, params)
        assert not response["result"]["isError"]
        assert post(token, params)[2]["result"]["isError"]
    finally:
        server.shutdown()
        server.server_close()
        app.close()
    logged = log_path.read_text()
    rejected, denied, unknown, saved, timed_out = map(json.loads, logged.splitlines())
    assert rejected["http_status"] == 401 and rejected["upstream"] == []
    assert denied["error_type"] == "disallowed_tool" and denied["upstream"] == []
    assert unknown["tool_name"] == "unknown_tool" and unknown["upstream"] == []
    assert saved["request_id"] == request_id and saved["status"] == "success"
    assert timed_out["error_type"] == "ReadTimeout" and timed_out["status"] == "error"
    assert [saved["upstream"][0]["request_id"], timed_out["upstream"][0]["request_id"]] == attempts
    assert saved["upstream"][0]["action"] == "save"
    assert saved["upstream"][0]["business_success"] is True
    assert saved["upstream"][0]["http_status"] == 200
    assert saved["upstream"][0]["form_ref"]
    assert saved["upstream"][0]["bill_refs"] == timed_out["upstream"][0]["bill_refs"]
    assert saved["upstream"][0]["result_bill_refs"] == saved["upstream"][0]["bill_refs"]["id"]
    for sensitive in (token, "private-", "BD_Test", "123456", "BILL-SECRET"):
        assert sensitive not in logged
