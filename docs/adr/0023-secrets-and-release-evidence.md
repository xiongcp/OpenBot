# ADR-0023：Keychain 分区密钥通道、五路脱敏与发布证据绑定

- **状态**：Accepted（2026-11-08）
- **关联任务**：`I2`、`G1`、`K5`、`L1`、`L4`（以及 `V1-015`、`V1-028`、`V1-035`、`V1-036`、`OB-038`、`OB-039`）
- **关联 ADR**：补充 [ADR-0002](file:///Users/admin-1234/Documents/OpenBot/docs/adr/0002-trust-and-effects.md) 与 [ADR-0015](file:///Users/admin-1234/Documents/OpenBot/docs/adr/0015-capability-evidence.md)

## 1. 决策：专用安全密钥通道与分区隔离（`I2`、`G1`）

1. **不透明引用与系统 Keychain 存储**：
   - 数据库、配置文件与设置快照仅允许保存不透明引用（格式：`keychain:<compartment>:<name>`，如 `keychain:provider:openai:default`、`keychain:provider:anthropic:default`、`keychain:feishu:app_secret`）。
   - 真实密钥字节仅存储在 macOS Keychain（`MacOSKeychainCliBackend`，通过 `/usr/bin/security -i` 交互式标准输入写入，严禁出现在子进程 `argv` 中）或守护进程受控的瞬态内存（`inject_ephemeral_secret`）中。
2. **严格按用途分区读取**：
   - `SecretBroker.resolve_for_model_provider(secret_ref, selected_provider)` 强制要求 `secret_ref` 前缀匹配当前激活的 `selected_provider`（如 `openai` 适配器不可读取 `keychain:provider:anthropic:*` 或 `keychain:feishu:*`）。
   - `SecretBroker.resolve_for_feishu_gateway(secret_ref)` 仅允许读取 `keychain:feishu:*`。
   - 当 Keychain 缺失、拒绝访问或秘密已被撤销（`revoke`）时，立即 `fail closed`（抛出不含明文的 `SecretUnavailableError`），严禁回退读取明文配置文件或环境变量。
3. **只写设置通道与 CLI 标准输入**：
   - 本地客户端 API（`/v1/client/secrets/set`、`/v1/client/secrets/status`、`/v1/client/secrets/delete`）仅对 `owner_cli` 作用域开放；查询接口仅返回 `{"configured": bool, "secret_ref": str, "backend": str}`，永不回显密钥内容。
   - CLI `openbot credentials set --secret-ref ...` 仅从 `stdin` 读取密钥值，命令行参数中出现 `--api-key`、`--secret-value`、`--token` 等标志一律拒绝。
4. **Canary 注册与全链路脱敏**：
   - 所有经 `SecretBroker` 写入或读取的密钥自动注册为 Canary 并同步至 `RedactionPipeline`，在 UI 事件、普通日志、模型上下文、Artifact 与诊断包五条输出路径上强制拦截与脱敏。
