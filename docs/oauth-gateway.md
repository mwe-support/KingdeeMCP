# 新金蝶 MCP 原生 OAuth

仅适用于多中心新网关。现有固定客户端和 Python 桥接保持原配置；新客户端使用 https://erp.example.com/mcp，不另设 Authorization、oauth_resource、回调或密钥。不要同时用两个配置覆盖同一服务名。保留原连接，先用不同名称试用。WorkBuddy 如有固定 Authorization 会跳过原生 OAuth。

## 登录

- 新客户端只需服务地址、任意本地显示名称和 HTTP 类型。按客户端提示信任、登录、扫码。首次使用需绑定金蝶；授权页核对中心、金蝶账号、读写权限及回调目的地，仅同意自己刚发起的登录。Cursor 若出现“返回 Cursor”，60 秒内点击一次。不要转发授权、回调链接或令牌。
- 服务根路径提供 /.well-known/oauth-protected-resource/mcp 与 /.well-known/oauth-authorization-server/mcp。保留旧发现路径。采用 DCR，PKCE S256、单次授权码、资源与精确换码回调绑定。客户端注册不产生 ERP 权限。
- 访问令牌最长 1800 秒；刷新令牌单次轮换，重放会撤销所属授权族。30 天是动态授权上限，实际还受 Casdoor 刷新寿命、停权、解绑和权限变化限制；失效后需重新授权。写操作结果不明须先回查，不自动重放。
- 当前认证页使用单个临时 Cookie；同一浏览器请勿同时发起两次登录。短时授权状态只保存在单进程内，服务重启后需从客户端重新发起未完成的授权。已完成的动态授权持久化。

## 发布约束

仅在 Casdoor 多中心 HTTP 模式、审计密钥已安装、可信入口经 Unix socket 时启用。使用 deploy/systemd/oauth-dcr.conf 的 systemd drop-in。MCP_DCR_DIRECTORY 为服务用户独占的绝对目录（0700），存放 clients.sqlite3。CREDENTIALS_DIRECTORY 由 systemd 提供。oauth-fernet.key 使用 cryptography.fernet.Fernet.generate_key() 单独生成，来源文件 root:root 0600。不可输出、入库或覆盖现有密钥；密钥与授权库分开备份。更换密钥会使已有动态授权失效。撤回启用时移除 drop-in、还原代码和入口并重启新服务，保留密钥、数据库与所有员工绑定。

MCP_DCR_PROVIDERS 默认空，仅允许明确回环主机及 /callback 或 /mcp/oauth/callback。示例只启用 cursor 的精确回调；禁止任意 HTTPS、跨厂商混合及通配符。未授权注册 15 分钟有效，独立池 512 个；成功换码后转为 90 天注册，活跃池 4096 个。每进程每分钟 120 次注册、每来源 30 次。使用 deploy/kingdee-new.inc 并确认真实 IP 只从可信代理接收；勿修改 /k3cloud 或旧服务。

## 日志与验收

在 access.jsonl 中以 flow_id 对照同意和换码，以 client_ref、grant_ref 对照注册、业务、刷新及撤销；后两者为审计密钥生成的脱敏标识。oauth_reason=refresh_replay_revoked 表示旧刷新凭据被再次使用，需重新授权。不要记录请求正文或授权参数原值。动态授权在确认、换码、路由、排队后、ERP 发送前和结果交付时复核。已有固定客户端仍使用旧的 Casdoor 校验路径。

在隔离环境使用模拟 ERP 校验权限变化和排队撤销；线上只允许元数据、登录、whoami 和 run_query=false 的只读烟测。
