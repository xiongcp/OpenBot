# ADR-0020: 飞书出站 Outbox、提供方幂等与卡片回调认证合同（GA）

- **状态**: 已采纳（2026-11-08，v1.0.0 GA）
- **关联任务**: `F1`–`F7` (`OB-048`–`OB-056`, `V1-049`–`V1-056`, `V1-082`)
- **前置 ADR**: ADR-0004, ADR-0006, ADR-0011, ADR-0016, ADR-0017

## 1. 背景与问题

OpenBot GA 支持通过受管飞书 WebSocket 网关进行远端交互（创建任务、接收进度与结果卡片、远端点击审批卡片、触发取消）。必须确保：
- 远端渠道不具备任何隐式执行特权，陌生人首条消息或未确认候选绝不自动成为 owner；
- 入站消息必须在本地 SQLite `Inbox` 持久化提交后才返回 WebSocket ACK；
- 出站通知与卡片通过持久 `Outbox` 在事务外投递，断线或超时结果不明时不得更换 `provider_idempotency_key` 盲目重发；
- 卡片回调必须由服务端严格核验配对身份、单次 `nonce`、`binding_hash`、版本、有效期、任务取消状态与预览完整性，忽略回调 payload 中伪造的 `is_owner` 或 `principal_id`。

## 2. 决策

1. **四元组配对与受限路由（`F1`, `F6`）**：
   - 飞书配对绑定 `(tenant_key, app_id, open_id, chat_id)` 四元组；陌生人或新会话发送消息仅进入有界 `PENDING_LOCAL_CONFIRMATION` 候选池（上限 16），必须由本地 owner 通过 `owner_cli` 作用域调用 `/v1/client/feishu/confirm` 确认后才激活。
   - 网关进程仅持有 `feishu_gateway` 作用域 token，仅允许访问 `/v1/feishu/config`、`/v1/feishu/events`、`/v1/feishu/health` 与 `/v1/feishu/callbacks`，禁止调用 `/v1/client/*`、`/v1/approvals/*/decide` 或本地管理路由。
   - 默认仅启用私聊（`chat_type == "p2p"`）；群聊（`group`）默认拒绝（`GROUP_CHAT_DISABLED`），仅在配置显式开启 `allow_group_chat=True` 且 `chat_id` 位于 `allowed_group_chat_ids` 白名单内时放行。
2. **持久 Outbox、提供方幂等与 `UNKNOWN` 语义（`F1`, `F2`, `F3`, `F5`）**：
   - 状态变更、事件审计与 `Outbox` 入队在同一短 SQLite 事务内原子提交；实际 HTTP 投递由 `OutboxService.dispatch_next` 在事务外执行，且强制要求网关适配器关闭 SDK 内部重试（`sdk_max_retries == 0`），由 `OutboxService` 作为唯一重试负责人。
   - 新增消息投递采用 `PROVIDER_IDEMPOTENT`，携带确定性的 `provider_idempotency_key`（映射为飞书发消息接口的 `uuid` 字段）；重试时严格复用原 `provider_idempotency_key`，严禁在断线或重试时轮换新 key。
   - 进度更新采用 `UPSERT_REVISION`（配合 `FeishuProgressCardCoordinator` 节流合并与终态锁定，终态卡片绝不被迟到的非终态进度覆盖）；若请求已发出后连接中断导致投递结果不明，记录进入 `UNKNOWN` 状态并阻塞同一 `(target_key, semantic_key)` 的后续盲目重发，交由 `OutboxService.reconcile_unknown` 核对；死信工具（`DeadLetterInspectorService`）严禁重放或丢弃 `UNKNOWN` 记录。
   - 所有出站卡片与摘要在离开进程前必须经过 `RedactionPipeline(sink="channel_message")` 脱敏；取消（`CANCELLED`）结果卡片明确标识仅阻止新派发（`cancelled_new_dispatches=True`），绝不宣称已执行的外部副作用已回滚（`claims_external_effects_rolled_back=False`）。
3. **卡片回调认证与 `REQUIRE_LOCAL` 服务端强制（`F1`, `F4`）**：
   - 卡片回调处理（`FeishuApprovalCallbackHandler` + `RemoteApprovalUseCase` + `FeishuIngress.callback`）严格从飞书事件信封提取 `header.tenant_key`、`header.app_id` 与 `event.operator.open_id`（及会话 `chat_id`），忽略 `action.value` 中任何试图提权的字段（如 `is_owner`、`principal_id`）。
   - 服务端在执行审批 CAS 前强制校验：
     - 操作者必须为当前激活的配对 owner；
     - 关联任务未处于 `CANCELLED`/`FAILED`/`SUCCEEDED` 且 `cancel_revision == 0`；
     - 若目标操作 `data_class` 为 `SENSITIVE`/`SECRET`、参数/Diff 被截断（超出 `MAX_PREVIEW_DIFF_BYTES`）、包含二进制文件或发生前置条件漂移（`PRECONDITION_DRIFT`），服务端直接拒绝远端回调（返回 `REQUIRE_LOCAL_APPROVAL` 或对应拒绝码），强制要求在本地桌面端/CLI 审查；
     - 校验单次挑战 `nonce`、`expected_version`、`expected_binding_hash` 与审批过期时间（TTL），任何重放、篡改或过期均拒绝（副作用派发计数为 0）。

## 3. 重放与故障矩阵

| 场景 | 触发条件 | 服务端/网关行为 | 副作用/送达影响 |
|---|---|---|---|
| 入站事件重放 | 相同 `event_id` 再次到达 `/v1/feishu/events` | `Inbox` 命中幂等回执返回同一 `task_id`，网关正常回写 ACK | 不新建任务、不重启已有运行 |
| 入站持久化失败 | SQLite 锁超时或未配对/离线拒绝 | 不写 ACK 帧，WebSocket 回调抛出受控异常由飞书重推或阻断 | 0 虚假 ACK |
| 出站可重试错误 | 飞书返回 429/503（请求未生效或带幂等 `uuid`） | `Outbox` 保持原 `provider_idempotency_key`，按退避/Retry-After 延后重投 | 0 重复业务动作 |
| 出站断线结果不明 | 发送字节后连接断开 / 超时无回执 | `Outbox` 转为 `UNKNOWN`，锁定同 `(target_key, semantic_key)` | 禁止换 key 盲发 |
| 卡片回调重复点击 | 同一审批卡片重复点击批准/拒绝 | 首次消费 `nonce` 并更新卡片为 `RESOLVED`；二次回调因版本/状态不匹配被拒绝 | 0 重复唤醒或二次授权 |
| 敏感/截断/漂移远端回调 | 伪造回调尝试远程批准 `SENSITIVE`/截断/漂移操作 | 服务端 `RemoteApprovalUseCase` 拦截并返回 `REQUIRE_LOCAL_APPROVAL` / `PRECONDITION_DRIFT` | 0 授权、0 派发 |
| 任务取消后旧卡片回调 | 任务已取消（`cancel_revision > 0`），用户点击旧审批卡 | `RemoteApprovalUseCase` 拒绝并返回 `APPROVAL_REJECTED_OR_STALE` | 0 新派发 |
