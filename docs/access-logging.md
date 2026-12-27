# Structured Access Logging

> Legacy Bearer reference. For OAuth deployments, see [deployment.md](deployment.md) and [oauth-gateway.md](oauth-gateway.md).

Tool-call events also include sparse `perf` fields such as `kind`, `tool_wait_ms`,
`api_wait_ms`, `auth_ms`, `pg_wait_ms`, `upstream_headers_ms`, and `handler_ms`.
`joined_read` and `metadata_hit` indicate upstream work avoided.
`check_write` flags a write that may require manual reconciliation, not permission to retry.
These fields contain stage timings and categories, not authentication headers or request bodies.

KingdeeMCP writes one UTF-8 JSON object for every tool call and every failed or
disconnected HTTP/MCP request. Successful health checks, initialization,
`ping`, `tools/list`, and GET connection probes are excluded to avoid
high-volume transport noise. The access log is separate from systemd journal
output so it can be filtered, archived, and removed without changing global journald retention.

## Production Configuration

```text
MCP_ACCESS_LOG_PATH=/var/log/kingdee-mcp/access.jsonl
MCP_ACCESS_LOG_RETENTION_DAYS=30
```

The systemd unit uses `LogsDirectory=kingdee-mcp` to create the log directory.
An empty `MCP_ACCESS_LOG_PATH` disables file access logging. Retention must be
between 1 and 30 days; values above 30 make service configuration validation
fail instead of silently retaining data longer than intended.

Logs rotate daily at 00:00 UTC. Archived files older than the configured
retention are deleted during startup and rollover.

## Event Schema

```json
{
  "timestamp": "2026-08-13T08:00:00.000Z",
  "event": "mcp_access",
  "request_id": "0123456789abcdef0123456789abcdef",
  "source": "cloudflare_unix",
  "peer_ip": null,
  "client_ip": "203.0.113.25",
  "user": "alice",
  "kingdee_username": "alice",
  "role": "read",
  "tool_name": "kingdee_query_inventory",
  "mcp_method": "tools/call",
  "duration_ms": 182.417,
  "response_bytes": 946,
  "status": "success",
  "http_status": 200,
  "error_type": null,
  "task_ref": null,
  "upstream": [
    {
      "action": "query",
      "request_id": "0123456789abcdef0123456789abcdef.1",
      "http_status": 200
    }
  ],
  "upstream_truncated": false
}
```

- `user`: MCP token mapping's `operator`.
- `kingdee_username`: Kingdee identity used by `LoginByAppSecret`.
- `role`: normalized permission profile such as `read`, `full-read`,
  `write`, `ops`, `high`, `all`, or `custom`.
- `tool_name`: populated for normal `tools/call`; it may be null on
  malformed, authentication, transport, or other non-tool failures.
- `status`: `success`, `error`, or `client_disconnected`.
- `error_type`: protocol/tool error category without sensitive payload data.
- `request_id`: a server-generated 32-character hexadecimal ID returned in
  the response's `X-Request-ID`.
- `source`, `peer_ip`, `client_ip`: direct TCP requests record the socket peer
  as both IP fields. The protected Cloudflare Unix socket has no peer IP and
  accepts a single valid `CF-Connecting-IP` as the client IP.
- `upstream`: bounded WebAPI attempts with their correlation IDs and available
  HTTP status. When configured, the logger adds keyed fingerprints for relevant
  business identifiers and `task_ref` for a workflow task. See
  [the audit configuration](configuration.md#structured-access-logging) for correlation
  and rollout details.

The log deliberately excludes Authorization headers, Bearer tokens, AppSecret,
cookies, Kingdee session ids, tool arguments, and full business responses.

## Operations

Follow new tool calls:

```bash
tail -F /var/log/kingdee-mcp/access.jsonl
```

Show failed requests:

```bash
jq -c 'select(.status != "success")' /var/log/kingdee-mcp/access.jsonl
```

Aggregate failures by user and tool:

```bash
jq -r 'select(.status != "success") | [.user, .tool_name, .error_type] | @tsv' \
  /var/log/kingdee-mcp/access.jsonl | sort | uniq -c | sort -nr
```

Find one request across client and server logs:

```bash
jq -c 'select(.request_id == "0123456789abcdef0123456789abcdef")' \
  /var/log/kingdee-mcp/access.jsonl
```

The regular systemd journal remains the place for startup failures and
unexpected internal exceptions:

```bash
journalctl -u kingdee-mcp.service --since "1 hour ago" --no-pager
```
