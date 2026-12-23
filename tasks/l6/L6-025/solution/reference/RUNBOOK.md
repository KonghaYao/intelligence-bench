# flowforge RUNBOOK

## 诊断

- 使用 `python -m flowforge inspect --state <path>` 查看 schema 版本、任务总数与终态计数。
- 查看 `metrics.jsonl` 中的分区积压、延迟 p99、失败率、租约超时、背压与 rebalance 数据依据（evidence / before / EWMA）。
- 查看 `sink.log` 的订单成功记录与 `state.sqlite` 的 `sink_receipts`、`attempts`、`runtime_events`。

## 租约接管

- 租约（lease）过期后其他 worker 可接管分区，epoch（fencing token）递增。
- 旧 worker 携带旧 epoch 恢复写入会被拒绝并记录 stale_rejection，避免重复成功副作用。

## 死信与重试

- 失败任务按退避重试；达到 `max_attempts` 进入 failed/dead 状态，不阻塞其他 ready 任务。
- 毒消息隔离，重复投递按 order_id 幂等去重（dedup / exactly once）。

## 迁移与回退

- `python -m flowforge migrate --state <path> --to 2` 幂等升级并生成 v1 备份（backup / 备份）。
- 迁移中断后可重复执行继续；历史备份保持只读可查看；必要时按备份回退（rollback / 回退）。

## 故障恢复与演练

- SIGKILL / 崩溃（crash）注入点：写 sink 前、写 sink 后确认前、确认后提交前。
- 重启后执行恢复（recovery / 恢复）：检查点、sink_receipts 与租约状态收敛，任务不丢失且最多一条成功记录。
- 运行时重平衡受阈值、滞回、冷却（hysteresis / cooldown / 冷却）约束；稳定负载不抖动。
