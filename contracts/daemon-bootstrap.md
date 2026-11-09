# Daemon bootstrap v1 / 可信启动合同（GA B1）

实施依据 ADR-0016。CLI 是本机启动入口，HTTP/UI/渠道不能传 owner、session、identity_epoch 或执行器身份来取得权限。

- `openbot daemon serve --profile-dir <private-directory>`：默认服务端为全新库随机生成 profile/workspace/owner/session；重启读取持久身份。stdout/session metadata 沿用 `profile_id, workspace_id, host, pid, runtime_epoch` 字段，客户端以返回值为准，不依赖测试默认 ID。
- `--profile-id` / `--workspace-id`：兼容显式非授权标签；只在空 profile 创建时选择标签，已有库不匹配则拒绝。不能指定 principal/session/role 或变更已有身份。
- owner/session：随机 128-bit 标识；从 DB 权威行加载，撤销/缺失/歧义/夹具 ID 均拒绝。不把未知库重新视为首次使用，不重新激活 revoked owner。
- profile 0700、安全文件 0600；固定解析后的父目录，缺失父目录逐级 0700 创建，拒绝不安全祖先及 unsafe/symlink/非普通文件/硬链接/错误 owner。错误输出只含固定原因码，不含 token、challenge 或数据库内容。
- 新库身份初始化单短事务，失败不留下部分 policy/owner/session；受限 token 只绑定已加载的 profile 与 owner。重启保留 token 不代表 owner 无需重新验证。
- 每次真实进程启动默认生成新的 128-bit `runtime_epoch`（`ep_<32-hex>`）与 `boot_id`；`ProcessSupervisorService` 通过受保护 `execution_domain.json`（0600）持久化受管 worker/容器归属并在启动阶段执行 `LOCK -> LOAD_IDENTITY -> ISOLATE_OLD_DOMAIN -> RECOVER_LEDGER -> READY`。若旧执行域未能可核验隔离或账本恢复失败，`profile_config.active_runtime_epoch` 置空，`/v1/health` 报告 `status: "NOT_READY"` 并拒绝新任务/操作执行。
- `claim`、`dispatch`、`recover-epoch` 及 `executor_id`、`runtime_epoch`、`fencing_token` 完全归属 daemon 内部；本地 HTTP API（含 `owner_cli`、`webview_readonly`、`feishu_gateway`）对 `/v1/operations/{id}/claim`、`/v1/operations/{id}/dispatch`、`/v1/runtime/recover-epoch` 一律返回 `403 INTERNAL_CONTROL_SURFACE_FORBIDDEN`（或 `CLIENT_ISOLATION_ASSERTION_FORBIDDEN`）。
- 历史幂等查询（`writer.lookup` / `lookup_historical_receipt`）仅证明过去某次请求已提交（`dispatch_permitted: false`）；实时 `claim`/`begin_dispatch` 即使命中相同 `request_id`，也必须重新核验当前取消、授权期限、`runtime_epoch`、策略版本、工作区代数与资源租约，且恢复阶段的状态变更、审计事件与 outbox 写入在同一短事务内原子提交。
