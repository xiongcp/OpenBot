# ADR-0018: 任务完成语义与可核验证据绑定（GA）

- **状态**: 已采纳（2026-11-08，v1.0.0 GA）
- **关联任务**: `D4` (`OB-018`, `OB-070`, `V1-009`)
- **前置 ADR**: ADR-0002, ADR-0014, ADR-0017

## 1. 背景与问题

在早期原型中，模型一旦输出最终文本即被笼统归类为 `SUCCEEDED`（或仅按是否存在工具返回区分 `DIAGNOSIS` 与 `CHAT`），缺少对“目标已验证完成（`GOAL_MET`）”、“目标未达成（`GOAL_NOT_MET`）”、“需要用户补充输入（`NEEDS_USER_INPUT`）”和“完成但未经工具核验（`UNVERIFIED`）”的显式区分；同时需要防止当任务仍存在 `UNKNOWN` 或 `FAILED` 操作时将结果伪装为已验证达成。

## 2. 决策

1. **四态完成校验状态（`verification_status`）**：
   - `GOAL_MET`：任务目标已达成，且必须绑定本轮运行产生的可核验证据引用（`operation:<id>`、`artifact:<id>` 或 `task:<id>`，在 `AgentRuntime` 中必须来自本轮真实完成的 `TOOL_RETURNED` 操作与产物）。
   - `GOAL_NOT_MET`：模型或运行时确认当前目标未达成（对任务状态映射为 `PARTIAL` 或 `FAILED`，不宣称目标已完成）。
   - `NEEDS_USER_INPUT`：缺少必要上下文、范围或用户澄清，需用户补充输入后继续。
   - `UNVERIFIED`：纯文本回答或未产生可核验工具证据的结论（如纯 `CHAT` 问答），显式标记为 `UNVERIFIED`，不得宣称已通过工具核验。
2. **禁止掩盖失败或未知副作用**：
   - 当任务存在 `UNKNOWN` 操作时，禁止提交完成结果（必须保持 `RECONCILING`）。
   - 当任务存在未恢复的 `FAILED` 关键写/执行操作且未产生后续成功核验时，禁止将 `verification_status` 标为 `GOAL_MET`。
   - 模型自由文本本身永远不能充当 `source_refs` 证据。

## 3. 后果与兼容性

- `OutcomeSubmission` 与 `verify_outcome` 保持向后兼容默认推导：当 `source_refs` 含已核验操作/产物引用且 `terminal_state == "SUCCEEDED"` 时推导为 `GOAL_MET`；无操作证据的纯 `CHAT` 推导为 `UNVERIFIED`；`PARTIAL` 推导为 `GOAL_NOT_MET`。调用方亦可显式传入 `verification_status` 并接受服务端强制校验。
