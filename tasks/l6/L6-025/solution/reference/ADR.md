# Architecture Decision Record: flowforge v2

## Status

Accepted.

## Context

v1 单队列调度器在峰值约 40000 条待处理订单下延迟 p99 达到 18 秒，单队列结构使慢租户占用唯一 worker，worker 被强杀后 running 记录无人回收，重试与重复投递会在 sink 中产生 duplicate 重复记录。

## Decision

1. **状态机与原子性**：任务状态机（state machine / 状态迁移）在 SQLite 事务内推进；任务、租约、attempts、sink_receipts、rebalance_log 位于同一状态库，崩溃后恢复一致。
2. **分区租约与 fencing**：分区由 worker 持有带过期时间的租约（lease），epoch 作为 fencing token 单调递增；旧 epoch 或过期租约提交被拒绝。
3. **幂等副作用**：写 sink 之前先持久化 intent 回执，追加时按 order_id 去重，保证 exactly once / 幂等（idempotency / dedup）。
4. **运行时重平衡**：依据滚动窗口的负载、延迟与失败率，结合阈值（threshold）、滞回（hysteresis / 滞回）、冷却（cooldown / 冷却）与 EWMA 证据（evidence / before / 调整前）在线拆分分区并迁移待处理任务。
5. **背压与公平性**：有界内存就绪队列产生背压（backpressure），租户配额隔离慢租户，优先级老化保证低优先级任务有界等待；配额恢复后补算排空。
6. **迁移与回退**：v1 → v2 迁移幂等且保留只读备份（backup / 备份），支持迁移中断续跑与回退（rollback / 回退）。
7. **故障演练**：覆盖写 sink 前、写 sink 后确认前、确认后提交前的 SIGKILL 崩溃（crash / recovery / 恢复）演练。
