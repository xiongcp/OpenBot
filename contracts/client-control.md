# Client Control v1 / 客户端控制 v1

GA 可信启动与身份来源见 `daemon-bootstrap.md` / ADR-0016；客户端读取实际 profile/workspace，不依赖测试种子 ID。持久审批与 epoch 恢复按 B2–B9 分批验收，设置/界面存在不证明已满足这些门禁。

All routes require existing profile-bound authentication and loopback/Host/Origin checks. 配置写入、运行启动和审批决定仅 owner scope；查询允许已授权只读 scope。

- `GET /v1/client/settings` → `{revision, config}`; config contains `locale`, `model`, `mode`, `max_steps` (1–200), `workspace_tools` (`OFF`/`READ`/`READ_WRITE`, default `READ`, ADR-0014), `skill_enabled`, `mcp_enabled`, `feishu_enabled`, and optional `approval_ttl_minutes` (5–10080, default 1440) and `policy_rules` (`ALLOW`/`DENY` path/tool rules, ADR-0017). ADR-0024 adds `provider` (`openai`/`openai_compatible`/`anthropic`/`ollama`), nonsecret `endpoint` (HTTPS or loopback HTTP; no credentials/query/fragment), opaque `secret_ref`, optional positive integer `context_window_tokens`/`max_output_tokens` (output below context), `browser_mode`/`browser_allowed_domains`, and `exec_enabled`/`web_fetch_enabled`/`browser_enabled`/`git_tools_enabled`/`todo_enabled` (default false). Settings contain no secret values or isolation attestations. Older records receive conservative defaults. Disabling a tool takes effect immediately; enabling applies to a new task.
- `POST /v1/client/settings/preview` body `{expected_revision, config}` → `{expected_revision, preview_hash, config, changes, activation}`.
- `POST /v1/client/settings/apply` returns the whole preview envelope (`preview_hash`, `changes`, `activation`) plus `confirm:true`; identical re-delivery uses Idempotency-Key. Stale revision/hash → 409; invalid config → 400; owner failure → 403. Effective settings and audit event commit atomically.
- `GET /v1/client/runs` → `{runs:[{task_id, goal, state, version, run_id?, config_revision?, updated_at}]}` (max 100, owner/session scoped).
- `POST /v1/client/tasks/{task_id}/start` → persisted run receipt; same active Task cannot start twice.
- `GET /v1/client/tasks/{task_id}/trace?after_seq=N` → `{task_id, run_id, events, last_seq}` (max 128); unknown task/owner → 403, invalid cursor → 400, expired cursor → 410 with snapshot instruction. No tools execute on GET.
- `GET /v1/client/approvals` → redacted pending approval previews (`preview_hash`, `files`, `approvable`, `unapprovable_reason`), owner scoped.
- `GET /v1/client/health` → independent runtime/credentials/executor/gateway availability, no secret values.

事件字段 / Trace DTO: `schema_version:"1", event_id, global_seq, task_id, run_id, parent_event_id?, kind, occurred_at_ms, config_revision, data`.
Kinds: `RUN_STARTED`, `SKILL_LOADED`, `MODEL_REQUESTED`, `MODEL_RETURNED`, `TOOL_PROPOSED`, `POLICY_ALLOWED`, `WAITING_APPROVAL`, `TOOL_DISPATCHED`, `TOOL_RETURNED`, `OUTCOME_VERIFIED`, `RUN_FINISHED`, `RUN_INTERRUPTED`, `RUN_CLOSED`.

`RUN_CLOSED` 由 `finish_run` 与 checkpoint 退役在同一短事务写入：它携带最终 `status`（终态或 `INTERRUPTED`）与 `finished_at_ms`，并把 `agent_run` 从检查点移到 `last_agent_run`。运行槽位只属于仍然存活的 run；被中断、被拒或预算耗尽的运行结束后必须释放，否则画像内其他任务永远得不到 `ONE_ACTIVE_RUN_REQUIRED` 之外的机会。崩溃恢复不写该事件，遗留的 `agent_run` 仍阻止静默重启。
Only allowlisted scalar/string-list data, redacted before persistence; no generic raw payload passthrough.

### UNKNOWN reconciliation / 未知结果核对（GA A2）

`POST /v1/operations/{id}/reconcile` 使用 `reconciliation.schema.json`：`expected_version >= 1`；outcome 仅 `CONFIRMED_SUCCEEDED`、`CONFIRMED_FAILED_NO_EFFECT` 或 `KEEP_UNKNOWN`。确认结果需 1–10 个作用域内 AVAILABLE artifact；KEEP_UNKNOWN 可无新证据并保留 UNKNOWN/资源隔离。旧版本、无效枚举、跨 owner 证据及缺证据拒绝；CONSUMED 不变、无新派发。失败无效果并非自动重跑许可。CLI/Rust/UI 同批修复，旧 `CONFIRMED_NOT_EXECUTED` 不是公开 API 别名。真实桌面向导接线及原生往返另由 H2 验收，模块单测不证明接线。
