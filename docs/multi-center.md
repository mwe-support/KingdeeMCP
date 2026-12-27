# 新金蝶 MCP 多数据中心部署

适用于 Linux 服务器 的 kingdee-mcp-new.service。旧服务不读取这些配置。
项目根目录 /public/KingdeeMCP-New/app。MCP 地址、Casdoor issuer、PKCE 和回调地址不变。

下文的数据库路径和管理命令适用于 SQLite 单实例。共享 PostgreSQL 双节点见 [HA 发版与防覆盖校验](ha-release.md)。

## 路径和权限

- /etc/kingdee-mcp-new/centers.json：中心注册表，root:kingdee-mcp-new 0640。示例见 deploy/systemd/centers.example.json。
- /etc/kingdee-mcp-new/centers/{production,history,sandbox}.env：按中心隔离的凭据，root:root 0600，目录 0700。只写 KEY=值，每行一个，不加引号、不做 shell 展开。不得提交到 Git。
- /etc/kingdee-mcp-new/bindings.json：旧版手工映射须为空。新模式只使用 SQLite，不能通过该文件绕过绑定。
- /var/lib/kingdee-mcp-new/bindings.sqlite3：原地事务迁移到 user_version=2。唯一键为 issuer、subject、center_id。原 account 和 uid 保留。实际账套更换后必须重验，禁止按同名自动映射。
- /var/log/kingdee-mcp-new/access.jsonl：按原规则轮转。请求日志增加 data_center、binding_version。

## 配置中心

production 使用现有独立应用。`history` 声明为 `historical` 时强制只读。`active_legacy` 是在用旧账套，首次绑定默认 write，个人 read 限制在重新绑定、解绑再绑定后仍有效；实际权限受中心上限和 ERP 授权约束。`sandbox` 仅测试且不能设为默认。未启用中心不读凭据。
编辑测试凭据：sudoedit /etc/kingdee-mcp-new/centers/sandbox.env。
使用独立的 KINGDEE_ACCT_ID、KINGDEE_APP_ID、KINGDEE_APP_SEC。保留现有 HTTPS 地址、LCID 和 TTL。
仅填写不会启用。验收后由管理员在 systemd drop-in 的 [Service] 中加入对应项，例如：

    LoadCredential=sandbox.env:/etc/kingdee-mcp-new/centers/sandbox.env

同时在 centers.json 启用该中心。新建中心的 ID 必须和凭据文件名匹配。
更换应用或密钥时递增 credential_version。变更配置后执行 systemctl daemon-reload 和 systemctl restart kingdee-mcp-new。
配置错误将阻止启动，先核对注册表及文件。故障时恢复上一次注册表及 unit，不能回退到其他账套。

## 用户管理

在项目目录执行，仅限系统管理员。list 输出含员工 subject 与金蝶账号，勿公开。


    sudo ./scripts/center-admin list
    sudo ./scripts/center-admin set --center production --subject SUBJECT --version 1 --role read
    sudo ./scripts/center-admin default --center production --subject SUBJECT

用 list 中当前 binding_version 替换版本号。set 支持 read、write、disabled，变更在下一次调用生效，
写入 permission_changes。恢复权限需使用最新版本。未绑定不赋权。默认 write 仍受中心上限及 ERP 原生权限约束。
单中心沿用原调用参数；多中心写操作需指定 data_center。个人默认仅用于读取，失效时不静默转到其他账套。
## 员工自助管理

首次登录通过 Casdoor 验证身份，再进入数据中心授权页。至少绑定一个非测试中心才能继续；继续授权和换票均复核授权范围。
在 https://erp.example.com/mcp/account 以本人钉钉登录后可追加、重新绑定、解除绑定、设置默认。
重新绑定和解除绑定先重验钉钉，必须是原来的身份。重新绑定先验证新账号，失败时原绑定保留。
解绑不提升权限，解除最后一个中心后需再次绑定才能使用业务工具。结束管理只结束该页面会话。
测试中心始终不可设为默认。启用的中心中只有正式中心可设为默认时，不显示重复操作。

## 测试白名单

Casdoor 允许企业钉钉首次扫码建号不代表有测试权限。管理员必须先核对员工
在 example-org 组织下的 Casdoor 用户 ID（不是显示名、金蝶账号或手机号），再执行：

    sudo ./scripts/center-admin pilot --subject SUBJECT --account pilot-user
    sudo ./scripts/center-admin pilot --subject SUBJECT --account revoke

试点只允许站点配置 site.json 中 sandbox_accounts 明确列出的账号。命令核验 sandbox 应用授权后，写入员工 ID、账套、用户名及内码。
这不是绑定；员工还需通过管理页验证密码。撤销后立即不可见且原测试绑定禁用。
沙箱权限上限只读；切勿共享管理员账号或按同名自动分配。

## MCP 客户端授权排查

网关先校验 /mcp/oauth/authorize，成功才跳转 Casdoor。校验失败不会打开钉钉扫码页。
请员工仅反馈页面的诊断编号、参数名和错误类型，不要转发授权链接、回调链接、Cookie 或令牌。
在 access.jsonl 中以诊断编号匹配 flow_id 前 12 位，并核对时间、step=start、
outcome=invalid_request、oauth_errors。未认证阶段不能根据出口 IP 确认员工身份。
oauth_errors 仅含允许的参数名和固定原因；无法安全定位的查询串错误归为 query。
这仅适用于授权入口，不包含金蝶密码校验、令牌交换和 Casdoor 返回的错误。

仅用于兼容固定注册的 Codex 示例（新客户端优先只填服务地址；替换预注册客户端 ID；使用前检查客户端版本支持嵌套 oauth 配置）：

```toml
[mcp_servers.kingdee_new]
url = "https://erp.example.com/mcp"
scopes = ["openid"]

[mcp_servers.kingdee_new.oauth]
client_id = "<预注册客户端 ID>"
callback_port = 18321
callback_url = "http://127.0.0.1:18321/callback"
```

Codex CLI 0.177.3 会自动附加 resource，不要额外设置 oauth_resource。
仅设置端口可能使回调路径多出一段。预注册客户端必须发送完全一致的回调地址、
单个 resource、授权码模式及 PKCE S256。不要通过放宽回调白名单解决客户端配置问题。
修改后从客户端重新发起登录，不要刷新旧错误页。以 whoami 和只读烟测为准。

## 验收和回滚

运行 .venv/bin/python -m pytest --ignore=tests/e2e tests 并设置 PYTHONPATH=src。写入仅模拟。
回滚旧版本需停新服务，恢复同一时间点的代码、systemd unit、旧环境文件和 SQLite 备份。
如有新增绑定或权限变更，先离线核对并保留变更，不可覆盖。恢复后检查 OAuth、whoami 和只读烟测。
