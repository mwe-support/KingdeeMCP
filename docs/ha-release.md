# 金蝶 MCP 双节点 HA 发版

适用于已完成 PostgreSQL 状态迁移、Casdoor 和双中心授权的 Linux 双节点负载均衡。上线前须从负载均衡配置和请求计数确认主备还是同时接流，不能从节点健康推导拓扑。不改变 MCP URL、客户端配置、issuer、Casdoor 组织或回调。单实例仍可使用 SQLite。

## 部署契约

- 在两节点的目标虚拟环境安装同一份发布产物（`pip install --no-compile '.[ha]'`），使用同一 OAuth 加密密钥，并保留站点策略、审计密钥及每中心独立应用。不要从生产机复制这些文件到仓库。
- 参考 [HA drop-in](../deploy/systemd/ha-performance.conf.example)。令 `MWE_STORE=postgres`、`MWE_ERP_DIRECT=1`，两者与多中心必须同时配置。数据库为已配置的共享主库或专用私有中继，`MWE_PG_HOST` 只接受回环、RFC 1918 或 IPv6 ULA 地址。连接固定使用 `kingdee_mcp` / `mcp_app`、端口 `15433`。该 PostgreSQL 客户端链路不启用 TLS，只能部署到受控的专用私有链路或回环中继，不得直连公网。密码仅用 systemd credential `mcp-db` 传入。
- 正式分区为 `mcp_live`，隔离验证为 `mcp_verify`。要求已验收的 v2 分区：`schema_info`、绑定/偏好/权限变更/试点表、OAuth 客户端/授权/已用令牌表及 `claims`。目录服务需提供 `staff_sync.schedule` 和 `staff_sync.denied` 的只读访问。schema、共享数据库角色、目录权限和试点授权由运维单独维护；服务不自动迁移，也不因共享库不可用退回 SQLite。不要直接运行单实例 center-admin 模板来操作 HA 状态。
- DBA 需确认 `mcp_app` 可查询 `pg_catalog.pg_control_system()`（仅授予所需执行权限），`claims.ref` 有唯一约束且服务有必要的 SELECT/INSERT 权限。门禁使用独立事务锁编号，并在保存点内写入、验证重复拒绝、回滚，不消耗业务防重键。DBA 从已批准的集群标识、当前数据库 OID 和分区名，以 `system_identifier:database_oid:schema` 的 ASCII 字符串计算无换行的 SHA-256，作为两节点共同的 `--database-id`。同标识不能取代对复制拓扑的核对：必须确保同一权威主库写入，不得将独立克隆当共享库。
- `MWE_ERP_CA` 指向服务可读的受信 CA。金蝶使用站点策略中的 HTTPS origin、`/k3cloud/`、HTTP/1.1，无代理继承或传输层重试。仅复用连接，每个请求仍携带独立的用户会话。若选用直连路由，运维须校验解析结果、CA、备用节点及目标账套。
- 工具/ERP 总并发/正式中心/旧中心为**单节点 4/3/2/2**。两段排队各 3 秒，处理器 45 秒，通常的 ERP HTTP 请求超时 30 秒。若两端同时接流，除共享写锁外，并发预算按节点叠加；首次 OAuth 登录中间态和制证确认码只保存在本进程。主备切换后需重新登录或预检。双接流必须单独验证同一流程的节点亲和及上游总预算，否则使用主备。
- `historical` 强制只读。管理员明确设置 `history` 为 `active_legacy` 且上限为 write 时，首次绑定默认 write，已有 read 限制在重绑及解绑再绑定后仍生效。启动不改写历史授权或版本。切换原归档中心的策略前应核对存量角色。
- 如已批准启用只读测试中心，验收命令须附加 `--with-readonly-sandbox`。此模式要求 sandbox 为 test、read、并发 1，禁止普通用户自助绑定。仅管理员已逐人授权的试点用户可以验证、绑定或重绑指定账号及解绑。不传此参数则只接受正式及旧账套。
- HA 产物须使用不可原地改写的版本目录，源码包不含符号链接和 `.pyc`，运行时设置 `PYTHONDONTWRITEBYTECODE=1`。公开代理不转发 `/__kingdee_ha_ready`。

## 防止旧覆盖层生效

旧版 systemd `zzz-performance.conf` 可能把独立版本目录只读挂载到源码路径；单独更新 Git 工作树不会改变服务实际代码。为每个节点设置发版门禁：

1. 从干净签入的候选版本运行 `python3 -B scripts/check_ha_release.py --preflight-package /path/to/staged/kingdee_mcp`。此步骤检查源码及字节码，不授权放流。
2. 每次只排空一台。确认目标零在途、无待查写结果，另一台可用。记录目标当前的 systemd `InvocationID`；替换或移除旧挂载，更新 unit 后执行 daemon-reload，再仅重启目标服务。核对新 `InvocationID` 与旧值不同，以及生效 unit、并发值和中心配置，不输出凭据或完整进程环境。
3. 重启后、恢复入口流量前，在目标宿主机直连本地进程验证。下面为示例，端口、unit、服务内包路径和策略须来自已批准配置：

   ```bash
   python3 -B scripts/check_ha_release.py --unit kingdee-mcp.service --port 8199 \
     --expected-package /path/in/service/kingdee_mcp --schema mcp_live \
     --history-mode active_legacy --history-ceiling write \
     --oauth-mode 'fixed+dcr' --database-id "$APPROVED_DATABASE_ID"
   ```

   门禁同时核对 systemd MainPID、InvocationID、mount namespace、启动时捕获的构建摘要、导入路径和当前挂载文件；还要求 PostgreSQL 可写主库、数据库指纹、指定分区、schema v2、目录准备、防重探针、直连和中心策略。固定客户端专用部署显式传 `--oauth-mode fixed`，不得将其视作 DCR 可用。普通 `/healthz` 返回 200 不算通过。失败不放流量，不更新另一节点。
4. 验证 OAuth 身份、两中心各一次只读查询和访问日志。主备切换时先确认旧端退出业务路由且已排空，再切换新端；双接流按已确认的路由和预算恢复。写入撤权、失锁、超时和去重只用隔离库及模拟上游验证。

## 保护与回滚

工具按用户公平等待，重型读取和写入各限一个进程内名额。写流程另外使用共享主库事务锁。流程终止有 600 秒共用去重，制证使用持久单号声明和短时确认码，不自动重放。结果不明确时先人工回查原单及工作流；共享锁不覆盖其他系统或绕过 MCP 的操作。

回退先排空并确认备用可用。只回退容量时保持同版源码和共享状态，两节点按顺序恢复 `3/2/2/2` 并逐台重验；只部署通过源码门禁的已知版本。确需退到不带共享锁的版本，先冻结写入并单独审批。不回灌旧绑定、授权或去重状态，不切换到 SQLite，不覆盖代理配置。
