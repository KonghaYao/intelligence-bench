# featflow

featflow 是一个只用 Python 3 标准库实现的特征平台演进示例。它包含不可变事件日志、去重与迟到隔离账本、事件时间窗口聚合、崩溃安全检查点、热/温/冷分层调度、版本化特征注册表、后台回填、影子比对、原子别名切换与回退。

## 运行命令

- `python -m featflow migrate --registry registry.json --to 2`
- `python -m featflow switch --registry registry.json --feature f0 --to-version 2`
- `python -m featflow rollback --registry registry.json --feature f0`
- `python -m featflow replay --scenario scenario.json --workdir run`
- `python -m unittest discover -s tests -v`

## 存储与交接

工作目录中的 `event_log.ndjson` 是事实日志。`ledger.ndjson` 持久化 event_id 去重和接受/隔离状态。`quarantine.ndjson` 是迟到隔离审计记录，`quarantine_corrections.ndjson` 记录显式修正。`checkpoint.json`、`scheduler_state.json`、`pending.json` 保存恢复元数据和待处理队列。`metrics.json` 与 `summary.json` 是跨会话交接指标。

事件日志先追加并 fsync，随后才推进接受状态和检查点。恢复时从事实日志与账本重建可服务视图，因此重复日志行不会重复计数。强杀注入点覆盖状态更新后检查点前、快照临时文件提交前、检查点提交后确认前。

## 语义

窗口固定为左开右闭 `(t-window, t]`。重复 event_id 只生效一次。水位由最大已观测事件时间减允许迟到时长得到，低于水位的事件进入隔离记录。显式修正会追加接受状态并更新后续查询和重新计算的点时查询。点时查询只使用 event_time 不大于 cutoff 的已接受事件。

## 分层

调度器在滚动窗口内根据访问频率、结果年龄目标、事件速率和估算成本选择 hot、warm、cold。晋级和降级使用双阈值滞回、连续确认窗口和冷却。hot 特征按事件增量应用并优先保障查询；warm 周期刷新；cold 查询时按事实日志计算。预算紧张时热更新可进入持久化待处理队列，队列达到上限触发背压；查询热特征时优先补算，恢复后最终排空。

## 场景格式

场景 JSON 可包含 `features`、`events` 或 `generation`、`queries` 或 `workload`、`allowed_lateness`、`scheduler`、`fault_points`、`steps`、`version_switch`、`corrections`。`queries` 可用 `after_event`、`at` 或 `tick` 定位。`steps` 支持 event、query、tick、register_version、backfill、shadow、switch、rollback、correct。

回放总会在 `workdir/summary.json` 写出 `parity_mismatches`、`hot_latency_ticks_p95`、`work_units`、`baseline_work_units`、`tier_transitions`、`quarantined_late_events`、`version_switch_state` 和 `max_pending_events`。

## 运维

版本发布先注册不可变定义，后台回填复用离线重算引擎并记录幂等检查点；影子报告一致后才允许切换。别名提交是单文件原子替换，查询在开始时固定版本，切换前崩溃保持旧版本，提交后崩溃保持完整新版本。回退使用上一完整代次。故障后先检查 metrics 与 checkpoint，再重启回放未确认事件。
