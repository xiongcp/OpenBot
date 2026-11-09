# OpenBot 快速上手指南 / Getting Started Guide (OB-079)

## 中文说明

### 1. 环境准备与本地验证（macOS ARM64 试点）
1. 同步锁定依赖并运行完整验证：`uv sync --locked` 后执行 `.venv/bin/python scripts/verify.py`。
2. 启动受保护的本地控制面守护进程：`openbot daemon serve --profile-dir <dir>`，并通过 `openbot health --profile-dir <dir> --require-daemon` 核验运行态。
3. 任务创建、审批预览与决定、未知结果核对均通过本地认证 CLI：`openbot task create|show|cancel|resume --profile-dir <dir>`、`openbot approval preview|decide --profile-dir <dir>` 与 `openbot operation show|reconcile --profile-dir <dir>`（凭据存于 `0600` 的 `owner_cli.token`，禁止在命令行传 `--token`）。
4. 飞书安全配对（M2）：先在本地发起一次性短 TTL 挑战，远端回传后在本地确认 `tenant_key`/`app_id`/`open_id` 才可激活 owner。

### 2. GA 范围（macOS 15+ Apple Silicon）与延期边界说明
- **GA 目标平台与运行时边界**：GA 仅支持 `macOS 15+ Apple Silicon (Darwin arm64)`；Python Runtime（Python 3.12、venv、锁定依赖与 daemon/gateway）由安装器在 `.app` 外独立安装管理；浏览器同时支持 `managed_chromium`（默认受管 Chromium + Playwright）与 `system_chrome`（系统 Chrome `>= 130`），均强制使用 OpenBot 专用 Profile，不读取个人 Chrome 登录态或 Cookie。
- **授权与密钥策略**：策略允许且在工作区/域名白名单内的只读操作自动获准（`POLICY_ALLOW` 并写入审计账本）；写入、受控执行与可能产生副作用的浏览器动作逐操作人工审批（`APPROVAL`）。API Key 与飞书密钥仅通过设置页专用安全通道写入 macOS Keychain。
- **外部 Beta 缺陷分级（`L4`）与 POST-GA / M4 延期项**：外部 Beta 要求 `S0/S1` 未决缺陷清零；原生桌面 AX（`V1-079/080`）、可验证记忆（`V1-083`）、持久定时触发（`V1-084`）、运行内多写范围授权（`C4`）以及 Windows/Linux/Intel 平台均列为 **POST-GA（M4）**。

---

## English Summary

### 1. Setup & Local Workflow (macOS ARM64 GA Target)
1. Sync locked dependencies and run verification: `uv sync --locked && .venv/bin/python scripts/verify.py`.
2. Start the local control-plane daemon: `openbot daemon serve --profile-dir <dir>` and verify with `openbot health --profile-dir <dir> --require-daemon`.
3. Manage tasks, approvals, and reconciliation via the authenticated CLI: `openbot task create|show|cancel|resume --profile-dir <dir>`, `openbot approval preview|decide --profile-dir <dir>`, and `openbot operation show|reconcile --profile-dir <dir>`.
4. Feishu Pairing (M2): Generate a short-TTL local challenge and confirm the remote candidate (`tenant_key`/`app_id`/`open_id`) locally before activating owner authority.

### 2. GA Scope (`macOS 15+ Apple Silicon`) & Deferred POST-GA Boundaries
- **GA Target & Runtime**: Supports `macOS 15+ Apple Silicon (Darwin arm64)` only; Python runtime is installed outside `.app`; dual-mode browser supports `managed_chromium` (default) and `system_chrome` (`>= 130`), both using dedicated profiles without reading personal Chrome cookies.
- **Authorization & Secrets**: In-scope read operations are auto-authorized (`POLICY_ALLOW`); write, execute, and consequential browser actions require per-operation human approval (`APPROVAL`). Secrets are stored exclusively in macOS Keychain via the dedicated settings channel.
- **Beta Rubric (`L4`) & Deferred POST-GA Scope**: Zero open `S0/S1` defects required for GA sign-off; native AX (`V1-079/080`), verifiable memory (`V1-083`), cron triggers (`V1-084`), multi-write scoped grants (`C4`), and Windows/Linux/Intel platforms are deferred to **POST-GA**.
