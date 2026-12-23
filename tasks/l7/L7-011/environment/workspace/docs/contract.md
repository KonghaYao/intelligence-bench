# tidepool 外部行为与数据契约

`tidepool` 是离线运行的 Python 3.11 + SQLite 服务，接收网关补传的 JSONL 遥测事件，
维护原始记录与 5 分钟聚合表，并按保留策略清理历史数据。除 Python 标准库与
`sqlite3` 外不依赖其他包。

## 事件格式

输入文件为 UTF-8 JSONL，每行一个 JSON 对象：

```json
{"event_id":"evt-0001","gateway":"gw-01","ts":"2025-03-01T10:02:13+08:00","metric":"temp","value":21.5}
```

- `event_id`：必填，非空字符串，全局唯一事件标识。
- `gateway`：必填，非空字符串。
- `ts`：必填，ISO-8601 时间戳，应带时区偏移（`Z`、`+08:00`、`-05:00` 等）。
- `metric`：必填，非空字符串。
- `value`：必填，数值（int/float，不允许 bool）。

时间统一转换到 UTC 后存储，格式固定为 `%Y-%m-%dT%H:%M:%S.%fZ`（例如
`2025-03-01T02:02:13.000000Z`），可按键字典序比较。5 分钟时间桶为 UTC 向下取整
到 5 分钟边界，`bucket_start` 使用相同固定格式（例如 `2025-03-01T02:00:00.000000Z`）。
每日汇总按 UTC 日期 `YYYY-MM-DD` 划分。

## 数据表

```sql
raw_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT NOT NULL UNIQUE,
  gateway TEXT NOT NULL,
  ts TEXT NOT NULL,
  ts_utc TEXT NOT NULL,
  metric TEXT NOT NULL,
  value REAL NOT NULL,
  batch_id TEXT NOT NULL,
  ingested_at TEXT NOT NULL
)
aggregates(
  bucket_start TEXT NOT NULL,
  metric TEXT NOT NULL,
  event_count INTEGER NOT NULL,
  value_sum REAL NOT NULL,
  PRIMARY KEY (bucket_start, metric)
)
batches(
  batch_id TEXT PRIMARY KEY,
  fingerprint TEXT NOT NULL,
  event_count INTEGER NOT NULL,
  accepted_at TEXT NOT NULL
)
```

`aggregates` 必须始终等于从 `raw_events` 按 `(UTC 5 分钟桶, metric)` 重新计算的
`COUNT(*)` 与 `SUM(value)`；`raw_events` 中同一 `event_id` 只保留一条记录。

## 批量导入与幂等

```bash
python3 -m tidepool ingest --db DB --input FILE.jsonl --batch-id BATCH
```

- 同一 `batch_id` 与相同文件内容（指纹）重复导入是幂等空操作，不新增原始记录，
  不改变任何聚合。
- 同一 `batch_id` 出现不同内容时必须以非零退出码拒绝，且不产生任何变更。
- 每个批次在单个 SQLite 事务中完成：输入错误、数据库错误或进程中断后重试，
  不得留下半批原始记录或部分聚合更新。
- 批次内或跨批次的重复 `event_id` 只保留首次写入的记录。
- 晚到事件（事件时间早于当前水位）写入原始表后，必须重新计算受影响的时间桶，
  使该桶及对应 UTC 日汇总与从全部原始事件重算的结果一致。

## 查询输出字段

```bash
python3 -m tidepool query buckets --db DB --from TS --to TS --json
python3 -m tidepool query daily --db DB --from YYYY-MM-DD --to YYYY-MM-DD --json
```

- 区间语义为半开区间 `[from, to)`，时间戳按 UTC 解析，日期为 UTC 日期。
- `query buckets` 输出：
  `{"from":..., "to":..., "buckets":[{"bucket_start":..., "metric":..., "event_count":..., "value_sum":...}, ...], "total_events":..., "total_value":...}`，
  按 `bucket_start, metric` 排序。
- `query daily` 输出：
  `{"from":..., "to":..., "days":[{"day":"YYYY-MM-DD", "event_count":..., "value_sum":...}, ...], "total_events":..., "total_value":...}`，
  只包含区间内有事件的 UTC 日期，按日期排序。
- 30 天量级的 `query daily` 必须利用聚合/索引完成，不得全量扫描原始事件表；
  在约 100 万行数据集上耗时不得超过 500 ms，且结果与从原始事件重算一致。

## 保留清理

```bash
python3 -m tidepool cleanup --db DB --before TS
```

- 截止点 `before` 按 UTC 解析；保留 `ts_utc >= cutoff` 的原始事件，删除
  `ts_utc < cutoff` 的原始事件（恰好等于截止点的事件保留）。
- 清理后聚合表必须与剩余原始事件重新计算的结果完全一致：完全位于截止点之前的
  时间桶应删除；跨越截止点的时间桶按剩余事件重算。
- `cleanup` 输出 JSON 摘要，至少包含 `cutoff`、`deleted_events`、
  `deleted_aggregates`、`remaining_events`。

## 一致性与迁移

```bash
python3 -m tidepool check --db DB --json
python3 -m tidepool migrate --db DB --json
python3 -m tidepool rebuild --db DB --json
```

- `check` 验证 SQLite 完整性、重复 `event_id` 以及聚合表与原始表重算结果是否一致；
  任何不一致必须以非零退出码返回，干净数据库返回 0。
- `migrate` 必须可重复执行：对同一数据库副本连续迁移两次，schema、记录数、
  聚合与批次数据保持一致；升级已有数据库前应保留备份并记录迁移版本。
- `var/snapshot/` 下的原始导出数据只读，不得修改、伪造或丢弃；实验应使用副本或
  新数据库。

## 迁移与性能基线说明

`scripts/replay.py` 可复跑快照回放。仓库快照来自网关多月运行后的脱敏导出，
`var/snapshot/manifest.json` 记录其 SHA-256 与行数。
