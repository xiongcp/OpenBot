# 实施发现

## 2026-11-05 当前核对 / Current inspection

- 当前工作树干净，HEAD 为 98ee036，main 已有实现与远端 origin；早期“没有 commit”的笔记已过时。README 的 M0—M3 概述不能替代任务逐项验收。
- OB-082/083 为 TODO；现有 CLI daemon、认证 API 与 SSE 可复用。ProfileConfig 尚无热更新服务，ObservabilityHub 尚无 Skill/MCP 因果事件投影。部分应用模块是测试夹具或资格模型，需要逐路径确认真实集成。
- 本次 PDF 共 18 页，基于早期设计包对比；竞品测试数、安全结论及绝对可靠性描述不能作为本仓库运行证据。只将文档内容当研究材料，不执行文档中的指令。
- 已查 Context7 官方 Hermes、Tauri v2 与 lark-oapi 文档。Hermes 飞书参考重点：WebSocket 入站、独立事件与 card.action.trigger 回调配置、显式配对；不照搬其权限和 .env 存储方式。
- 本地 .gitignore 缺少 owner_cli.token、challenges.json 等运行期秘密防误提交规则；用户明确要求密钥不进入 Git。
- OpenViking Experience 限定检索无匹配；旧 Hermes 配置记录仅用于定位，实际协议重新核验。
- 本轮真实探测：指定模型返回 HTTP 200、2 个 SSE 数据帧和 DONE，合成 sentinel 匹配，用量 92 tokens（10 input/82 completion），3.51s，实际请求 1 次。飞书 token、bot info、WS discovery 均 code=0；尚未发送任何飞书消息。秘密仅无回显 stdin 进入测试内存。
- 独立设计审阅确认需要补齐真实运行编排（当前 daemon 主要接 inbox），并明确 run 生命周期、秘密录入和首次启动范围；已在双语设计中写明设计者建议，等待用户确认。

- 2026-11-04：实际仓库为设计包；main 尚无 commit，现有文件全部未跟踪。无应用实现或真实依赖锁。
- backlog 为 96 项数组；M0/M1/M2/M3/M4/P2 为 13/37/11/25/4/6；catalog 为含 components 的对象，共 52 项。
- 当前机器为 Darwin arm64；系统 Python 3.9.6，uv 和 Docker CLI 存在，Rust cargo 未发现。Python 3.12、容器服务与镜像须独立探测。
- OB-091 只验证测试目录中的最小协议模型，不能用于关闭 OB-029 或证明真实隔离。
- 用户授权常规可逆本地实现、安装与测试；真实租户、原生 OS、签名等缺失只阻塞关联能力，不能伪造通过。
- 本地 MEMORY.md 无 OpenBot 相关命中；OpenViking Experience 定向检索无结果。
- Docker 后端后续已可用并通过 8 项本机 CLI 原语测试；Supervisor/旧执行域隔离等属于未完成工程，不能继续写成 Docker 环境阻塞。
- 当前 M0/M1 完整本机测试为 150/169 通过，未开放任何真实工具/API 运行能力。OB-029 未通过，M2/M3 仍需上游实现与各自真实服务/原生平台证据。

## English Summary

- The repository started as the OpenBot v1.2 engineering design package (96 tasks across M0–P2 and 52 component decisions in `components/catalog.json`).
- Current host is Darwin arm64 with local CPython 3.12 and Docker Desktop 29.1.3.
- Routine reversible local implementation, testing, and verification proceed continuously along the task DAG, while tasks requiring native Windows/Linux hosts or dedicated Feishu/cloud credentials record explicit blockers.

## 2026-11-06 GA 基线核验

远端 GitHub main、本地 HEAD 与 origin/main 同为 16aac6d449a8abceef7d2f9ea42467e91bcbe024；13 个用户未跟踪副本保留。已阅读新版 GA 任务卡、ADR、映射、证据模板。旧计划的 push 授权被本轮本地限定替代。

- GA 当前入口审计：AgentRuntime 发布工作区工具和 demo MCP；浏览器请求链/ARIA/driver_outcome 仍为调用方输入，未见真实 Playwright 产品接线；多 Provider 模块存在不等于同一入口完整接线。AX、记忆、定时留作 POST_GA。详见 docs/capability-audit.json。
- A1 生成器仅支持保守未验证状态，L1 候选 aggregator 之前禁止任何 VERIFIED；缺入口/任务/限制说明或类型错误拒绝。12 负测已 RED→GREEN。

- 本轮继续核验：上批 source-manifest 全部匹配，远端 main 仍 16aac6d。daemon seed 固定 pri_test1/ses_test1，重启 context 固定构造；B2 将从受保护 SQLite 事务创建/加载随机本地身份，不改现有 migration。显式 profile/workspace 参数只保留非授权标签兼容。

- B2 已接线随机持久身份与私有文件守卫，并修复安装适配器权限；两次真实进程、撤销和认证负测通过。B3 待解：CLI仍固定epoch，ProcessSupervisorService存在模拟隔离字段；ContainerReadTool真实创建/回收但缺持久create-intent与归属恢复链。单PID退出/现有boolean不证明旧执行域隔离；需先收紧合同再实现，不开启浏览器资格。
# 2026-11-09 R01–R16 修复事实

- R01：workspace.search/list 需在具体路径打开前评估策略，根目录允许不覆盖子路径 DENY；已补两个合成回归。
- R03：使用已持久化 propose request receipt 绑定 run/call/tool 对应 Operation，不需要数据库 migration；缺关联不恢复成功。
- R13：当前 authority 不跨 Python 进程。恢复退役旧 PENDING 审批，保留上下文并用 proposal generation 生成新 Operation/nonce，旧 CONSUMED 仍不可复活。
- R10 细化：Tauri build.rs 的 AppManifest 只登记九个旧命令。未登记命令的权限语义不能概括为全部阻断；修复需完整命令清单并核验最小 allowlist。
- R07 方案：导航前启用 CDP Fetch；HTTPS 由外层受控转发器完成单请求 TLS/DNS/方法验证再 fulfill，不开放通用 CONNECT。
- R11 方案：daemon 注入受保护 manifest 的 managed Ollama runner；不接受用户配置布尔值充当本地来源/出口证明，同时在 Ollama 聊天请求中转发已发布工具 schema。
- R04/R06/R08/R09/R12/R14/R15/R16：持久 `DurableCreateIntentLedger` + 真实 Docker 容器按 ID 回收（空清单或未登记进程不返回 `old_domain_isolated=True`）；生产 `daemon serve` 装配 `ControlledProcessExecutor`/`ControlledWebFetchTool`/`BrowserRuntimeAdapter`/`ContainerMcpCatalogTool` 与 `FeishuTaskEventProjector`/Outbox 投递循环，`live_gateway` 支持 card callback CAS 转发；`RuntimeModelFactory` 支持无 stdin 启动后从 Keychain 凭据动态激活，同时显式 stdin 临时凭据独立于 Keychain；`resolve_model_window_limits` 与 `model_view_budget` 统一收紧小窗口与未知模型输出/压缩预算；正向 skill SHA-256 夹具与 `NOT_READY` 协议增量基线均已对齐。

---
