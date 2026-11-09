# ADR-0021：独立 Managed Python Runtime、包内资产与升级恢复

- **状态**：Accepted（2026-11-08）
- **关联任务**：`I1`、`I3`、`I4`、`I5`、`I6`、`I7`（以及 `V1-029`、`V1-030`、`V1-031`、`V1-033`、`V1-034`、`OB-068`、`OB-072`、`OB-073`）
- **关联 ADR**：补充 [ADR-0003](file:///Users/admin-1234/Documents/OpenBot/docs/adr/0003-daemon-lifecycle.md)、[ADR-0006](file:///Users/admin-1234/Documents/OpenBot/docs/adr/0006-storage-migrations.md) 与 [ADR-0011](file:///Users/admin-1234/Documents/OpenBot/docs/adr/0011-v1-macos-first-scope.md)

## 1. 背景与已确认产品决策

1. **`.app` 与 Python Runtime 分离**：用户已明确确认，Python Runtime、虚拟环境（`venv`）及所有 Python 依赖由安装器在 `OpenBot.app` 包外独立安装和管理；严禁将 Python 解释器、`venv`、`site-packages` 或 `.whl` 打包进 `.app`，同时严禁要求普通用户手工配置系统 Python、`uv` 或仓库源码 checkout。
2. **包内合同与迁移资产自包含**：守护进程（`openbot daemon serve`）与诊断工具（`openbot doctor`）在独立 wheel 安装环境下运行时，必须通过 `importlib.resources` 读取打包在模块内的 JSON Schema 合同（`contracts/*.schema.json`）、数据库迁移脚本（`db/migrations/*`）、组件锁文件（`components/locks/*.json`）与运行时资产清单（`packaging/runtime-assets.json`），不依赖源码仓库目录结构。

## 2. 决策

### 2.1 外置版本化 Runtime 目录与清单校验（`I1`）
1. **目录布局**：外置 Runtime 安装于受限用户目录（默认 `~/Library/Application Support/OpenBot/runtime/versions/<version>/`），权限强制 `0700`，拒绝软链接（symlink）、路径穿越（`..`）与非当前用户写权限。
2. **签名与哈希清单**：安装器在解包或激活版本前校验清单（`runtime-manifest.json`）中全部构件（Python 3.12 Apple Silicon 构建、锁定 wheel、内置 MCP 受控脚本及非包资产）的 SHA-256 摘要与版本/架构（` darwin_arm64`）；任何缺失、篡改或静默首次下载均被拒绝（`SILENT_FIRST_USE_DOWNLOAD_FORBIDDEN`）。
3. **`.app` 捆绑包审计**：`PackagingBundleAuditor.audit_bundle_directory()` 除拒绝 `.env`、`.sqlite`、`.key`/`.pem` 外，强制扫描并拒绝任何 Python 解释器二进制、`pyvenv.cfg`、`site-packages` 或 `.whl` 进入 `.app`（`BUNDLE_CONTAINS_PYTHON_RUNTIME_FORBIDDEN`）。

### 2.2 `launchd` 用户代理与可信实例身份（`I3`）
1. **单会话用户级服务**：仅允许 `user_session` 级 `launchd` Agent（`~/Library/LaunchAgents/com.openbot.user-daemon.<profile_id>.plist`），禁止系统级 `LaunchDaemons` 或由 Tauri WebView 直接拉起未受监管的守护进程。
2. **工作区与 Profile 绑定**：启动参数显式传递并绑定 `--profile-dir`、`--profile-id` 与 `--workspace-root`。
3. **就绪判定（Ready Contract）**：守护进程就绪不仅要求 `/v1/health` 返回 `200 OK`（且 `status == "ok"`），还要求客户端控制面快照路由（`/v1/client/settings` 与 `/v1/client/runs`）可正常响应。
4. **防 PID 复用误杀**：`stop_daemon()` / `restart_daemon()` 在向记录的 PID 发送信号前，必须核验目标进程的可信实例身份（核对 `daemon.lock` 中的 `pid` / `runtime_epoch` 以及进程命令行参数包含 `openbot` 与目标 `profile_dir`）。若 PID 已被无关进程复用，严禁发送信号，仅清理陈旧会话文件。

### 2.3 一致性备份、升级事务与回滚（`I5`、`I6`、`I7`）
1. **升级事务步骤**：验证候选签名/哈希与防降级 → 排空或阻断新派发 → 执行包含 WAL 与受保护 Artifact 的一致性在线备份（不导出明文 Keychain 秘密）→ 应用迁移 → 启动候选并校验健康与客户端快照 → 原子切换激活版本并写入升级日志（`upgrade_journal.json`）。
2. **崩溃与失败回滚**：切换任意阶段失败或收到 `SIGKILL` 后重启，可从 `upgrade_journal.json` 与已验证备份安全恢复；保留所有 `UNKNOWN` 操作与 `CONSUMED` 审批状态，不自动重放未决外部副作用。
