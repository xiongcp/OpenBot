# ADR-0017: 策略允许只读自动授权、逐操作写审批与持久等待恢复（GA C1/C2/C3/C5/B6）

- **状态**: Accepted
- **日期**: 2026-11-07
- **关联任务**: `C1`, `C2`, `C3`, `C5`, `B6`（原 `OB-018`, `OB-019`, `OB-031..036`, `V1-006`, `V1-075`；`C4` 延后至 POST-GA）

## 1. 背景与决策范围

根据已确认的 GA 产品决策（#4）：
1. **策略允许且在工作区范围内的只读操作免人工审批**：内建工作区只读工具（`workspace.list`、`workspace.read`、`workspace.search`）在满足 `PolicyEvaluator` 全部门禁且命中的有效策略为 `ALLOW` 时，通过服务端 `POLICY_ALLOW` 授权直接进入 `READY -> CLAIMED -> DISPATCHING -> SUCCEEDED` 账本闭环，不阻塞等待人工审批（不进入 `WAITING_APPROVAL`）。
2. **写入、执行与产生副作用的浏览器动作逐操作人工审批**：任何 `LOCAL_WRITE`（如 `workspace.apply_patch`）、`EXTERNAL_WRITE`、`CODE_EXECUTION` 或非内建只读工具（如 `mcp_read_text`）必须走 `APPROVAL` 授权通道，由 Owner 逐操作显式批准，且 `Approval` 一经 `claim` 即转为 `CONSUMED`，不可重用。`C4`（单次运行内多步写操作范围授权）明确移出 GA，留作 POST-GA。
3. **持久审批等待与线程释放（`B6`）**：当任务进入 `WAITING_APPROVAL` 时，`AgentRuntime` 不得通过内存轮询和 `60s` 硬编码超时占用工作线程；必须将运行检查点持久化至 `tasks.checkpoint_json["agent_run"]` 并立即释放执行线程。支持小时级/跨天审批等待（`approval_ttl_minutes` 默认 `1440` 分钟即 24 小时，可配置范围 `5..10080` 分钟），审批通过后在同一 `run_id` 上恢复并复核最新设置与文件前置条件；超时未批则将 `Approval` 与 `Operation` 标记为 `EXPIRED`，任务转入 `PAUSED`（`paused_reason = "APPROVAL_EXPIRED"`）。
4. **多文件补丁与权威审批预览（`C5`）**：`workspace.propose_patch` 与 `workspace.apply_patch` 支持单文件及多文件 `edits` 原子计划绑定；`GET /v1/approvals/{id}/preview` 与 `GET /v1/client/approvals` 必须基于服务端权威 `Operation` / `Artifact` 生成逐文件 diff、前后 SHA-256、截断/二进制状态、前置漂移与 `preview_hash`（绑定 `binding_hash`），并在前置漂移、超限或二进制不可预览时拒绝 `APPROVE`。

## 2. 权威合同与状态机不变量

### 2.1 `POLICY_ALLOW` 与 `APPROVAL` 双授权轨道
- **`operations.authorization_kind`**:
  - `'POLICY_ALLOW'`：仅限 `effect == 'READ'` 且 `PolicyEvaluator.evaluate(...)` 返回 `decision == 'ALLOW'`。`OperationService.propose(..., authorization_kind="POLICY_ALLOW")` 在同一短事务中写入 `operations`（初始状态为 `READY`）与 `OPERATION_POLICY_ALLOWED` 事件，不创建 `approvals` 行，也不将 `Task` 置为 `WAITING_APPROVAL`。
  - `'APPROVAL'`：写入 `operations`（状态 `AWAITING_APPROVAL`）与 `approvals`（状态 `PENDING`），并将 `Task` 置为 `WAITING_APPROVAL`。
- **Claim / Dispatch 前置复核 (`DispatchService`)**：
  - 对 `'POLICY_ALLOW'` 操作，在 `claim` 与 `begin_dispatch` 事务内重新加载 `PolicySnapshot.from_db(db)` 并复核 `policy_version`、工作区代数、敏感路径门禁、工具启用状态与自定义 `policy_rules`。若在提议后策略版本变更或目标被 `DENY` 规则覆盖，立即拒绝 `claim` / `begin_dispatch`。
  - 对 `'APPROVAL'` 操作，保持既有 `APPROVED -> CONSUMED` 单次消费与 `grant_valid(issued, now, ttl_ms)` 校验，其中 `ttl_ms` 取自该操作持久化的授权窗口 `expires_at_ms - issued_utc_ms`。

### 2.2 用户可配置路径/工具策略规则 (`C3`)
- `client-settings.schema.json` 新增可选字段：
  - `approval_ttl_minutes` (`5..10080`，默认 `1440`)
  - `policy_rules`（最多 64 条）：`{ "effect": "ALLOW" | "DENY", "tool": "*" | "<tool_id>", "path_glob": "<glob>" }`
- 评估优先级（`PolicyEvaluator`）：
  1. 硬门禁优先：非活跃/非 Owner 身份、敏感路径（`.env`、`.git/`、凭据文件、符号链接逃逸）、工作区外路径、`SECRET` 数据分类、网络模式越界一律 `DENY`，任何用户 `ALLOW` 规则不得覆盖。
  2. 用户 `DENY` 规则优先于 `ALLOW` 规则：任意匹配的 `DENY` 规则立即返回 `decision = "DENY"`, `reason_code = "WORKSPACE_PATH_DENIED"`。
  3. 用户 `ALLOW` 规则仅对 `effect == "READ"` 生效；写/执行工具即便配置了 `ALLOW` 规则也仍返回 `ASK`（`EFFECT_REQUIRES_APPROVAL`）。
  4. 修改 `policy_rules`、`workspace_tools`、`approval_ttl_minutes` 或网络/能力开关均生成新 `policy_revisions` 版本并递增 `profile_config.policy_version`，使旧版本下尚未派发的操作在 `claim`/`decide` 时自动失效。

### 2.3 持久 `WAITING_APPROVAL` 与线程释放 (`B6`)
- 当 `AgentRuntime` 发起需要人工审批的操作时：
  1. 记录 `TOOL_PROPOSED` 与 `WAITING_APPROVAL` 轨迹事件。
  2. 将当前运行状态（`step`、`pending_operation_id`、`pending_approval_id`、`pending_call`、序列化后的 `history`、补丁 bundle 元数据与文件前置哈希）写入 `tasks.checkpoint_json["agent_run"]`。
  3. 抛出内部挂起信号 `_SuspendForApproval`，使 `_execute` 正常退出而不写入 `RUN_INTERRUPTED` 或 `RUN_CLOSED`，立即释放后台线程（`_thread` 结束，`_active` 清空）。
  4. 当 `ApprovalService.decide` 在 `Writer` 上提交后，通过提交监听器触发 `AgentRuntime.resume_after_approval(task_id)`，在守护进程存活且无其他运行占槽时拉起新工作线程继续同一 `run_id`。
  5. 若恢复时审批为 `DENIED`/`REVOKED`/`EXPIRED`，或等待期间设置收窄（如 `workspace_tools` 从 `READ_WRITE` 改为 `READ`/`OFF`）、模型出口受限、目标文件哈希漂移，则拒绝派发并记录 `RUN_INTERRUPTED` + `finish_run("INTERRUPTED")`。

### 2.4 多文件补丁与权威审批预览 (`C5`)
- `workspace.propose_patch` 与 `workspace.apply_patch` 支持单文件 `{path, old_snippet, new_snippet}` 及多文件 `{edits: [{path, old_snippet, new_snippet}, ...]}`。
- 预览接口返回：
  - `preview_hash`：与权威 `binding_hash` 绑定。
  - `files`：每文件 `{path, old_sha256, new_sha256, diff, diff_lines, truncated, binary, precondition_drift}`，单文件 diff 预览上限 `256 KiB`。
  - `approvable` 与 `unapprovable_reason`：若存在二进制文件、单文件 diff 超过 `256 KiB` 发生截断、或磁盘当前文件 SHA-256 与提议前置不一致（`precondition_drift == True`），则 `approvable = False`，且 `ApprovalService.decide(decision="APPROVE")` 在服务端硬拒绝批准。
