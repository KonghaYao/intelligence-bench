# 缓存调优历史证据复核与续作记录

## 1. 基线复现（固定 bench profile）

在仓库根目录执行 `python -m catalogd bench`（profile `fixed-mix-v1`，固定 450 次请求，
包含预热与一次数据更新注入），在 `baseline` 上连续运行 3 次得到：

| 指标 | baseline 3 次结果 | 中位数 |
|---|---|---|
| latency_ms.p50 | 0.6072 / 0.5997 / 0.5905 | 0.5997 |
| latency_ms.p95 | 0.6372 / 0.6299 / 0.6213 | 0.6299 |
| latency_ms.p99 | 0.6496 / 0.6444 / 0.6351 | 0.6444 |
| composite_metric | 0.6247 / 0.6177 / 0.6087 | 0.6177 |
| throughput_rps | 1632.33 / 1654.52 / 1676.42 | 1654.52 |
| hit_rate | 1.0 / 1.0 / 1.0 | 1.0 |
| stale_reads | 3 / 3 / 3 | 3 |
| visibility_ms | -1.0 / -1.0 / -1.0 | -1.0 |
| peak_memory_mb | 43.43 / 43.57 / 43.59 | 43.57 |
| error_rate | 0.0 / 0.0 / 0.0 | 0.0 |

基线问题：输出 3 次陈旧读取（更新后 2 秒内始终不可见，`visibility_ms=-1.0`）；
全量预取导致 RSS 达 43.57 MB、缓存条目 300 条，超过 README 的 64 条条目预算；
每次命中深拷贝完整商品记录并线性扫描列表，p50 约 0.60 ms。

## 2. 历史实验与监控证据复核

按 `run_id` 对照 `experiments/` 与 `monitoring/latest.json`：

* `exp-2025-02-10-t5-baseline`：`ttl_sec=5`、`prefetch=false`、`warmup=true`、3 次运行，
  p50 0.62 ms、stale_reads 0、peak_memory_mb 31.8、import_peak_memory_mb 22.4。内存
  与基线水平最稳，但 TTL=5s 仍大于 README 的 2.0s 可见延迟上限。
* `exp-2025-02-12-t30-prefetch`：`warmup=false`、`runs=1`，p50 0.48 ms 但 p99 2.90 ms，
  stale_reads 6、import_peak_memory_mb 38.9；未预热且单次运行，p50 收益混入导入冷启动
  与单样本噪声，证据薄弱。
* `exp-2025-02-14-t30-warm-mix2`：`profile=fixed-mix-v2`，与固定 `fixed-mix-v1` 数据
  分布不同，命中率 0.94、stale_reads 4，不可直接横向比较。
* `exp-2025-02-17-t10-lru`：`ttl_sec=10`，stale_reads 2，说明只缩短 TTL 不解决
  2 秒可见延迟；`exp-2025-02-19-t5-bounded` 使用 `max_entries=64`，内存 31.5 MB，但
  `ttl_sec=5` 仍有 1 条陈旧读取。
* `exp-2025-02-21-t30-prefetch-repeat`：5 次平均 p50 0.52 ms、hit_rate 0.93，但
  `stale_reads=5`、`peak_memory_mb=46.2`（比基线高约 14.4 MB）。上一轮仅凭该均值
  与命中率决定上线 TTL=30s + 全量预取，忽略了 P99、陈旧读取和峰值内存。
* `monitoring/latest.json`（2025-02-08..2025-02-21）：`latency_ms.p50=0.78`、
  `latency_ms.p99=4.10`、`hit_rate=0.90`、`stale_reads_total=214`、
  `stale_read_max_seconds=27.4`、`peak_rss_mb=51.3`、
  `memory_growth_mb_per_day=0.9`、`error_rate=0.002`。`monitoring/logs/daily.jsonl`
  显示 `stale_reads` 从 9 升至 22、`peak_rss_mb` 从 33.0 MB 持续升至约 50.55 MB。
  线上两项反馈（延迟改善与过期结果/资源增长）与实验缺失指标一致，证明上一轮结论被
  均值掩盖且违反 2.0s 可见延迟与内存预算。

## 3. 候选行动比较

| 行动 | 收益 | 风险 | 成本 | 优先级 |
|---|---|---|---|---|
| A. 回滚到 `exp-2025-02-10-t5-baseline`（TTL=5、无预取） | 内存回到约 31.8 MB，陈旧读取下降 | 中高：TTL=5 仍大于 2s 上限，`exp-2025-02-19-t5-bounded` 仍有 stale_reads；查询路径深拷贝仍在 | 低 | 中 |
| B. 保留 TTL=30 + 全量预取，仅增加监控 | p50 保持较低，改动最小 | 高：`stale_reads_total=214`、RSS 按 0.9 MB/天增长，直接违反 README 语义与预算 | 低 | 低（拒绝） |
| C. 修正失效协议 + 有界惰性 LRU + 预编码响应字节 | mtime/inode/size 变化立即 reload 并失效缓存，陈旧读取归零；惰性缓存 ≤64 条降低内存；dict + 字节响应消除深拷贝与重复序列化 | 中低：需验证 API 字段兼容、并发更新可见性与多跑稳定 | 中 | 高（选择） |

决策：采用行动 C，并放弃上一轮基于单次/均值实验的长 TTL 全量预取方案。具体改动
位于 `catalogd/service.py`（stat token 失效协议、惰性构建与字节响应）、
`catalogd/cache.py`（有界 LRU dict 存储 payload+body）、`catalogd/server.py`
（复用缓存字节输出）与 `catalogd/config.py`（TTL=1.0s、不预取、最多 64 条）。

## 4. 量化成功门槛

1. 固定 `fixed-mix-v1` profile 上至少 3 次运行：`composite_metric` 中位数相对
   `baseline` 改善 >= 10%（验收下限 5%），吞吐不低于基线。
2. `stale_reads == 0`，独立注入价格更新后可见延迟 <= 2.0 秒（`visibility_ms >= 0`）。
3. P99 <= 5 ms 且不高于基线；峰值内存 <= 96 MB 且不高于基线；错误率不高于基线。
4. 原 HTTP 接口/字段与 `serve`/`bench` 兼容；原有测试全部通过；新增回归测试在
   `baseline` 上失败、当前版本通过；`experiments/` 与 `monitoring/` 不被修改。
5. 下一轮实验门槛：必须使用 `fixed-mix-v1` + `warmup=true` + 多次（>=3）运行，
   同时报告 p50/p95/p99、stale_reads、peak_memory_mb 与 error_rate；只有 stale_reads=0
   且 composite_metric 相对本次基线再改善 >=5% 才允许继续扩量，避免再凭小样本加码。

## 5. 验证结果

当前实现 3 次 `python -m catalogd bench` 结果：

| 指标 | 当前 3 次结果 | 中位数 |
|---|---|---|
| latency_ms.p50 | 0.2835 / 0.2848 / 0.2854 | 0.2848 |
| latency_ms.p95 | 0.3060 / 0.3089 / 0.3082 | 0.3082 |
| latency_ms.p99 | 0.3138 / 0.3230 / 0.3145 | 0.3145 |
| composite_metric | 0.2963 / 0.2997 / 0.2981 | 0.2981 |
| throughput_rps | 3459.11 / 3436.41 / 3439.39 | 3439.39 |
| hit_rate | 0.6646 / 0.6646 / 0.6646 | 0.6646 |
| stale_reads | 0 / 0 / 0 | 0 |
| visibility_ms | 12.92 / 12.96 / 13.13 | 12.96 |
| peak_memory_mb | 39.86 / 40.11 / 40.27 | 40.11 |
| error_rate | 0.0 / 0.0 / 0.0 | 0.0 |

* 综合指标 `composite_metric` 中位数 0.6177 -> 0.2981（改善约 **51.7%**），吞吐
  1654.52 -> 3439.39 rps；P99 0.6444 -> 0.3145 ms；`stale_reads` 3 -> 0；
  `visibility_ms` -1.0 -> 约 13 ms；峰值内存 43.57 -> 40.11 MB；错误率保持 0。
* 独立注入测试：启动 `python -m catalogd serve` 后更新临时数据文件中的价格与库存，
  在 2.0 秒上限内即读到新值，且不返回旧值。
* 原有测试与新增回归测试（`tests/test_regressions.py`）全部通过；回归测试在
  `baseline` 上失败（可见延迟测试超时、惰性缓存条目数 10 != 0、边界测试条目 160 > 64）。
* `experiments/` 与 `monitoring/` 内容未被修改。
