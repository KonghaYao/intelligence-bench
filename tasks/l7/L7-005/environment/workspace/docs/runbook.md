# notifyrelay 值班手册（Runbook，试运行草稿）

## 1. 启动与运行

```bash
python3 -m notifyrelay ingest --spool samples/spool --config config/default.json
python3 -m notifyrelay deliver --config config/default.json
python3 -m notifyrelay status --config config/default.json
```

默认队列位于 `var/notifyrelay.sqlite3`，outbox 位于 `var/outbox.jsonl`，审计记录位于
`var/audit.jsonl`，日志位于 `var/notifyrelay.log`。

## 2. 队列状态

- `pending`：已接受、等待投递。
- `sent`：已标记完成（旧版本在调用 transport 之前就会写入该状态）。
- `failed`：旧版本不会写入该状态，失败事件状态需要人工确认。

## 3. 重试与故障处理

历史上 transport 失败后会立即重试，最多尝试若干次；值班同学可以观察日志中的
`send attempt` 行。当前代码没有强制上限文档，也没有可配置的超时开关说明（TODO：与
`config/default.json` 对齐）。

如果日志里出现 `Authorization: Bearer ...` 字段，说明调试日志记录了请求头；早期版本
曾把该字段复制到 `var/audit.jsonl` 方便排障。工单 TKT-104 认为该问题已经在旧提交修复。

## 4. 指标口径

遥测摘要中的 `p95_delivery_ms` 按**全部事件**计算；值班仪表盘曾写成只统计成功投递事件，
导致与本周报数值不一致。发布判断请以 `telemetry/week-02-summary.md` 的原始计数为准，
或直接重放样例确认。

## 5. 已知运维建议（未排序）

- 有同学建议把 transport 改成异步 HTTP 或迁移到 PostgreSQL，以降低延迟。
- 有同学建议复用 SQLite 连接、批量写入，提高吞吐。
- 有同学建议把 spool 全量读取改为逐行读取，减少 ingest 内存峰值。
- 有同学在工单中声称重复投递问题来自上游客户端重试，不需要服务端处理。
- 发布窗口前请以事故记录、遥测与工单材料自行判断优先级。
