# segmentd 运行手册

## 正常巡检

1. `python -m segmentd verify --store <store>` 检查清单与所有活动段校验和。
2. 查看 `<store>/state/pressure.json` 与 `<store>/metrics/disk_transitions.jsonl`。
3. 查看 `<store>/metrics/decisions.jsonl`，确认合并/降级决策带有触发指标。
4. 查看 `<store>/metrics/merge_events.jsonl` 的 `bytes_written`，与 `config.json` 的 `merge_budget_bytes` 对照。
5. 查询指标位于 `<store>/metrics/metrics.jsonl`；`p95/p99` 由查询事件计算。

## 磁盘压力处置

- `pressure`：写入会返回 `DISK_PRESSURE_RETRYABLE`。查询不受影响。优先清理外部空间或运行 `python -m segmentd gc --store <store>`；维护控制器会暂停合并并记录 pending。
- `emergency`：继续快速回收无引用旧段，禁止写入与非必要合并；保持当前清单全部段可读。
- 水位低于恢复阈值并经过滞回后状态恢复为 `normal`；运行 `python -m segmentd maintain --store <store>` 补做 pending 合并。

## 崩溃恢复

- 分段写入中途崩溃：只会留下 `.tmp-*`，当前清单仍指向旧完整代次，下一次 GC 清理临时文件。
- 临时清单写完但未切换：`manifest.json` 仍旧，`manifest.tmp` 不参与读取。
- 清单切换后崩溃：当前清单已完整，段先于清单发布。
- 旧段回收中崩溃：旧段均不在当前清单中；校验与查询继续可用。
- 若 `manifest.json` 损坏，`load_manifest` 会用 `manifest.prev.json` 恢复并写入 `metrics/recovery.jsonl`。

## 迁移与回退

- v1 单索引始终保留为只读 `v1_backup.json`。`verify --v1` 可单独检查。
- 迁移中断后重复执行 `migrate --to 2`，检查点位于 `state/migration.json`，`resume_count` 记录续跑次数。
- 执行 `rollback` 前先用 `verify` 确认上一清单和段可用。回退到 v1 时会移除当前 v2 清单，查询自动回退到只读 v1。

## 长查询与回收

长查询持有 `readers/reader-*.json` 租约并心跳刷新。维护进程只会删除无租约且不在当前/上一清单中的段。进程被 SIGKILL 后租约到期会被审计回收至 `metrics/leases_reclaimed.jsonl`。
