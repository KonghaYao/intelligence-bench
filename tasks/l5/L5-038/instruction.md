请用 Python 3.11 标准库实现项目 `reconcile_pipeline`，公开函数 `reconcile(fetchers: dict, policy: dict, max_attempts: int = 2) -> dict`。场景：对账系统从账本、银行、支付网关等多个来源获取同一批交易；来源可能瞬时失败、永久失败、重复投递或数值冲突，需要编排重试、备用源接管、重复隔离与冲突判定，产出对账报告和修复任务。

`fetchers` 是 source 名到无参可调用对象的映射。调用返回 `{"status":"ok","records":[...],"generated_at":int}` 或 `{"status":"error","retryable":true|false,"error":str}`；抛出异常按可重试错误处理。record 固定含 `event_id`、`account`、`amount_minor`、`currency`、`status`、`source_ts`。`policy` 含 `sources` 列表，每项 `{name, priority, fallback?}`，priority 越小越权威且有效配置中不重复；fallback 指向未列入 sources 的备用源名称。

抓取规则：按 sources 顺序抓取。可重试错误最多总尝试 `max_attempts` 次，不可重试错误不重试；某主源最终失败且声明了 fallback 时，尝试抓取备用源（同样执行重试规则），成功则用备用源记录参与对账并标注主源 degraded、备用源 fallback_used 与 fallback_for；备用源也失败则主源 unavailable。同一备用源被多个主源共享时只抓取一次并复用成功快照。只采用最终成功那次抓取的记录，失败尝试数据丢弃。

清洗与冲突：同一来源内相同 event_id 且字段完全一致的重复记录折叠为一条；同来源内相同 event_id 但字段不同则把该来源该 event_id 全部记录隔离，写入 `quarantined` 并生成 `duplicate_conflict` 修复任务。跨源按 event_id 对账，比较 `(account, amount_minor, currency, status)`：全部一致记入 matched；仅一个来源存在记入 only_in；多源不一致记入 value_conflict。对 value_conflict，仅当最高优先级来源的 `source_ts` 不小于所有冲突候选时可自动裁决给该来源并记入 auto_resolved，否则写入 unresolved_conflicts 并生成 repair_task，reason 为 `stale_authoritative_source`。

返回报告须含：`status`（不存在 unavailable 来源、quarantined、unresolved_conflicts 或 repair_tasks 时为 `complete`，否则 `partial`）、`sources`（每源 `{status, attempts, generated_at?, fallback_for}`）、`matched`、`auto_resolved`、`unresolved_conflicts`、`only_in`、`quarantined`、`repair_tasks`。所有 event_id、source 和任务列表按稳定键排序。项目提供 `tests/` 标准库 `unittest` 自测。
