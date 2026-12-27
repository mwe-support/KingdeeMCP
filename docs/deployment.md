# OAuth 网关部署与升级

适用于 `main` / `kingdee-oauth`。按 Linux + systemd + Nginx 单实例部署。下文使用示例域名，**仅在管理员控制的配置目录填写真实值**。旧版安装脚本和根目录 .env.example 不用于此模式。请从 [旧版分支](https://github.com/mwe-support/KingdeeMCP/tree/kingdee-bearer) 查阅静态 Bearer 方案。

已迁移共享 PostgreSQL 状态的 HA 双节点部署见 [HA 发版与防覆盖校验](ha-release.md)，不执行本页的首次安装。

## 1. 身份与路由

- 准备 HTTPS 站点，例如 `https://erp.example.com`。网关的 /mcp 与金蝶 /k3cloud/ 须同源。授权目标取自管理员站点策略，不读取请求 Host。避免路径、尾部斜杠或大小写差异。
- Casdoor 预注册公共客户端，启用授权码、S256 PKCE、refresh_token 和轮换；令牌端点认证方式 none，签名 RS256。回调精确登记 `https://erp.example.com/mcp/bind/callback`。客户端 DCR 是网关能力，不要在 Casdoor 开放任意回调。配置企业身份提供商和组织准入，禁止公开注册。
- 签发者必须与 issuer 完全一致，JWKS 路径为 /.well-known/jwks。验证 sub、owner、azp、tokenType、过期时间、受众等；aud 为 `https://erp.example.com/mcp`。使用提供 resource 参数的授权流。原固定客户端仍使用 http://127.0.0.1:18321/callback；保留其既有注册和应用 ID。
- 为各金蝶数据中心设置独立第三方应用及指定登录用户。绑定时分别调用 ValidateUser 和 LoginByAppSecret，并核验账号一致性。不要把应用密钥交给员工。

## 2. 安装

以下为**首次安装**，由管理员在仓库根目录运行。示例 unit 假定仓库位于 /public/KingdeeMCP-New/app。Python 3.10+，systemd 需支持 LoadCredential。服务用户不可写程序或虚拟环境。

```sh
set -eu
umask 027
id kingdee-mcp-new >/dev/null 2>&1 || useradd --system --user-group --no-create-home --shell /usr/sbin/nologin kingdee-mcp-new
python3 -m venv /public/KingdeeMCP-New/.venv
/public/KingdeeMCP-New/.venv/bin/python -m pip install .
install -d -o root -g kingdee-mcp-new -m 0750 /etc/kingdee-mcp-new
install -d -m 0700 /etc/kingdee-mcp-new/centers
install -d -o kingdee-mcp-new -g kingdee-mcp-new -m 0700 /var/lib/kingdee-mcp-new /var/lib/kingdee-mcp-new/oauth
install -d -m 0755 /etc/systemd/system/kingdee-mcp-new.service.d
install -m 0644 deploy/systemd/kingdee-mcp-new.service /etc/systemd/system/
install -m 0644 deploy/systemd/{casdoor,oauth-dcr}.conf /etc/systemd/system/kingdee-mcp-new.service.d/
install -g kingdee-mcp-new -m 0640 deploy/systemd/site.example.json /etc/kingdee-mcp-new/site.json
install -g kingdee-mcp-new -m 0640 deploy/systemd/centers.example.json /etc/kingdee-mcp-new/centers.json
install -m 0600 deploy/systemd/sandbox.env.example /etc/kingdee-mcp-new/centers/production.env
```

用 Bash 执行以上示例。确保服务组能遍历项目目录、读取 src 和虚拟环境。使用 root 权限执行下列初始化，已有文件会拒绝覆盖：

```sh
/public/KingdeeMCP-New/.venv/bin/python - <<'PY'
import os, secrets, grp
from pathlib import Path
from cryptography.fernet import Fernet
root = Path("/etc/kingdee-mcp-new")
os.umask(0o077)
for name, data in [("audit-key", secrets.token_hex(32).encode()), ("oauth-fernet.key", Fernet.generate_key()), ("bindings.json", b"{}")]:
    with (root / name).open("xb") as f:
        f.write(data)
os.chown(root / "bindings.json", 0, grp.getgrnam("kingdee-mcp-new").gr_gid)
os.chmod(root / "bindings.json", 0o640)
PY
```

## 3. 填写配置

| 位置 | 必填内容或限制 |
| --- | --- |
| /etc/kingdee-mcp-new/site.json | origin、issuer 为无尾斜杠的 HTTPS 源，organization 为 Casdoor 组织标识；sandbox_accounts 为空时禁止新增试点用户。 |
| /etc/systemd/system/kingdee-mcp-new.service.d/casdoor.conf | 将 MCP_OAUTH_CLIENT_ID 换成应用 ID；MCP_RESOURCE_SERVER_URL 必须为 origin 加 /mcp；MCP_AUTH_ISSUER_URL 与 issuer 完全一致。MCP_SITE_CONFIG 指向上述文件。 |
| centers.json、centers/production.env | 注册表与凭据。按样例逐行填写 KINGDEE_SERVER_URL（origin 加 /k3cloud/）、账套 ID、应用 ID、应用密钥，无引号。详见[中心配置](multi-center.md)。 |
| bindings.json | 兼容用的空 JSON 对象，不是账户库。不可替代 SQLite。 |
| oauth-dcr.conf | 仅启用明确审核过的回调提供商；不需要 Cursor 时移除对应环境变量。使用新的私有目录和独立凭据，不要复用测试库。 |
| revocation.conf、revocation-ledger.conf | 配套的目录停权系统须独立提供、原子更新并授权只读访问。配置后缺失拒绝文件或初始化标志会拒绝访问。只有已有相应服务时才安装这两个 drop-in；未安装不能依赖本地即时离职拦截。 |

审计密钥是 32 字节十六进制编码；加密密钥为独立 Fernet 密钥。均 root:root 0600，经 systemd 传递。日志路径和密钥是开启 DCR 的必要条件。注册、撤销与刷新审计见 [OAuth 运维说明](oauth-gateway.md)。

## 4. 发布 HTTPS 入口

先校验 unit，执行 `systemctl daemon-reload`、`systemctl enable --now kingdee-mcp-new`。应用只监听回环 TCP 18299 及权限为 0600 的 Unix socket。用 `curl -fsS http://127.0.0.1:18299/healthz` 检查。

[代理模板](../deploy/kingdee-new.inc) 要放在专属 HTTPS server 中。替换示例域名、文档示例地址 192.0.2.10 和私有中继容器名。可选的 [跨机中继](../deploy/systemd/kingdee-mcp-new-edge.service) 依赖 Docker、专用 VPN 网络命名空间和 systemd-socket-proxyd；仅允许可信 Nginx 访问该监听端口，禁止向公网发布。若 Nginx 同机，可改用具备受限 socket 访问权的本地中继，或反代到回环 TCP（日志只信任直连地址）。不要开放整个运行目录。保持原 /k3cloud 不变。

两个 /.well-known/.../mcp 路径和 /mcp 子路径应指向同一实例；禁止记录登录链接、请求正文、Cookie、Authorization。代理层限制请求大小，图片需考虑 Base64 开销。先 `nginx -t`，再平滑重载。不要在生产启用调试日志。

## 5. 验收与回滚

- 未登录请求 /mcp 应返回 401 和 WWW-Authenticate。标准发现文档应返回 200，并且 issuer、resource、registration_endpoint 指向正确地址。
- 用独立客户端配置完成首次授权、whoami、只读烟测、到期刷新和撤销。确认旧固定客户端仍能用。不得用正式单据测试写入。
- 升级时先备份程序、unit、密钥、日志策略和一致性数据库快照。已运行的专用版本升级到公开版前，必须补齐 site.json、MCP_SITE_CONFIG 和试点名单；不改变原来的受众、组织、签发者或绑定。不要重新生成密钥或执行首次初始化。
- 回滚只还原匹配版本的程序、入口和 unit。不要覆盖发布后产生的绑定和权限变更。若旧版不支持 DCR，新客户端需重新授权；不要用旧实验库回滚。
