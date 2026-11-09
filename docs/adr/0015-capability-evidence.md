# ADR-0015：能力接线与资格证据

状态：接受本地实施，2026-11-06；对应 GA A1/A4、V1-001/002/004/040/041/046。产品决策沿用用户确认的 GA 计划，不改变运行时权限。

实现文件存在、入口已接线、合成验证、原生资格与真实外部服务分别记录。`docs/capability-audit.json` 是人工核查过的入口/模块/证据缺口清单，生成器只核对受控仓库文件存在，不 import、不执行模块，也不由文件存在推断接线或资格。接线结论须注明定位和盲区。

`scripts/generate_public_status.py` 从该审计清单生成 `docs/project-status.json` 和 Markdown；CI 比较生成内容，缺文件、缺维度、未知状态和直接提升 VERIFIED 均失败。当前 A1 生成器只输出 NOT_WIRED / WIRED_UNVERIFIED，qualification=NOT_RUN；不能提升为 GA VERIFIED。L1 后续接入按候选 SHA、制品 hash、平台、模式和完整日志验证的 release aggregator 后才能开放提升，不能凭调用方 boolean 或 NATIVE 标签放行。

旧 `project-status.json` 保存为 `docs/history/project-status-16aac6d.json`。它的 VERIFIED/QUALIFIED 只保留为历史声明，不导入新候选。无 DDL 或运行时通信变更；本地静态状态文件 schema_version 由 1.0 改为 2.0，旧消费者必须拒绝未知 schema，官网本批同步当前范围。所有 OB/V1 编号和原状态保留。

GA 范围：macOS 15+ Apple Silicon；managed Chromium/Playwright 与 system Chrome 均需专用 profile 和 BR-01 真实隔离证据；Python/venv/依赖由安装器在 .app 外管理；AX、记忆、定时为 POST_GA。文件清单和静态接线审计不能替代 BR 原生门禁、签名安装或 LIVE_EXTERNAL。
