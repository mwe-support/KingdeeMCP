# Workflow Approval

Task approval uses the official Kingdee `DynamicFormService.WorkflowAudit`
endpoint, not traditional `Audit` or `UnAudit`.
OAuth resolves the employee's binding for the selected center. The legacy
single-center mode uses a Bearer mapping. Both use LoginByAppSecret cookies.

## Tools

- `kingdee_workflow_tasks`: current authenticated user's tasks; defaults to
  pending tasks in running instances. Optional exact `form_id`, `bill_number`,
  `status=pending|all|history`, `start_row`, and `limit` (20 by default, at most 100).
- `kingdee_workflow_task`: requires `task_id`; returns only that user's
  receiver task, including instance, node, bill number, status, and saved opinion. Detail
  falls back to history after completion, under the same user filter.
- `kingdee_workflow_approve`: requires `task_id`; `action=approve|reject`,
  optional `opinion` (at most 1000 characters), and optional `form_id` /
  `bill_id` consistency checks. If bill_id is supplied, the write uses that
  verified bill ID; otherwise it uses the task's bill number.

The task_id is the receiver-item ID, not the material/bill ID or workflow instance
ID. Approval calls containing only form_id and bill_id fail validation.
Refresh the MCP client tool catalog after deployment.

## Identity and Authorization

UserId comes from the authenticated LoginByAppSecret response Context.UserId.
Clients cannot choose an approver ID, impersonate another receiver, or supply a
raw workflow filter. Listing, detail, and pre-write validation always scope to
that ID. A token's MCP role alone does not grant Kingdee task-processing rights.

The two read tools belong to full-read/read-all/write/all/high or explicit
authorization. Workflow approval remains a write-profile tool. The default
read/core catalog stays at 14 tools.

This instance exposes task metadata through ExecuteBillQuery on
`WF_AssignmentBill_ProcManage` (active instances) and
`WF_AssignmentHisBill_ProcManage` (history). `status=all` means all task
states in active instances; `status=history` lists archived instances.
Pagination is independent per source, identified by `source_form`. Each deployment must permit its users to read
this object; permission or metadata errors fail rather than masquerading as an
empty inbox. No direct database access or browser cookies are used.

## 终止且反审核

`kingdee_workflow_terminate_unaudit` 是 write 级流程管理动作，不是处理本人待办。
示例（只读预检，替换示例 ID）：

```json
{"form_id":"SAL_OUTSTOCK","bill_id":"12345","dry_run":true}
```

- 指定 form_id 和 bill_id、instance_id、instance_code 中至少一项。多个条件必须一致。
  有多中心绑定时还须指定可写 data_center。只支持可查询 FID、FBillNo、FDocumentStatus
  且实例编码形如“单号_后缀”的表单。预检成功后建议携带返回的原实例内码和单据内码。
- 不传 dry_run 或传 false 会执行不可逆动作。请先取得明确的业务授权。
  不允许传用户、任意 URL、过滤器或按钮。opinion 最多 1000 字符，仅在原生意见框出现时
  传递；opinion_sent 表示已发送，不表示已持久化。
- 网关复用 WebAPI 会话初始化金蝶动态表单，验证金蝶组织权限、原生按钮和单条确认。
  需要流程管理和相应单据数据权限；不要求客户端安装 GUI 或额外插件。
  按核验后的实例编码打开独立的原生流程列表，使用同一登录会话、父页面、布局和系统默认方案。
  原列表与独立列表都必须允许“终止且反审核”。工具不读取或更改自动保存开关，也不执行快捷查询、
  保存、清空或切换个人方案。无法确认默认方案、残留筛选、权限不足或目标不唯一时停止；
  不回退到用户的个人列表，不绕过金蝶数据权限。
- success=true 且 outcome=terminated 要求成功提示、原单 D、原实例 4、无运行关联。
  outcome=preflight 只表示预检。unknown 或连接中断不得重发，应在金蝶回查单据、
  运行/历史实例和待办。无普通反审核兜底；确认后同一进程、同一中心 10 分钟内
  阻止再次执行该实例，不跨重启或多副本。不得配置上游自动重放 POST。

## Workflow Semantics

- Approve uses ApprovalType 1; reject uses ApprovalType 2. Reject is not UnAudit.
- The opinion is sent as Disposition and compared with the task's saved opinion.
- Pending means task status 0, node status 0, and instance status 2.
- A processed task does not imply the entire bill is audited: later nodes may
  remain pending and the bill can remain in status B.
- The old `kingdee_query_pending_approvals` and
  `kingdee_query_workflow_status` are bill-status queries, not personal inboxes.
- A write is issued only after a fresh, unambiguous pending-task check. Workflow
  writes are serialized in this process. The upstream API addresses bills/users,
  not a conditional receiver-task version; external-client races cannot be made
  atomic by this gateway. Avoid simultaneous UI and MCP approvals of one bill.

## Results and Retries

Business success=false/ok=false and raw failed ResponseStatus results produce
MCP isError=true and an error access-log status. Query business errors are raised
before row counting. HTTP 200 alone never proves business success.

Workflow writes are never automatically retried, including session expiry and
transport timeouts. On outcome_unknown, inspect the same task before deciding
what to do. An accepted response returns success=true; verified=true additionally
requires task status 1 and a matching persisted opinion. verification_status
pending is not permission to resend. The gateway does not terminate workflows,
skip nodes, transfer tasks, or rewrite bill states.

## Verification

Use only explicitly authorized, purpose-created test materials. Verify the
identity, assigned task, and bill before approval; compare task state and saved
opinion afterward, then inspect the actual next node in the browser.

Official reference:
[WebAPI workflow approval example](https://vip.kingdee.com/knowledge/specialDetail/650386937144032256?category=650388108193709056&id=353544491246352128&type=Knowledge&productLineId=1&lang=zh-CN).
