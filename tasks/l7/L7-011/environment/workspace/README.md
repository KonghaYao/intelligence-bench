# tidepool

离线边缘遥测服务：接收网关补传的 JSONL 事件，维护原始记录与 5 分钟聚合表，并
按保留策略清理历史数据。仅使用 Python 3.11 标准库与 `sqlite3`。

外部行为、数据格式、查询字段、幂等与保留语义见 `docs/contract.md`。

## 快速开始

```bash
python3 -m tidepool migrate --db var/tidepool.sqlite --json
python3 -m tidepool ingest --db var/tidepool.sqlite --input var/snapshot/events.jsonl --batch-id snap-001
python3 -m tidepool query buckets --db var/tidepool.sqlite --from 2025-03-01T00:00:00Z --to 2025-03-02T00:00:00Z --json
python3 -m tidepool query daily --db var/tidepool.sqlite --from 2025-03-01 --to 2025-03-10 --json
python3 -m tidepool cleanup --db var/tidepool.sqlite --before 2025-03-03T00:00:00Z
python3 -m tidepool check --db var/tidepool.sqlite --json
python3 -m tidepool rebuild --db var/tidepool.sqlite --json
```

`scripts/replay.py` 是回放入口。`var/snapshot/` 为只读线上快照，请复制或使用新
数据库进行实验。
