# KingdeeMCP · 金蝶云星空 OAuth 网关

通过一个 HTTPS 地址接入金蝶云星空 K/3 Cloud。员工使用企业单点登录，在首次绑定时验证自己的金蝶账号。网关按员工、数据中心和绑定版本确定可用工具，ERP 仍通过官方 WebAPI 验证金蝶身份与权限。

| 分支 | 用途 |
| --- | --- |
| `main`、`kingdee-oauth` | OAuth、多数据中心、企业身份与授权管理 |
| [kingdee-bearer](https://github.com/mwe-support/KingdeeMCP/tree/kingdee-bearer) | 切换前的 Bearer 版快照，包含原安装脚本和配置说明 |

## 连接客户端

将示例域名改为管理员提供的地址。选择远程 HTTP / Streamable HTTP，不要自行添加 Authorization、Client Secret 或固定回调端口。

```json
{
  "mcpServers": {
    "kingdee": {
      "type": "http",
      "url": "https://erp.example.com/mcp"
    }
  }
}
```

Codex CLI 示例：

```sh
codex mcp add kingdee --url https://erp.example.com/mcp
codex mcp login kingdee
```

1. 信任服务，按提示通过 Casdoor 完成企业身份验证，例如钉钉扫码。
2. 首次登录时在网关 HTTPS 页面验证金蝶账号。不要在对话中粘贴密码、令牌或回调链接。
3. 核对数据中心、账号、读写权限和回调目的地，再批准客户端。Cursor 可能还需点击一次“返回 Cursor”。
4. 用 `kingdee_whoami` 核对身份，再调用 `kingdee_smoke_test(run_query=false)` 验证登录，不查询业务数据。

客户端需要支持 OAuth 动态注册、PKCE 和令牌续期。不同版本的客户端界面和回调不同；旧固定客户端仍可沿用原配置。详见 [OAuth 接入与排查](docs/oauth-gateway.md)。

## 管理员部署

使用 Linux、systemd、HTTPS 反向代理、Casdoor 和每个数据中心独立的金蝶第三方应用。**从 [部署与升级指南](docs/deployment.md) 开始**。示例不能直接用于生产。已有部署升级前须准备仓库外的站点策略文件，保留原有绑定、密钥和客户端记录。

已运行 PostgreSQL 共享状态的 HA 双节点请使用 [HA 发版与防覆盖校验](docs/ha-release.md)。

- [多中心与授权管理](docs/multi-center.md)：追加绑定、切换默认中心、调整角色和撤销授权。
- [工作流操作](docs/workflow.md)：写入时明确操作对象，结果不明先回查，禁止自动重放。
- 正式中心与在用旧账套（`active_legacy`）首次绑定默认 `write`，受中心上限、管理员设置和 ERP 权限共同约束。个人 `read` 限制在重绑后保留。归档中心（`historical`）只读；测试中心须显式授权。多中心写操作必须指定 `data_center`。
- 多中心模式不依赖手工 Bearer 映射或 Cloudflare。仓库保留单中心兼容代码；旧版 `scripts/install_systemd_service.sh` **不能用于 OAuth 部署**。

## 开发与验证

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[test]'
PYTHONPATH=src python -m pytest -q --ignore=tests/e2e tests
```

在没有生产环境变量的隔离环境运行。协议使用标准库 JSON-RPC 短响应，金蝶调用使用 HTTP/1.1。主要模块：`binding.py`、`oauth_clients.py`、`casdoor_auth.py`、`centers.py`、`routing.py` 和 `mcp_lite.py`。

## 常用工具

| 工具 | 用途 |
| --- | --- |
| `kingdee_query_bills`、`kingdee_view_bill` | 查询单据和查看详情 |
| `kingdee_query_inventory`、`kingdee_query_materials` | 即时库存和物料 |
| `kingdee_query_purchase_orders`、`kingdee_query_sale_orders` | 采购、销售订单 |
| `kingdee_query_pending_approvals`、`kingdee_query_workflow_status` | 待办与流程状态 |
| `kingdee_workflow_terminate_unaudit` | [终止且反审核](docs/workflow.md)：仅 write 且具备金蝶原生权限；先传 `dry_run: true` 预检，省略即执行，禁止自动重试 |
| `kingdee_list_forms`、`kingdee_get_fields` | 表单与字段元数据 |

### 物料图片工具

`kingdee_material_image` 将上传和下载合并为一个通用工具：

- `action="upload"`：要求 `write` 权限、明确的 `material_id` 和 PNG/JPEG `image_base64`。服务只允许 `DocumentStatus=A` 的未审核物料，写入 `FIMAGE1` 后通过 `View` 返回的 `Image` 做字节数和 SHA-256 回读校验。
- `action="download"`：通过标准 MCP `image` 内容块返回图片，文本和 `structuredContent` 只保留 `mime_type`、`byte_size`、`sha256` 和建议文件名，避免 Base64 重复传输；可供 `write` 用户读取。
- 第一版只支持数据库图片存储（`ImgStorageType=A`），不操作文件服务器图片字段，不提交、不审核、不反审核、不删除物料。
- 默认上传上限为解码后 5 MiB，可通过 `MCP_MATERIAL_IMAGE_MAX_BYTES` 调整。Base64 会增加请求和内存体积，生产环境不建议设置过大。
- 管理员需协调请求体上限、并发及代理限制；代理可能先于应用拒绝大文件。

上传示例：

```json
{
  "action": "upload",
  "material_id": 12345,
  "image_base64": "<PNG-or-JPEG-base64>"
}
```

下载示例：

```json
{
  "action": "download",
  "material_id": 12345
}
```

### 实验性候选工具

`kingdee_query_subledger` 用于读取“财务会计 → 总账 → 账簿 → 明细分类账”的基础数据。它不调用 `GL_RPT_SubLedger` 的 `GetSysReportData`：当前环境对该调用明确返回“此接口暂时只支持简单账表”。工具改为通过标准 `ExecuteBillQuery` 组合：

- `GL_BALANCE`：开始/结束期间的科目余额；
- `GL_VOUCHER`：期间内的凭证分录。

必填参数为 `account_book_number`、`start_year`、`end_year` 和 `start_account_number`。`end_account_number` 留空时等于起始科目；`currency_number` 留空时返回所有币别，示例人民币编码为 `PRE001`。当前组合查询支持普通期间 1-12，默认排除调整期余额、调整凭证和作废凭证。分录默认只返回已过账凭证，默认 20 行、最多 100 行；通过 `start_row` 和 `limit` 分页。余额通过 `balance_start_row` 和 `balance_limit` 独立分页。

```text
kingdee_query_subledger(
  account_book_number="001",
  start_year=2026,
  start_period=6,
  end_year=2026,
  end_period=6,
  start_account_number="1001",
  currency_number="PRE001",
  limit=20
)
```

这是组合查询，并非金蝶报表页面的逐项复刻。具体是否可用以授权后的工具列表为准。

未知或未授权的工具会在网关层被拒绝，不应触发金蝶业务请求。


## Upstream Attribution

This repository is a customized fork maintained at <https://github.com/mwe-support/KingdeeMCP>. The original upstream project is <https://github.com/WaHaiLong/KingdeeMCP>. Keep the upstream attribution and MIT license notices when redistributing modified versions.

## License

MIT
