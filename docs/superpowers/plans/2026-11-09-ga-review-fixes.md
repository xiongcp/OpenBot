# GA 审查 R01–R16 修复实施计划

> **For agentic workers:** Use subagent-driven development with isolated worktrees. 本轮用户禁止提交与推送；只提供补丁、测试和本地证据。

**Goal:** 修复已确认的 16 项问题，每项都有回归和可复核结果。
**Architecture:** 沿用服务端可信身份、统一 Broker 和短事务。集合读取逐文件授权，审批输出统一脱敏，checkpoint 绑定具体调用。真实执行域/后端/Provider/通知在 daemon 入口装配，无法核验时拒绝运行。
**Tech Stack:** Python 3.12、SQLite、Tauri 2、原生浏览器与受控 MCP；新增 API 用 Context7 官方资料核对。
**Spec:** docs/reviews/ga-main-2026-11-09.md（用户已明确批准按其修复方向执行）。

## Global Constraints

- 仅 macOS 15+ Apple Silicon GA；managed Chromium 与 system Chrome 双模式，专用 profile。
- 不提交、推送、发布、修改远端、发送第三方消息或使用用户真实密钥。
- 写/执行/浏览器潜在副作用逐操作审批；未知结果不自动重放；CONSUMED 不复活。
- 每项先复现失败，再最小修复；不得删测试、降低隔离、伪造回收或资格。
- 共享公共 schema、状态机、安全策略先更新 ADR/合同，再由主审集成。

## Review Focus

- 根目录、嵌套路径和符号链接下的集合读取必须一致执行 DENY。
- 审批 JSON 的每个新旧字段及后续事件均不得含注册秘密。
- 崩溃发生在 checkpoint/propose/dispatch/result 任一窗口时不得错配结果或重放副作用。
- 无凭据/无后端/重启后的默认启动行为应明确可用性，不能只测手动注入路径。
- 受控 HTTPS、Provider、飞书入口必须保留出口/身份/预算/幂等边界。

## Task 1：权限与恢复（R01/R03/R13；主审集成共享 Runtime）

文件：agent_runtime.py、tools/workspace/read.py、application/operations.py、policy/approvals.py；新增 tests/integration/test_ga_review_runtime_security.py。
- [ ] 测试根目录 search 不得读取 private/**，正常允许文件可读。
- [ ] 测试两个连续调用在第二个 propose 前崩溃，不得以第一个 artifact 补第二个 call_id。
- [ ] 测试跨 Python 进程重启使旧审批明确失效，并可重新生成安全审批。
- [ ] 先记录 RED；逐文件 policy callback、持久化 call/operation 关联、恢复审批失效；记录 GREEN。

## Task 2：桌面与输出（R02/R05/R10/R16；独立 agent）

独占文件：adapters/local_api/client_routes.py、apps/desktop/ui/app.js、onboarding.js、index.html、src-tauri/permissions/control.toml；新增 tests/integration/test_ga_review_client_security.py 和 Node 回归。
- [ ] 整个审批响应无 canary（exec/browser/target_path/diff 等）。
- [ ] 修改普通字段后 DENY 与 TTL 保持；所有界面提供的凭据选项可通过命名空间校验。
- [ ] 新密钥命令具有限定窗口 capability，未授权命令继续拒绝。
- [ ] RED→GREEN；不通过保存真实 Keychain 或发送消息验证。

## Task 3：真实执行域与 HTTPS（R04/R07；独立 agent）

独占文件：tools/executors/supervision_port.py、browser/network_policy.py、browser/session.py、tools/mcp/container_executor.py、container_read.py；新增 tests/integration/test_ga_review_execution_boundary.py。
- [ ] 持久 create-intent 与实际所有权绑定；空/缺失清单不能证明未知旧域已清理。
- [ ] 容器 cleanup 必须真实 inspect/stop/wait/remove 并复核，不用模拟布尔值作为生产证据。
- [ ] 受控 HTTPS CONNECT 可用且仍约束主机、方法、审批；允许读取与未审批写的回归。
- [ ] RED→GREEN；定义 supervisor/runner 工厂接口供主审接线。

## Task 4：Provider 与窗口（R08/R11/R12；独立 agent，主审集成 CLI/设置）

独占文件：application/runtime_factory.py、providers/anthropic.py、providers/ollama.py、providers/openai_compatible.py、providers/stream_transport.py、application/context_window.py；新增 tests/integration/test_ga_review_provider_factory.py。
- [ ] 无 stdin 时可由配置 endpoint/provider/secret_ref 构建；保存凭据后无需重新输入两套密钥。
- [ ] 临时凭据不依赖额外 Keychain 条目；真实 Anthropic transport、本地来源证明适配器均有正常工厂分支。
- [ ] 未知 alias 的短请求可发出，小窗口/长结果/长任务预算与压缩一致。
- [ ] RED→GREEN；loopback 假服务验证实际 transport，不用商用凭据。

## Task 5：生产装配与飞书（R06/R08/R09；主审集成，P1 安全修复之后）

文件：cli.py、agent_runtime.py、client_state.py、application/feishu_ingress.py、services/feishu_gateway/.../outbound.py、live_gateway.py；合同与 ADR 同步。
- [ ] 合法设置支持实际 Provider 与工具开关，只发布已装配且可用工具。
- [ ] 正常 daemon 工厂装配 exec/web/browser/MCP 与 supervisor 生命周期。
- [ ] 飞书权威事务产生通知 Outbox；受限 gateway 投递和 SDK card callback 转发形成闭环。
- [ ] 通过正常 daemon 入口、合成模型/通道服务做任务与重启回归；保留审批、出口与幂等约束。

## Task 6：默认验证修复（R14/R15；主审）

文件：application/mvp_regression.py、tests/unit/test_skills_loader.py、validation/verify_components.py 及协议兼容性依据。
- [ ] 正向 skill 使用实际 hash，错误 hash 仍拒绝。
- [ ] 记录 NOT_READY 的兼容性增量；验证冻结基线与仅允许的精确变化，禁止泛化放行。
- [ ] 运行各项相关测试、Node、ruff/mypy、合同/设计检查、Git 跟踪测试与未跟踪副本全量扫描，分别报告。

## Task 7：整体验证与审阅

- [ ] R01–R16 映射到测试命令、RED/GREEN、证据层级与未验证项。
- [ ] 独立审阅安全语义和默认入口；修复有效反馈。
- [ ] 检查 diff、依赖锁与机密；原有副本完整保留。
- [ ] 交付本地可审查修改和报告，不执行 commit/push，也不宣称外部门禁通过。
