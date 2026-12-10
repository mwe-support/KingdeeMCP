#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="${REPO_DIR:-/public/KingdeeMCP}"
SERVICE_NAME="${SERVICE_NAME:-kingdee-mcp.service}"
UNIT_SRC="$REPO_DIR/deploy/systemd/$SERVICE_NAME"
UNIT_DST="/etc/systemd/system/$SERVICE_NAME"

if [[ $EUID -ne 0 ]]; then
  echo "error: run as root" >&2
  exit 1
fi

umask 077
if [[ -L "$REPO_DIR/.env" || -L "$REPO_DIR/secrets" || -L "$REPO_DIR/secrets/tokens.json" ]]; then
  echo "error: .env, secrets and tokens.json must not be symlinks" >&2
  exit 1
fi
if [[ ! -f "$REPO_DIR/.env" ]]; then
  install -o root -g root -m 0600 "$REPO_DIR/.env.example" "$REPO_DIR/.env"
  echo "created $REPO_DIR/.env; fill it before starting the service"
fi
chown root:root "$REPO_DIR/.env"
chmod 0600 "$REPO_DIR/.env"

if ! getent passwd kingdee-mcp >/dev/null; then
  useradd --system --user-group --no-create-home --shell /usr/sbin/nologin kingdee-mcp
fi
install -d -o root -g kingdee-mcp -m 0710 "$REPO_DIR/secrets"
if [[ ! -f "$REPO_DIR/secrets/tokens.json" ]]; then
  printf '{\n  "tokens": {}\n}\n' > "$REPO_DIR/secrets/tokens.json"
fi
chown root:kingdee-mcp "$REPO_DIR/secrets/tokens.json"
chmod 0640 "$REPO_DIR/secrets/tokens.json"
find "$REPO_DIR" -maxdepth 1 -type f -name '.env.*' ! -name '.env.example' \
  -exec chown root:root {} + -exec chmod 0600 {} +
find "$REPO_DIR/secrets" -maxdepth 1 -type f ! -name tokens.json \
  -exec chown root:root {} + -exec chmod 0600 {} +

install -d -o root -g root -m 0700 /etc/kingdee-mcp
if [[ ! -f /etc/kingdee-mcp/audit-key ]]; then
  python3 -c 'import secrets; print(secrets.token_hex(32))' > /etc/kingdee-mcp/audit-key
fi
chown root:root /etc/kingdee-mcp/audit-key
chmod 0600 /etc/kingdee-mcp/audit-key
install -d -o kingdee-mcp -g kingdee-mcp -m 0700 /var/lib/kingdee-mcp-origin

install -m 0644 "$UNIT_SRC" "$UNIT_DST"
systemctl daemon-reload

echo "installed $UNIT_DST"
echo "next: edit $REPO_DIR/.env; keep MCP_HOST=127.0.0.1 and MCP_PORT=8199"
echo "token: generate read-only tokens with $REPO_DIR/scripts/generate_token.sh --operator <name> --kingdee-username <kingdee_user>"
echo "token reload: kingdee-mcp.service hot-reloads $REPO_DIR/secrets/tokens.json; restart is not required after token changes"
echo "docs: see $REPO_DIR/docs/configuration.md"
echo "start: systemctl start $SERVICE_NAME"
echo "enable: systemctl enable $SERVICE_NAME"
