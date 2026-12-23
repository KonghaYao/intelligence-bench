# 值班记录 2025-11-03 夜班

- 两台 worker 因内存压力被系统 OOM，进程直接消失。
- 之后 `status --json` 里 `running` 数量一直降不下来，值班只能手工把 DB 行改回
  queued，已持续三周。
- 现场没有看到 SQLite 锁错误，只是那些行一直显示 running，`lease_expires_at`
  字段停在很早以前。
