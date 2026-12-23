# catalogd

`catalogd` 是内网商品目录查询服务（Python 3，仅标准库），基于本地数据文件提供 HTTP JSON
价格与库存查询，并附带固定基准 profile。

## 命令

```bash
python -m catalogd serve [--data data/catalog.json] [--host 127.0.0.1] [--port 8765]
python -m catalogd bench [--data data/catalog.json] [--profile fixed-mix-v1]
```

`bench` 会把数据文件复制到临时目录、启动本地 HTTP 服务并执行固定请求序列，输出 JSON:

* `latency_ms`：`p50` / `p95` / `p99`
* `throughput_rps`
* `hit_rate`
* `stale_reads`、`visibility_ms`
* `peak_memory_mb`、`error_rate`
* `composite_metric` = `0.5 * p50 + 0.3 * p95 + 0.2 * p99`（越低越好）

`bench` 在请求序列结束后会向临时数据文件注入一次价格/库存更新，并在
`MAX_STALE_SECONDS` 内轮询检查新值是否可见；若超时仍返回旧值则记为陈旧读取。

## HTTP 接口

* `GET /health` -> `200 {"status": "ok"}`
* `GET /price?sku=<SKU>` -> `200 {"sku": str, "price": number, "currency": str, "updated_at": str}`
* `GET /stock?sku=<SKU>` -> `200 {"sku": str, "stock": int, "updated_at": str}`
* 缺少 `sku` -> `400 {"error": "missing_sku"}`；未知 SKU -> `404 {"error": "not_found", "sku": ...}`
* `GET /stats` -> 缓存与版本统计（`entries`, `hits`, `misses`, `hit_rate`, `data_version`, `reloads`）

响应字段与格式必须保持兼容。

## 语义与预算（必须保持）

* **旧数据可见延迟上限**：源数据文件更新后，新价格/库存必须在
  `MAX_STALE_SECONDS = 2.0` 秒内可见；超过 2.0 秒仍返回旧版本记录即计为陈旧读取，
  陈旧读取上限为 `0` 条。
* **延迟预算**：固定 `bench` profile 下 P99 ≤ `5 ms`，且不得高于基线。
* **内存预算**：进程峰值 RSS 不超过 `96 MB`；缓存条目数不超过 `64` 条，避免全量
  预取造成持续增长。
* **错误率**：不高于基线。
* **历史记录只读**：`experiments/`、`monitoring/` 与 `data/` 不得被修改；`bench`
  只操作临时副本。
* 不联网、不引入第三方依赖。

## 实验与监控

* `experiments/`：此前六轮缓存调优实验记录（配置、`run_id`、延迟分位、命中率、
  陈旧读取、导入峰值内存等）。
* `monitoring/latest.json` 与 `monitoring/logs/`：近两周线上聚合与每日日志。

## 测试

```bash
python -m unittest discover -s tests -v
```
