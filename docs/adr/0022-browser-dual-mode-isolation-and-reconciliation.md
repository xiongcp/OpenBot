# ADR-0022：macOS 双模式浏览器（Managed Chromium + System Chrome）、可验证隔离与结果核对

状态：接受分批本地实施，2026-11-07；对应 GA BR-01–BR-08，关联 OB-037/057/058/059/060/061/093/095/096 与 V1-007/013/018/019/077/078。本 ADR 是实施合同；BR-01 仅覆盖 macOS 15+ Apple Silicon 双模式基础隔离、可信 supervisor 与外层网络边界的可行性实证，不单独证明 BR-02–BR-08 全部完成。

## 1. 产品决策与双模式边界

1. **双模式必需（`both`）**：
   - `managed_chromium`（默认）：使用 OpenBot 独立管理的 Chromium（`Google Chrome for Testing` / `chrome-headless-shell`）与 Playwright/CDP 原语，锁定版本与二进制 SHA-256 摘要。
   - `system_chrome`：使用用户系统安装的 `/Applications/Google Chrome.app/Contents/MacOS/Google Chrome`，核验可执行文件存在性、版本与 SHA-256 摘要。
   - **禁止静默模式切换**：当用户或配置指定某一模式而对应二进制缺失、损坏、版本不兼容或沙箱启动失败时，必须 fail closed（返回 `BROWSER_BINARY_UNAVAILABLE` / `BROWSER_LAUNCH_OR_SANDBOX_FAILED`），绝不静默切换至另一浏览器模式或降级 `--no-sandbox`。

2. **专用 Profile 与零个人数据读取**：
   - 两种模式均强制使用 OpenBot 专用根目录下独立的 `0700` `user_data_dir`（如 `<dedicated_root>/managed_chromium/<profile>` 与 `<dedicated_root>/system_chrome/<profile>`），通过 `.openbot_profile.lock`（`0600`，拒绝 symlink）施加跨进程 `fcntl.flock` 排他锁。
   - 严禁读取、复制或解密用户日常 Chrome 目录（`~/Library/Application Support/Google/Chrome`）、Keychain Chrome Safe Storage 凭据或 Cookie。
   - 启动子进程时剥离全部外部代理与凭据环境变量（仅保留 macOS Seatbelt 沙箱编译所需的宿主 `HOME`、`TMPDIR`、`USER`、`LOGNAME`、`__CF_USER_TEXT_ENCODING` 以满足 `network.sb`/`renderer.sb` 的 `DARWIN_USER_TEMP_DIR` 与 `HOMEDIR_AS_LITERAL` 参数匹配），并通过 `--user-data-dir=<user_data_dir>` 与 `--crash-dumps-dir=<user_data_dir>/.openbot_crashpad` 将全部浏览器状态与崩溃转储严格限定在专用目录内，防止触碰用户个人 Chrome 目录。

## 2. 进程监管、Chromium Sandbox 与 macOS 机制边界（BR-01 实测结论）

1. **macOS Seatbelt 嵌套边界实测**：
   - 在 macOS 15+ Apple Silicon 上实测表明：若在外层对浏览器主进程施加 `sandbox-exec`，Chromium 的 GPU / Renderer / Network 子进程在调用 `sandbox_init` 初始化自身细粒度 Seatbelt 沙箱时会因 XNU 禁止嵌套 Seatbelt profile 而失败（`sandbox initialization failed: Operation not permitted`）。
   - 因此，原生 macOS 上必须保持 Chromium 自身多进程 Seatbelt 沙箱启用（Renderer 进程在 `renderer.sb` 下运行，无直接网络套接字与文件系统访问权限），严禁传入 `--no-sandbox`、`--disable-setuid-sandbox`、`--disable-web-security` 或 `--remote-debugging-port`。

2. **无端口 `--remote-debugging-pipe` 控制通道与可信 Supervisor 证明**：
   - OpenBot 通过匿名管道文件描述符（fd 3 / fd 4，`--remote-debugging-pipe`）直接与受控浏览器通信，不开放任何本地 TCP 调试端口（`--remote-debugging-port` 保持禁止），防止本机其他进程附着。
   - 每次会话启动由 `ProcessSupervisorService` 登记主进程 `pid`、`pgid`、`process_start_token` 及全部子进程（Renderer / GPU / Network Utility），生成绑定当前 `runtime_epoch` 与二进制摘要的 `BrowserNativeIsolationProof`。禁止接受调用方传入的布尔值冒充沙箱或网络隔离证明。
   - 会话关闭、超时、异常退出或 daemon 跨 epoch 恢复时，由 `ProcessSupervisorService` 按进程组与登记子进程树执行 `SIGTERM -> SIGKILL` 回收并复核残留 PID 为 0。不声称限制机器上非 OpenBot 启动的其他用户进程。

## 3. 强制外层网络目的地隔离与浏览器内请求方法控制

1. **双层协同防线**：
   - **第一层（外层网络目的地边界 `BrowserLoopbackBoundaryProxy` + Network Service 锁死）**：
     受控浏览器启动时强制注入：
     - `--proxy-server=http://127.0.0.1:<enforcer_port>`
     - `--proxy-bypass-list=<-loopback>`（强制包括 `localhost`、`127.0.0.1`、`[::1]`、内网与链路本地地址在内的所有请求均不得绕过代理）
     - `--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1`（在 Chromium Network Service 层禁用直接 DNS 解析，任何绕过代理的直连尝试直接因 `ERR_NAME_NOT_RESOLVED` 失败）
     - `--disable-quic`、`--force-webrtc-ip-handling-policy=disable_non_proxied_udp`、`--enforce-webrtc-ip-permission-check`、`--dns-over-https-mode=off`（阻断 QUIC UDP、WebRTC 非代理 UDP 与 DoH 绕行）
     `BrowserLoopbackBoundaryProxy` 在建立任何上游连接前独立校验目标主机、端口、解析后 IP（默认阻断 loopback、RFC1918 私网、链路本地 `169.254.0.0/16`、IPv6 环回/唯一本地/链路本地及云元数据地址，除非在受控测试中被显式列入 `allowed_loopback_endpoints`）与 HTTP 方法。
   - **第二层（浏览器内可信 CDP `Fetch.enable` 拦截与 Service Worker 禁用）**：
     由于 HTTPS `CONNECT` 代理只能观测目标 `host:port` 而无法在不明文终止 TLS 的前提下识别加密隧道内的 HTTP 方法，OpenBot 通过受管 `--remote-debugging-pipe` 在页面会话上启用 CDP `Fetch.enable` 与 `ServiceWorker.disable`，在请求发出前拦截导航、30x 重定向、iframe、子请求与 XHR/Fetch，校验 HTTP 方法（只读模式仅允许 `GET`/`HEAD`，阻断未授权 `POST`/`PUT`/`DELETE`/`PATCH`）与站点策略。

## 4. 审批、下载检疫与结果核对（BR-03–BR-08 衔接）

- 策略允许且范围内的只读浏览免人工审批（仍记账并打 `TAINTED_EXTERNAL` 标签）；点击、填表、选择、提交、上传、下载等潜在副作用动作逐次绑定 `BoundElementRef` 与预览哈希审批，派发前复验。
- 下载文件强制进入专用检疫目录并计算 SHA-256 与大小，禁止自动执行。
- 动作超时或断连进入 `UNKNOWN` / `RECONCILING`，禁止盲目自动重放点击或表单提交。
