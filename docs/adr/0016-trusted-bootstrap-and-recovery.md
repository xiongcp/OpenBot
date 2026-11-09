# ADR-0016：可信启动、持久身份、审批与恢复

状态：接受分批本地实施，2026-11-06；对应 GA B1–B9、BR-01 前置，关联 OB-003/011/013/015/018/019/020/081/093 与 V1-006/010/013/014/029/065/068。本 ADR 是实施合同，不能单独证明 B2–B9 已完成。

## 身份和启动

一个 profile 只有一个 daemon 和本地 owner。空 profile 在 profile 排他锁内以系统随机源产生 profile/owner/session/workspace 标识；owner 与本地 session 必须为服务端生成的 128-bit 随机 ID，禁止 `pri_test1`/`ses_test1` 等夹具身份进入产品启动。首次身份、policy 与基础行在一个短 SQLite 事务提交，失败整体回滚；无新表、无旧 migration checksum 改动。默认 profile/workspace ID 同样随机；CLI 显式指定的 profile/workspace 标识仅兼容为新 profile 的非授权标签，不能指定 owner、session、身份修订或执行器。

重启只从受保护持久库加载既有身份与 identity_epoch。没有有效 ACTIVE owner、唯一 OPEN 本地 session、ACTIVE workspace，或请求标签与库不符时拒绝；不重新造 owner、忽略撤销或修改历史 task ownership。旧测试种子 profile 保留原数据并拒绝产品启动，不进行隐式 re-key；显式迁移/导出方案需另行实现。普通空 profile 升级无需 DDL。

profile 目录须为当前用户所有且无 group/other 权限；拒绝最终目录 symlink。先固定解析后的父目录，再检查祖先所有权与可写属性；拒绝非 sticky 的 group/other 可写祖先，缺失父目录逐级以 0700 创建。安全元数据、token、challenge 和 DB 路径拒绝 symlink、非普通文件、非本用户所有、硬链接或宽权限，不静默放宽。新文件 0600，目录 0700。文件描述符使用 no-follow 并核对实际 inode 属性；缺 POSIX 守卫时拒绝，不能声称提供 Windows 原生资格。受保护目录不能阻止同 OS 用户恶意修改自己的文件，这不是跨用户/跨进程沙箱证明。

## epoch 与就绪门（B3–B5）

每次真实启动生成新 epoch，不由 HTTP body、模型或外部回调产生。获得 profile 锁只证明唯一 supervisor，不证明旧 worker 或容器已停止。启动顺序为 LOCK → LOAD_IDENTITY → ISOLATE_OLD_DOMAIN → RECOVER_LEDGER → READY；未知旧执行域、隔离失败或恢复失败保持 NOT_READY，不发新执行。只读诊断可报告明确状态。

supervisor 必须记录受管进程/容器归属并提供可复核的清理证据。PID 退出、租约过期、进程组/Drop/EOF、调用方 boolean 都不作为通用整树回收证明。B3 的可信执行域合同、真实 kill/争锁测试满足前，不开放浏览器资格。claim/dispatch/recover 在 B4 收回 daemon 内部；旧外部管理接口显式拒绝，不能把 owner token 当执行器 token。

## 审批与恢复（B5–B9）

批准仅使 Operation READY。claim 与 DISPATCHING 两短事务分别复核 owner/identity、policy、目标、绑定、期限、预算、取消、资源与 epoch，提交派发意图后才允许 Broker 执行。历史幂等回执只证明原请求已提交，不能用作当前派发许可。

审批等待与 checkpoint 持久化，不占用模型/工具线程；恢复或长期等待后再次校验全部条件。CONSUMED 不复活；完成效果不重复；DISPATCHING 结果不明进入 UNKNOWN/RECONCILING，并保留 quarantine。只有可信恢复器在原条件未变且效果可安全重试的证据下允许同 Operation 新 Attempt；不盲重放非幂等动作。

本条补充 ADR-0009 的“中断后不重新调用工具”：可恢复模型推理与经过核验的 checkpoint；不等于重新执行已完成或未决副作用。模型请求的未知计费同样保守入账，不因恢复而免费重发。用户取消只阻止后续派发，不宣称撤销既有外部效果。

## 兼容与迁移矩阵

| 旧数据/入口 | 行为与迁移 | 验证归属 |
|---|---|---|
| 空、受限 profile | 事务创建随机身份，返回 metadata 的实际 profile/workspace 标签 | B2，两次真实进程启动 |
| 新随机身份 profile | 原 owner/session/identity_epoch 重用；token 只绑定加载的 owner | B2，认证/撤销反例 |
| 旧 `pri_test1`/`ses_test1` profile | 不改库、不换 owner、不删除文件；明确拒绝，等待显式迁移方案 | B2，种子拒绝及不变快照 |
| 宽权限、symlink/FIFO/硬链接、安全属性缺失 | 启动失败，不跟随目标、不发 token、不改外部文件 | B2，文件系统反例 |
| 显式 profile/workspace 标签 | 仅非授权标识；已有库不匹配则拒绝，不选择另一 owner | B2，标签不匹配反例 |
| 外部指定 epoch/executor、recover boolean | B3/B4 收口为内部可信控制；旧请求拒绝，不静默换 epoch | B3/B4，API 迁移安全测试 |
| WAITING_APPROVAL/READY/CONSUMED/UNKNOWN | 现有行与不变量保留，按 B5–B9 做 checkpoint/等待和恢复迁移；不得直接批量标成功 | B5–B9，独立效果计数及崩溃矩阵 |

B2 不宣称完成 B3–B9 或 BR-01。每批记录实现接线、UNIT/SYNTHETIC/NATIVE/LIVE_EXTERNAL 证据及剩余缺口；本轮没有提交、推送、安装系统服务或发布授权。
