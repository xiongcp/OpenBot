# OpenBot GA 审查修复（2026-11-09）

当前目标：执行 docs/reviews/ga-main-2026-11-09.md 的 R01–R16；用户已确认按报告修复，每项回归，先 P1 权限/脱敏/恢复，再生产接线。
授权：仅本地修改、测试、文档；不提交、不推送、不合并、不发布、不改远端、不发送第三方消息。保留原有未跟踪副本。
基线：main@49cbd7a；原审查报告保持历史事实，不将本地测试等同 GA 资格。

1. [complete] 计划与独立工作区；按文件归属分派测试先行的小批任务。
2. [complete] R01/R02/R03/R04/R05/R13：权限、脱敏、结果绑定、真实旧域回收和审批失效。
3. [complete] R06/R07/R08/R09/R11/R12：生产工具/Provider/凭据/飞书接线与受控 HTTPS。
4. [complete] R10/R14/R15/R16：IPC、正向夹具、合同基线、凭据前缀回归。
5. [complete] 集成验证、独立审阅、diff/机密检查与 R01–R16 证据矩阵。

约定：共享 agent_runtime.py / cli.py / client_state.py / contracts 由主审集成；agent 在独立 worktree 提供补丁，不提交。
实现方案：沿用现有 Broker、审批和 UNKNOWN 语义，修复真实入口与安全边界；不通过放宽策略或布尔值声明资格。
决策：审查报告的修复方向已获得明确执行授权，不重复要求用户批准相同方案；若技术选择影响产品范围，先记录并继续独立工作。
验证：每项 RED→GREEN，相关回归，再全量；UNIT/SYNTHETIC/NATIVE/LIVE_EXTERNAL 分开记录。

---
## 以下为历史计划，当前阶段与授权以上方 2026-11-09 为准

# OpenBot GA 本地实施（2026-11-06）

当前目标：按 `/Users/Zhuanz/Documents/Codex/2026-11-06/referenced-chatgpt-conversation-this-is-an/outputs/OpenBot-GA` 新版任务卡推进；05 原文仅追溯。
本轮授权：仅本地实现、测试、文档；禁止提交、推送、合并、发布、远端设置与第三方消息。下方 11-05 授权和范围仅为历史，不适用于本轮。
产品决策：macOS 15+ ARM；managed Chromium/Playwright + system Chrome，专用 profile；Python/venv/依赖在 .app 外；策略允许的范围内只读免人工审批，写/执行/浏览器副作用逐操作审批，密钥专用通道。

## 当前批次

1. [complete local scope] A0/A2：平台探针、Rust fmt 与核对枚举已修复；远端同候选 CI、原生 UI 往返仍未验证，卡片不标 DONE。
2. [complete local scope] A1/A3/A4：入口审计、保守状态生成、官网真实测试、本地 CI 和历史文档说明已落地；只读审阅 P2 缺维度校验已 RED→GREEN 修复。
3. [complete local scope] B1/B2：ADR-0016、随机持久身份和私有 profile 守卫已接线；17 项专项通过，完整验收/GA 状态不推定 DONE。
4. [in_progress] B3–B5：可信 epoch/旧域回收、内部管理入口与恢复事务；前置就绪后优先 BR-01 原生双模式隔离有界验证。
5. [pending] 继续新版 GA DAG 的独立就绪任务；缺签名/租户/原生资格只阻塞受影响门禁。

验证：失败用例 RED→GREEN、相关回归、diff/机密检查；区分 UNIT/SYNTHETIC/NATIVE/LIVE_EXTERNAL；未经完整验收不更新 GA DONE。
保留全部 OB/V1/A–L/BR ID、用户改动与未跟踪文件。凭据不进入文件、日志、模型或证据。

## 当前发现与偏离

- B1/B2 本地范围已验证，证据见 docs/evidence/ga-b1-b2-2026-11-06.md。独立审阅的两个父目录问题已 RED→GREEN；固定 epoch、模拟 supervisor 隔离字段与外部管理入口仍待 B3/B4，不能由 B2 推定通过。

- 全量 pytest 包含用户未跟踪副本，6 项失败保留；不删除、不放宽、不忽略。B1/B2 最终 619 passed / 6 failed / 38 skipped，其余七项 PASS；命令见对应证据文档。
- 当前没有发布候选；全部公开能力 NOT_WIRED/WIRED_UNVERIFIED，qualification=NOT_RUN。L1 聚合器实施前不开放 VERIFIED。
- Final review: one read-only independent reviewer; one P2 fixed with 12 RED-to-GREEN cases. Deferred minor: existing Rust 8 evidence limit vs public schema 10; H2 follow-up.

- 本地 HEAD/origin-main 均为 16aac6d；远端 API 亦返回同 SHA。
- 工作区原有 13 个未跟踪的“2”副本，不读作权威实现，不清理。
- 本次只留工作区 diff，不执行历史计划中的 commit/push/发布步骤；不建立会隐去用户未跟踪文件的新基线。
- OpenViking Experience 查询无匹配；计划目录为实施事实源。
- 技能缓存 planning-with-files 3.28.0 路径缺失，已读取现存主机版本；workflow 已确认为 .github/workflows/pr.yml。

---
## 历史计划（保留，以下授权与状态不代表本轮）

# OpenBot v1.2 实施计划

目标：保留 OB-001 至 OB-096，按依赖实施到 M3；任务完成须有正向、负向和所需真实环境证据。

## 当前范围与顺序

### 2026-11-05：macOS 客户端、配置热更新与工作流透明性

用户新增范围：中英双语 Agent 客户端、配置热更新、Skill/MCP 因果执行图、参考 Hermes 的飞书接入。保留 OB-001—096，用 OB-008/047/056/066/075/081/082/083 追踪本轮工作。

1. [complete] 已核对代码、PDF 与官方来源，完成双语设计、执行图与独立建设者审阅；用户已确认按此实施。
2. [complete] Git 敏感文件忽略规则：失败回归与完整验证通过，65f8666 已推送，远端 SHA 与 contracts CI 成功核对。
3. [in_progress] 真实模型 → 核心审批 → 隔离 MCP → 双语产物链路已成功；飞书 token/bot/discovery 已通过，真人收消息已匹配；配对后的共享 Task/执行图待验证。凭据只在进程内存。
4. [in_progress] 执行 docs/superpowers/plans/2026-11-05-agent-client.md；每项失败回归、相关验证、commit、push、远端/CI 核对。

本轮授权覆盖常规本地实现与测试、修复分支的原子提交和 push；覆盖旧计划“不推送/不使用测试凭据”的限制。未授权自动合并 main、正式发布、部署或任意第三方消息。真实密钥不得写入任何仓库文件、日志、证据或普通诊断。

1. M0 第一批：OB-001—005、OB-089。核对范围、信任与生命周期，建立最小 Python 3.12 工具链和分阶段组件门禁。
2. M0 第二批：OB-006—010、OB-090。严格 JSON / Draft 2020-12 / RFC 8785、配置、错误、可重复故障夹具。
3. M0 第三批：OB-091。真实临时 SQLite 与 mock 效果的 claim / dispatch 崩溃矩阵；不改正式 23 表基线。
4. M1：先 OB-092 与 OB-093，随后持久化、审批、策略、受控工具、本地 API，最后 OB-029 正式集成。
5. M2 / M3：按 DAG 实施可独立验证部分；真实租户、模型、隔离或原生平台缺失时记录最小阻塞条件，继续其他就绪工作。

## 验证方法

- 每项先读完整任务卡和 component_refs / reuse_type / reuse_notes；只引入本阶段必要依赖。
- 有行为改动先写失败测试；运行相关测试、完整当前测试集及原设计检查。
- 公共合同、migration、锁与策略先记录 ADR；证据写 docs/evidence 与 evidence/implementation。
- 未经真实验收的能力不启用；单元 / mock / 原生 / 真实服务分别报告。
- 所有初始设计文件当前均为未跟踪文件，保留其原始内容与清单；不创建基线提交掩盖用户现有状态。

## 状态

- [complete] 只读盘点与 M0 第一批本地实现；三 OS 实测待环境
- [complete] 标准合同、故障夹具与协议 PoC 本地验证
- [in_progress] M1 SDK / 隔离先行验证和正式集成
- [complete] OB-011/012/013/014 本机持久化与 Task 状态机/OutcomeVerifier 验收；上游三 OS 门禁未闭合，保留 VERIFIED
- [complete] M1 本地可实施任务全部落地并通过验证（OB-011—025、OB-028—046、OB-081、OB-092—093）
- [complete] M2 与 M3 全部可本地实施任务落地并通过验证（OB-048—056、OB-094、OB-026、OB-057—069、OB-072、OB-075—080、OB-095—096），生成完整 MVP 验收与风险/阻塞登记报告

## 已知错误与处理

- 2026-11-05：默认沙箱阻止 Git 写 ref，已使用授权的提升工具成功创建修复分支；完整验证的 loopback bind 被沙箱拒绝，改在授权环境重跑，不改测试断言。
- 2026-11-05：设计检查要求根 diagrams 保留原 7 张基线图；新增图移至 diagrams/client，不放宽原基线检查。一次文档补丁上下文不匹配，重新定位后成功应用。

- 首次任务读取假设 backlog 是对象，实际为数组；已更正为直接遍历数组。未改变设计内容。

## 约束

不推送、不部署、不发布、不发送第三方消息、不安装系统服务，不读取或使用用户真实凭据。

## English Summary

Goal: Implement OpenBot v1.2 through M3 following the 96-task DAG in `tasks/backlog.json`, reading `component_refs`, `reuse_type`, and `reuse_notes` for each task, writing failing RED tests before minimal implementation, running full M0/M1 verification (`scripts/verify.py`), maintaining bilingual documentation, and committing/pushing each completed task without leaking credentials.
