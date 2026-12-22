# KingdeeMCP development

Follow [AGENTS.md](AGENTS.md). For OAuth deployment see [docs/deployment.md](docs/deployment.md).
The legacy Bearer deployment and historical guidance are archived in the kingdee-bearer branch.

## Safety Rules

- Never print real `.env`, AppSecret, Bearer token plaintext, Cloudflare Access secret, or Kingdee session cookies.
- Do not bind production MCP directly to `0.0.0.0`.
- Do not add new production dependencies on Starlette, uvicorn, or Pydantic without explicit approval.
