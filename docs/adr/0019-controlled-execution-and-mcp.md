# ADR-0019: 受控命令执行、只读 Git/Web 工具与 MCP 隔离边界（GA）

- **状态**: 已采纳（2026-11-08，v1.0.0 GA）
- **关联任务**: `E1`–`E7` (`OB-055`, `OB-056`, `OB-061`–`OB-065`, `V1-031`, `V1-068`–`V1-076`, `V1-081`–`V1-082`)
- **前置 ADR**: ADR-0005, ADR-0006, ADR-0011, ADR-0014, ADR-0017

## 1. 背景与问题

OpenBot GA 需要提供受控代码/命令执行（`exec.run`）、工作区只读 Git 检查（`workspace.git_status` / `workspace.git_diff`）、受控网页抓取（`web.fetch`）以及固定摘要的 MCP 工具生命周期管理，同时严格满足架构不变量：
- 无合格隔离后端时拒绝不可信代码执行，绝不降级为宿主 shell；
- 审批预览必须展示真实命令参数、固定镜像 digest、挂载路径、网络模式与资源上限；
- 所有外部网络出口统一经过 `EgressGuard`；
- 容器回收必须经过真实 `stop/wait/remove` 验证后才可标记 `RECLAIMED`。

## 2. 决策

1. **`exec.run` 受控容器执行（`E1`）**：
   - 仅允许以结构化 `argv` 数组（首项为非空命令名，禁止 `sh -c` / `bash -c` 隐式拼串注入）在固定 `sha256` 摘要的 rootless/受限容器中运行。
   - 默认网络为 `--network=none`、根文件系统 `--read-only`、`--cap-drop=ALL`、`--security-opt=no-new-privileges`，工作区按操作显式挂载并提供 CPU/内存/PIDs/timeout 限制。
   - `exec.run` 始终归类为需要人工审批（`APPROVAL`）的副作用操作；审批预览必须包含 `argv`、`image`（含 `@sha256:`）、`mounts`、`network_mode` 与 `limits`。
   - 当 Docker/容器隔离后端不可用或未通过资格核验时，在派发前直接拒绝（`EXECUTION_BACKEND_UNAVAILABLE`），禁止回退宿主进程执行。
2. **工作区只读 Git 检查与多文件补丁日志（`E2`）**：
   - `workspace.git_status` 与 `workspace.git_diff` 使用固定参数（`--no-ext-diff`、`-c core.hooksPath=/dev/null`、`-c core.fsmonitor=false`）及干净环境变量执行，防止恶意仓库通过 `.git/config` 触发外部命令。
3. **MCP 准入、生命周期与容器回收（`E3`, `E5`）**：
   - 仅允许固定包摘要与显式协议版本的 stdio/容器 MCP，拒绝 `npx`/`uvx`/`pipx`/`@latest` 动态运行器；忽略第三方 MCP server 自报的 `readOnlyHint`/`idempotentHint`。
   - `McpContainerExecutor` 在容器创建前写入 `ContainerIntentLedger`；仅在执行受检的 `stop` -> `wait` -> `remove` 生命周期并获得 `ContainerReclaimReceipt(stopped=True, waited=True, removed=True)` 后才可标记 `RECLAIMED`。禁止接受仅返回布尔值的回调将容器标为已回收。
4. **统一 `EgressGuard` 与 `web.fetch`（`E4`, `E6`）**：
   - `web.fetch` 在发起请求及每次重定向前均通过 `EgressGuard`（`surface="WEB_FETCH"`）校验网络模式（`OFFLINE` 与 `LOCAL_MODEL` 默认拒绝外部抓取）、域名白名单与 DNS 解析后的全量 IP，拒绝回环、私网、链路本地与云元数据地址（`169.254.169.254` 等）。
   - 响应体严格受限于字节上限（默认 64 KiB），转交模型的文本统一附加 `TAINTED_EXTERNAL` 不可信数据标记。
5. **动态工具发布与 Schema 预算计量（`E7`）**：
   - 模型请求仅发布已注册激活（`ACTIVE`）且当前运行配置启用的工具 Schema，并在调用模型前将完整工具 Schema 字节计入离线 Token 预留预算。
