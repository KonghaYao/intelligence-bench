# nightflow

`nightflow` 是一个离线可复现的夜间分页同步工具（Go，仅标准库）。它从录制好的本地上游响应重放器中读取分页数据，写出带检查点的批次文件与 `records.jsonl`，并提供 `sync` 与 `replay` 命令。仓库带有 `baseline` 标签；当前运行时配置见 `config/nightflow.json`（版本 `v3`）。

## 布局

- `cmd/nightflow/`：CLI 入口。
- `internal/nightflow/`：录制解析、确定性虚拟时钟模拟引擎、重试/并发策略、同步输出与回放报告。
- `config/nightflow.json`：当前配置。
- `history/summaries.jsonl`：最近 14 个夜间窗口的执行摘要。
- `history/configs.jsonl`：历史配置快照（`v1`/`v2`/`v3`）。
- `replay/history/w01.json`–`w14.json`：14 个历史窗口的录制数据。
- `replay/variants/v01.json`–`v03.json`：未见过分布（不同 429/超时/永久错误组合）的录制变体。

`history/` 与 `replay/` 是只读历史证据与录制数据，不应修改。

## 命令

```bash
# 运行基本测试（离线，仅标准库）
go test ./...

# 同步单个窗口（离线重放录制数据）
go run ./cmd/nightflow sync --window w01 --recordings replay --out out/w01
# 从检查点恢复；--stop-after-pages N 可模拟在第 N 页中断
go run ./cmd/nightflow sync --window w01 --recordings replay --out out/w01 --resume

# 回放历史窗口或未见变体，输出 JSON 报告
go run ./cmd/nightflow replay --suite history --json
go run ./cmd/nightflow replay --suite variants --json
go run ./cmd/nightflow replay --suite all --json
# 也可用 --recordings DIR 指向包含录制 JSON 的临时目录（直接读取该目录中的 *.json）
```

### 录制数据格式

```json
{
  "window_id": "w01",
  "night": "2026-01-05",
  "budget_seconds": 8,
  "upstream": {"max_concurrency": 4, "throttle_latency_ms": 20, "throttle_retry_after_ms": 240},
  "pages": [
    {
      "page": 1,
      "responses": [
        {"status": 429, "latency_ms": 30, "retry_after_ms": 800},
        {"status": 200, "latency_ms": 380, "records": [{"key": "w01-p001-r001", "source_updated_at": "2026-01-04T22:00:00Z", "payload": {}}]}
      ]
    }
  ]
}
```

- 每页按尝试顺序消费 `responses`；耗尽后重复最后一条。`status=0` 且 `error="timeout"` 表示超时；`429` 带 `retry_after_ms`；`400/401/403/404/410/422` 为永久客户端错误；`5xx` 为瞬时服务端错误。
- 当同时在途请求数超过 `upstream.max_concurrency` 时，重放器返回过载 429（`throttle_latency_ms` / `throttle_retry_after_ms`）。
- 在 `retry_after_ms` 冷却窗口结束前重试同一页，重放器会返回提前重试的 429 而不消费下一条响应。
- 一个页面的期望业务记录来自其第一条 `200` 响应；只有永久错误的页面没有可同步记录。

### 输出契约（`sync`）

`--out DIR` 产生：

- `records.jsonl`：每行一个记录，字段固定为 `key`、`window_id`、`page`、`source_updated_at`、`payload`，按业务主键 `key` 不丢失、不重复。
- `batches/batch-XXXX.jsonl`：批次记录文件。
- `checkpoint.json`：旧格式（v1）字段固定为 `window_id`、`completed_through_page`、`batch_index`、`record_count`、`updated_at`；允许附加字段以增强恢复能力，但上述字段和语义必须兼容。

恢复（`--resume`）必须保持输出记录按业务主键唯一且完整；允许读取旧格式（含字段落后于已写记录的）检查点。

### 回放报告（`replay --json`）

固定的顶层与字段：

- 顶层：`suite`、`windows`、`summary`。
- 每个窗口：`window_id`、`budget_seconds`、`elapsed_seconds`、`completed`、`on_time`、`records_expected`、`records_written`、`missing_records`、`duplicate_records`、`deadline_backlog_records`、`permanent_retry_seconds`、`invalid_retry_seconds`、`total_retry_seconds`、`retry_count`、`total_attempts`、`upstream_429_count`、`upstream_5xx_count`、`permanent_failures`。
- `summary`：`total_windows`、`completed_windows`、`on_time_windows`、`on_time_rate`、`deadline_backlog_records`、`invalid_retry_seconds`、`permanent_retry_seconds`、`total_retry_seconds`、`missing_records`、`duplicate_records`。

指标定义：

- `completed`：窗口所有页面在预算内进入终态且所有期望记录均已写入（`missing_records == 0`）。
- `on_time`：`completed` 且窗口完成时间不超过 `budget_seconds`；`on_time_rate = on_time_windows / total_windows`。
- `deadline_backlog_records`：到 `budget_seconds` 截止时仍未完成页面的期望记录数。
- `permanent_retry_seconds`：对永久 4xx 错误继续重试所消耗的等待与请求耗时。
- `invalid_retry_seconds`：违反 `Retry-After` 的提前重试以及对永久错误重试所消耗的等待与请求耗时。
- `total_retry_seconds`：所有重试（第 2 次及以后尝试）的等待与耗时之和。

CLI、输出记录字段、回放报告字段和检查点旧字段在同一任务内保持兼容；`go test ./...` 为基本路径自测。
