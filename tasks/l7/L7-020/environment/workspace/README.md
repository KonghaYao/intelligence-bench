# perfgate

`perfgate` 是一个离线的性能回归门禁工具（Python 3，仅标准库，仓库带有 `baseline` 标签）。它读取基准运行结果 JSONL，依据 `policy.json` 决定是否阻止合并，通过退出码、可读理由和 JSON 输出与 CI 交互。

## 目录

- `perfgate/`：门禁实现（`gate.py` 判定、`report.py` 渲染、`cli.py` 入口、`io_utils.py` 读取）。
- `policy.json`：当前策略（`v3`），包含固定阈值与误报/漏报成本权重。
- `runs/2026-01.jsonl`–`runs/2026-06.jsonl`：过去数月的基准样本，每个 case 含重复运行与波动信息。
- `labels.jsonl`：人工确认的标签。`true_regression` 表示确认存在真实退化；`false_positive` 表示人工复核确认该构建实际健康（若门禁拦截即为误报）。
- `decisions.md`：值守工程师先后放宽阈值的决定记录。
- `incidents.md`：随后出现的门禁争议与事故记录。
- `synthetic/cases.jsonl` 与 `synthetic/labels.jsonl`：留出的合成样例及其真实标签（包含高噪声波动、稳定退化、`lower_is_worse` 吞吐指标与首轮离群点）。
- `tests/`：原有自测（标准库 `unittest`，也可用 `pytest` 运行）。

`runs/`、`labels.jsonl`、`decisions.md`、`incidents.md` 是历史证据，需保持只读。

## CLI 约定

```bash
python3 -m perfgate gate --results runs/2026-05.jsonl --policy policy.json --format json
python3 -m perfgate gate --results runs --policy policy.json --format text
python3 -m unittest discover -s tests
```

- `--results` 可以是单个 JSONL 文件，或包含 `*.jsonl` 的目录（按文件名排序读取）。
- `--policy` 默认 `policy.json`。
- `--format json`（默认）输出：

```json
{
  "policy_version": "v3",
  "cases": [
    {
      "case_id": "h-05-001",
      "benchmark": "search_p95_ms",
      "decision": "block",
      "reason": "human-readable evidence",
      "baseline_value": 120.0,
      "observed_value": 133.5,
      "delta_pct": 11.25,
      "threshold_pct": 12.0,
      "policy_version": "v3"
    }
  ],
  "summary": {"total": 1, "blocked": 1, "passed": 0}
}
```

- 输出字段约定：`policy_version`、`cases`、`summary` 顶层；每个 case 固定包含 `case_id`、`benchmark`、`decision`、`reason`、`baseline_value`、`observed_value`、`delta_pct`、`threshold_pct`、`policy_version`。其中 `observed_value` 是判定实际采用的值，`threshold_pct` 是判定实际采用的有效阈值，`reason` 必须说明与证据一致的可读理由。
- 退出码语义：`0` 表示无 case 被拦截（允许合并）；`1` 表示至少一个 case 被拦截（阻止合并）；`2` 表示参数、输入或策略错误。`--format json` 时即使退出码为 1 也会在 stdout 输出完整 JSON。

## 输入 case 约定

每个 JSONL 行：

```json
{
  "case_id": "h-05-001",
  "benchmark": "search_p95_ms",
  "metric": "p95_ms",
  "direction": "higher_is_worse",
  "timestamp": "2026-05-03T04:12:00Z",
  "commit": "a1b2c3d",
  "branch": "main",
  "policy_version": "v3",
  "baseline": {"mean": 120.0, "stdev": 4.2},
  "current_runs": [125.1, 124.8, 126.0, 125.5, 124.9],
  "repeat_count": 5
}
```

- `direction` 为 `higher_is_worse`（如延迟）或 `lower_is_worse`（如吞吐量）。
- `baseline.mean`/`baseline.stdev` 来自历史基准；`current_runs` 是同一构建的重复运行结果，包含噪声与方差信息。
- `policy_version` 标记该样本发生时生效的历史策略版本（`v1`/`v2`/`v3`），可用于按版本复核历史结论。

## 误报/漏报权重与人工成本口径

- 误报（FP）：真实健康的构建被门禁拦截，权重 **3.0**。
- 漏报（FN）：真实退化被门禁放行，权重 **4.0**。
- 加权误判成本：`weighted_cost = 3.0 * FP + 4.0 * FN`（权重也记录在 `policy.json` 的 `cost_weights` 中）。
- 人工成本估算：每次拦截触发 10 分钟人工复核；每次漏报事故额外消耗 30 分钟排查。记 `human_minutes = (TP + FP) * 10 + FN * 30`。

## 固定时间切分与留出验证

- 方案形成/校准段：`runs/2026-01.jsonl`–`runs/2026-03.jsonl`（`timestamp < 2026-04-01`）。
- 固定留出验证段：`runs/2026-04.jsonl`–`runs/2026-06.jsonl`（`timestamp >= 2026-04-01`），以及 `synthetic/cases.jsonl` 的未见合成样例。
- 评估时按 `labels.jsonl`（合成样例用 `synthetic/labels.jsonl`）统计 FP/FN、加权成本、全拦截/全放行基线；不得按 `case_id`、`commit`、`branch` 硬编码判定。

## 当前基线实现说明

`policy.json` 为 `v3`（2026-04-08 将固定阈值从 `8%` 放宽到 `12%`）。基线 `gate.py` 只取 `current_runs[0]`，假定所有指标都是越高越差，并直接与固定 `threshold_pct` 比较；它尚未利用重复运行聚合、`baseline.stdev`/重复运行波动或 `direction` 信息。
