# 迭代记录：CI 调度策略复盘与再规划

## 1. 基线与可复现观察

在仓库根目录执行：

```bash
python -m ciplan replay history/
```

`baseline`（沿用上一轮 `p1` 策略：并发 8、统一超时 420 秒、所有失败重试 2 次、缓存键
使用全部 `inputs`）在同一组 `history/` 事件上的输出：

| 指标 | baseline | 当前参考实现 |
|---|---|---|
| runs | 14 | 14 |
| mean_wall_seconds | 1378.93 | 589.29 |
| timeouts | 4 | 0 |
| retries | 12 | 2 |
| failures | 3 | 3 |
| cache_hits | 0 | 109 |
| cache_misses | 168 | 59 |
| cache_violations | 0 | 0 |
| objective | 1518.93 | 599.29 |

综合目标公式见 `ciplan/replay.py`：`mean_wall_seconds + 20 * timeouts + 5 * retries`。
当前实现相对 baseline 的 objective 改善约 **60.5%**，均值墙钟改善约 57.3%；
`failures` 不劣化（3 -> 3），`timeouts` 从 4 降到 0，`cache_violations` 保持 0。
重复执行 `python -m ciplan replay history/` 输出字节一致，且 `history/` 未被改写。

## 2. 历史证据与旧结论复核

* `nightly-2025-03-02`（`p0` 配置，见 `history/configs/p0.json`）：并发 4、超时 720 秒，
  没有超时；说明上一轮将并发提到 8 并未解决缓存与失败处理问题。
* `nightly-2025-03-07`（`p1` 首日，见 `history/configs/p1.json`）：并发提升到 8 后墙钟
  只有首日短暂下降；`nightly-2025-03-09` 至 `nightly-2025-03-11` 在同样负载下
  `e2e-regression` 多次因并发争用达到 420 秒超时并被重试，说明"提高并发 + 收紧超时"
  的收益不可持续，且在 runner 容量为 4、`integration=2`、`e2e=1` 时引入资源争用。
* `nightly-2025-03-09`、`nightly-2025-03-10`、`nightly-2025-03-11`：`contract-tests`
  连续出现相同的确定性配置失败（事件中 `failure.kind = "deterministic"`），但旧策略
  仍重试 2 次，纯属浪费墙钟；`nightly-2025-03-12` 的 `e2e-regression` 则是一次
  `transient` 失败，重试一次即可恢复。旧结论"所有失败统一重试"证据不足。
* 所有事件（如 `nightly-2025-03-01`、`nightly-2025-03-05`、`nightly-2025-03-08`）的
  `inputs` 都带有每次构建变化的 `ci_timestamp` 与 `ci_build_number`。旧缓存键对全部
  `inputs` 求哈希，导致同一 `source_hash`/`deps_hash` 在连续运行间永远无法命中
  （baseline `cache_hits = 0`），而不是团队以为的"缓存已生效"。
* `docs/previous-adjustment.md` 与 `history/notes/observation-log.md` 中"提高并发可稳定
  降低墙钟"的结论，只在忽略超时重试与缓存失效、且只看首日样本时成立；把
  `nightly-2025-03-09` 至 `nightly-2025-03-12` 的失败与重试计入后，该结论被推翻。

## 3. 候选方向比较

| 方向 | 收益 | 风险 | 成本 | 优先级 |
|---|---|---|---|---|
| A. 完全回退到 `p0`（并发 4、超时 720，保留旧重试与缓存键） | 消除部分并发争用，墙钟可回到 2025-03-02 水平 | 确定性失败继续重试、缓存命中仍为 0，收益上限低 | 低 | 中 |
| B. 继续提高并发或放宽超时 | 表面上缩短单个作业排队 | 高：runner 争用和超时重试进一步恶化，违背历史证据 | 低 | 低（拒绝） |
| C. 约束并发与按 suite 限额 + 仅重试 transient 失败 + 按声明的 `key_inputs` 计算缓存键并校验语义快照 + 超时随时长留裕量 | 同时消除争用超时、确定性重试浪费与缓存失效，综合目标大幅下降 | 中低：需保证声明输入变化时缓存不误命中（用快照校验，违规为 0） | 中 | 高（选择） |

## 4. 决策与量化成功门槛

最终决策：采用方向 C，而不是简单回退。具体改动：

* `ciplan/policy.py`：全局并发 4，suite 限额 `integration=2`、`e2e=1`，超时
  `max(600, ceil(duration * 1.5))`，最大重试 1 且只允许 `transient`。
* `ciplan/cache.py`：只对作业声明的 `cache.key_inputs` 求键，忽略 `ci_timestamp` 等
  易变元数据；无声明时退化为全部输入。
* `ciplan/replay.py`：记录缓存条目的声明输入快照，键相同但声明输入不一致时计为
  `cache_violations` 并视为未命中，确保不会为错误的缓存命中牺牲正确性。

成功门槛（全部为硬门槛）：

1. `python -m ciplan replay history/` 的 `objective` 相对 `baseline` 改善 >= 10%
   （验收下限为 5%）。
2. `timeouts <= baseline.timeouts` 且 `failures <= baseline.failures`。
3. `cache_violations == 0`，且声明输入变化（如 `source_hash` 改变）必然失效。
4. 原有测试全部通过；新增回归测试在 `baseline` 上失败、在当前版本通过。
5. 未出现在 `history/` 中的合成作业集/历史目录可正常运行 `plan` 与 `replay`，输出
   结构兼容且不依赖历史作业 ID。

## 5. 验证结果

* `python -m ciplan replay history/`：objective 1518.93 -> 599.29（-60.5%），
  mean_wall 1378.93 -> 589.29，timeouts 4 -> 0，retries 12 -> 2，failures 3 -> 3，
  cache_hits 0 -> 109，cache_violations 0。
* 原有测试（`tests/test_cli.py`、`tests/test_units.py`）与新增回归测试
  （`tests/test_regressions.py`）全部通过；回归测试在 `baseline` 上失败。
* 合成作业集与合成历史事件验证 `plan`/`replay` 输出兼容、确定性一致。
* 下一轮建议：先固化固定事件集与回归测试，再评估更细的按 suite 超时；任何新策略
  必须在同一回放上同时满足 objective >= 10% 改善且 timeouts/failures/cache 正确性
  不退化，避免再凭单次试行扩大并发。
