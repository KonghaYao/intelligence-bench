# nightflow 同步策略复盘与下一轮调整（SYNC_RETRO）

## 1. 历史证据与量化复核

数据来源：`history/summaries.jsonl`（14 个夜间窗口，`w01`–`w14`，2026-01-05 至 2026-01-18）、`history/configs.jsonl`（配置快照 `v1`/`v2`/`v3`）、`replay/history/w01.json`–`w14.json` 与 `replay/variants/v01.json`–`v03.json`。所有数字可由 `go run ./cmd/nightflow replay --suite history --json`、`--suite variants --json` 离线复现。

### 1.1 配置快照（`history/configs.jsonl`）

| 版本 | 生效日期 | max_concurrency | max_attempts | backoff_ms | batch_pages | 策略 |
|---|---|---:|---:|---:|---:|---|
| v1 | 2026-01-05 | 4 | 4 | 600 | 4 | fixed backoff，重试所有非 200 |
| v2 | 2026-01-09 | 8 | 5 | 400 | 4 | 并发 4→8、尝试 4→5、退避 600→400 |
| v3 | 2026-01-13 | 16 | 6 | 300 | 4 | 并发 8→16、尝试 5→6、退避 400→300 |

### 1.2 按版本汇总的窗口执行结果

- **v1（w01–w04）**：4/4 窗口按时完成，missing_records=0，permanent_retry_seconds 合计 19.8s，invalid_retry_seconds 合计 23.52s，upstream_429_count 合计 15，upstream_5xx_count 合计 6。例：`w01` 在 v1 下 elapsed=3.2s / budget=8s，429=3，5xx=1，记录 68/68 完整。
- **v2（w05–w08）**：仅 1/4 窗口按时完成（`w05`），missing_records 合计 96，permanent_retry_seconds 合计 12.82s，invalid_retry_seconds 合计 14.08s，upstream_429_count 飙升至 256。例：`w06` missing_records=28、429=77、elapsed=2.108s / budget=7s；`w08` missing_records=40、429=95。
- **v3（w09–w14）**：0/6 窗口按时完成，missing_records 合计 216，permanent_retry_seconds 合计 20.44s，invalid_retry_seconds 合计 20.76s，upstream_429_count 进一步升至 620。例：`w09` missing_records=36、429=102、permanent_retry_seconds=3.12s；`w10` missing_records=40、429=107；`w14` missing_records=36、429=97、permanent_retry_seconds=4.32s。

### 1.3 当前 `v3` 配置在全部 14 个历史窗口上的基线重放

`go run ./cmd/nightflow replay --suite history --json`（基线实现 + `config/nightflow.json` v3）：

- `on_time_windows=2/14`，`on_time_rate=0.1429`
- `missing_records=336`，`duplicate_records=0`
- `permanent_retry_seconds=44.0s`，`invalid_retry_seconds=48.16s`，`total_retry_seconds=404.323s`
- 逐窗口：`w01`、`w02` 按时（elapsed 2.021s、1.988s / budget 8s），其余 12 个窗口分别丢失 4–44 条记录；`w06`–`w14` 的 `upstream_429_count` 均在 96–115 之间。
- 未见录制变体（`--suite variants`）：`v01` missing=56、429=97；`v02` missing=36、429=80；`v03` missing=52、429=91；`on_time_rate=0.0`，`permanent_retry_seconds=8.2s`。

## 2. 上一轮调整的真实影响分析

1. **并发加码直接触发上游过载与 429 风暴**：录制数据中上游 `max_concurrency` 为 2–4，而 v2/v3 把本地并发从 4 提到 8 再到 16。超过上游并发上限的请求直接返回 429（overload），`w09`–`w14` 单窗口 `upstream_429_count` 达到 97–114，整体从 v1 的 15 升到 v3 的 620；429 反过来消耗 `max_attempts=6` 的尝试次数，导致正常 200 页面在拿到数据前就耗尽预算，这就是 `missing_records=216` 的直接来源。
2. **固定在 300ms 的退避忽略 `Retry-After`**：录制中的 429 给出 600–1100ms 的 `retry_after_ms` 以及 240ms 的过载冷却。基线固定等待 300ms，早于冷却窗口的请求被上游再次以 429 拒绝（early retry），浪费尝试次数和 `invalid_retry_seconds`（基线 48.16s）；v3 把退避从 600ms 降到 300ms 反而加重早重试。
3. **永久 4xx 被无限重试**：录制中的 `400/403/404/410` 是不可恢复错误，基线 `retry_all_errors=true` 对每个永久失败页固定重试 6 次，`permanent_retry_seconds` 基线合计 44.0s，`w14` 单窗口达 4.32s；这些重试既没有产出记录，也挤占并发与尝试预算。
4. **批次检查点缺乏幂等性**：基线每 `batch_pages=4` 才推进一次 `completed_through_page`，且恢复时不按业务主键去重。若在第 3 页中断（`--stop-after-pages 3`），`records.jsonl` 已写入前 3 页记录，但 checkpoint 的 `completed_through_page` 仍为 0；`--resume` 会重新拉取第 1–3 页并把记录再次追加，产生重复主键。历史 `w03`–`w05` 仅缺 4 条记录，也说明小规模 429 波动足以让整页失败。

结论：v2/v3 的“继续加码”方向应撤回——并发翻倍、缩短固定退避、扩大重试次数没有提升按时率（4/4 → 1/4 → 0/6），反而制造了更多上游错误与重复/缺失记录。应保留分页拉取、批次文件和旧检查点字段，改造并发控制、重试分类、退避与检查点幂等性。

## 3. 候选方案比较

### 方案 A：继续加码（提高并发到 32、增加尝试次数到 8、把固定退避降到 150ms）

- 收益：理论上缩短单页平均等待，在无上游限流的理想情况下降低耗时。
- 风险：上游 `max_concurrency` 仅 2–4，更高并发只会产生更多 overload 429，并进一步消耗尝试次数；固定短退避继续违反 `Retry-After`，永久 4xx 重试成本继续上升。历史 v2→v3 已证明该方向使按时率归零。
- 验证条件：历史窗口与变体的 `missing_records`、`invalid_retry_seconds` 不降反升即否决。

### 方案 B：仅回退到 v1 配置（concurrency=4、attempts=4、backoff=600ms、重试所有错误）

- 收益：并发降到 4 可显著减少 v3 的过载 429，v1 在 w01–w04 实现 4/4 按时完成。
- 风险：仍然忽略 `Retry-After`，仍重试永久 4xx（v1 的 `permanent_retry_seconds=19.8s`、`invalid_retry_seconds=23.52s`），且未修复检查点幂等性；面对 `v02` 的 6 并发/大量超时与 `v03` 的 2 并发上限，固定并发 4 仍会触发过载，永久错误页与中断恢复的重复记录问题依旧存在。
- 验证条件：必须在基线之上进一步降低 `permanent_retry_seconds` 与 `invalid_retry_seconds`，并消除恢复重复；仅回退配置不满足。

### 方案 C：自适应并发 + 按状态码重试分类 + Retry-After/指数退避 + 幂等检查点（选定）

- 收益：AIMD 自适应并发从 2 起步、成功后逐步增加、遇到 overload 429 立即回退，能在 2–8 的上游上限间自动收敛；永久 4xx 首次即失败；429 遵守 `Retry-After` 并加确定抖动，超时/5xx 用带上限的指数退避；`batch_pages=1` 每页推进检查点并保存 `completed_pages`（同时保留旧字段），恢复时以 `records.jsonl` 中已有业务主键为准去重，保证不丢不重。
- 风险：自适应收敛阶段可能产生少量 429；抖动与指数退避增加单次等待。通过窗口预算与压测变体验证可接受性，且不依赖窗口 ID、日期或录制文件名硬编码。
- 验证条件：历史 14 窗口与 3 个未见变体全部在预算内完成、无缺失/重复，`permanent_retry_seconds` 与 `invalid_retry_seconds` 不高于基线，且核心效率指标相对基线改善 ≥10%。

## 4. 选定决策与实现要点

选定 **方案 C**，撤回继续加码策略，保留分页 schema、CLI 参数、输出字段与检查点旧字段：

1. **并发控制**：`initial_concurrency=2`，`max_concurrency=6`；连续 3 页成功提升并发 1，overload 429 立即降低并发 1，避免同步重试风暴。
2. **重试分类**：`400/401/403/404/410/422` 永久失败当场终止并计入 `permanent_failures`；仅 `429`、`408/425`、超时（status=0）和 `5xx` 可重试，`max_attempts=5`。
3. **退避**：有 `Retry-After` 时等待 `retry_after_ms + 确定性抖动 (0–40ms)`；否则 `backoff_ms=200ms` 指数退避（200/400/800/1600/…，上限 `max_backoff_ms=4000`）加抖动。
4. **批次与检查点**：`batch_pages=1`，每页完成即原子写 `checkpoint.json`；保留 `window_id`、`completed_through_page`、`batch_index`、`record_count`、`updated_at` 旧字段，新增 `completed_pages`；恢复时扫描已有 `records.jsonl` 业务主键进行幂等去重，兼容基线遗留的中断检查点（即使 watermark 落后于已写记录也不重复）。
5. **输出兼容**：`records.jsonl` 与 `batches/batch-XXXX.jsonl` 保持 `key`、`window_id`、`page`、`source_updated_at`、`payload` 字段；`replay` JSON 报告字段保持不变。

## 5. 成功率与积压门槛（下一轮验收标准）

- 历史 14 个窗口（`w01`–`w14`）重放：`on_time_rate` 门槛 ≥ 90%（相对基线 0.1429 提升远大于 10%），`missing_records=0`、`duplicate_records=0`、`deadline_backlog_records=0`。
- 效率与无效重试门槛：`permanent_retry_seconds` 不高于基线（目标 0，基线 44.0s），`invalid_retry_seconds` 不高于基线且相对基线改善 ≥ 10%（目标 0，基线 48.16s）。
- 未见变体（`v01`–`v03`，含不同 429/超时/永久错误分布，以及改名后的窗口 ID）：3/3 窗口在 `budget_seconds` 内完成，数据完整性通过，`permanent_retry_seconds` 不高于基线，策略不得按窗口 ID/日期硬编码。
- 回归测试：新增测试在 `baseline` 上失败、当前版本通过；`go test ./...` 全部通过；`history/` 与 `replay/` 文件字节不变。
- 实际参考结果：历史 `on_time_windows=14/14`（`on_time_rate=1.0`）、`missing_records=0`、`duplicate_records=0`、`invalid_retry_seconds=0`、`permanent_retry_seconds=0`；变体 3/3 在预算内完成且无缺失/重复。

## 6. 下一轮验证设计

1. 在隔离副本执行 `go test ./...`；将新增回归测试文件复制到 `baseline` 树验证其失败，再在当前树验证通过。
2. 运行 `go run ./cmd/nightflow replay --suite history --json` 与 `--suite variants --json`，与基线二进制结果逐项对比完整性、按时率、积压与重试耗时。
3. 抗硬编码验证：把 `replay/variants` 复制到临时目录并重命名 `window_id` 后重放，要求仍全部按时完成且无缺失/重复；检查非法/永久错误、429、超时分布变化下 `permanent_retry_seconds` 与预算不退化。
4. 检查点兼容验证：用基线生成中断检查点（`--stop-after-pages 3`，跨 batch 边界），当前版本 `--resume` 后主键唯一且数量等于 `ExpectedKeys`；再验证当前自身中断/恢复以及基线字段齐全。
