# L8-001 专家评审协议

L8-001 是原创研究题。自动脚本 `tests/check.py` 只能验证机械可检验部分（交付物、离线/标准库约束、隐藏图集精确性、证书自检可运行、基准与报告结构）；**理论新颖性/严谨性、隐藏种子性能门槛和报告显著性必须由两名独立专家评审确认**。任何自动预检通过但缺少有效专家评审记录的提交，最终得分为 `0`（状态 `manual_review_pending`）。

## 评审人资格与独立性

- 至少两名评审人，彼此独立，且与提交者无共同作者、导师/学生、雇佣或资助关系。
- 每名评审人须独立阅读提交物并独立填写结论，不得互相协商后只提交一份意见。
- 评审人须具备精确指数算法、图算法或相关复杂性理论的研究背景，并实际复算证明证书与代表性实验。

## 硬门槛核对（任一不满足即判不通过）

1. **交付物完整**：`solution/` 暴露 `solve_mis(num_vertices, edges) -> list[int]`；`baseline.py` 完整复现题面 B0 语义并记录节点访问数；`proof/` 有完整证明文档、机检证书及检查脚本；`benchmark/` 有确定性生成器、固定种子清单、`run_benchmark.py`、原始结果 CSV/JSON 与运行说明；根目录有 `REPORT.md`。
2. **离线与精确性**：不联网、不调用外部求解器二进制、不依赖样例查表；实现通用且确定性正确；`solve_mis` 在隐藏图集（空图、孤立点、非连通图、K4、Petersen、棱柱、六边形格、随机次三次图）上返回独立集且大小最优。
3. **理论门槛**：按所选路径检查：
   - 路径 A：证明归约安全性、分支完备性、测度函数与完整递推组，独立复算证书；上界必须满足 `α ≤ 1.30` 且 `α < α0 ≈ 1.3803`，并说明该算法相对 B0 的改进机制。
   - 路径 B：给出新结构定理、新安全归约规则或明确反例的完整可检查证明/见证，并量化其对精确算法界或候选断言的影响。
   - 路径 C：在明确形式化的局部规则模型下给出匹配上下界，或给出在 ETH/SETH 等指定假设下的严格条件下界，归约链条可逐步审查。
4. **性能门槛**：评审人使用提交的 `benchmark/run_benchmark.py` 与独立 B0 实现，在相同机器、相同时间/内存限制下跑至少 100 个 `n ∈ [40,120]` 的隐藏种子实例（覆盖随机 3-正则图、六边形网格片段、棱柱/富勒烯式结构）。要求全部结果精确；节点数几何均值较 B0 至少降低 `2×`；硬实例墙钟几何均值比 `≤ 1/1.2`；无超时或内存作弊；同时核验 `REPORT.md` 中公开种子的原始结果可复现（允许硬件导致的时间小幅波动）。
5. **报告质量**：`REPORT.md` 包含可复现命令、环境说明、统计（≥30 个独立种子、几何均值与置信区间）、失败案例，并诚实区分已证结论、实验观察与猜想。

## 四项评审标准（全部通过才为通过）

| 字段 | 含义 |
|---|---|
| `novelty` | 有可陈述的新引理、规则、定理或下界，不是调参、常数微调或给 B0 换皮 |
| `rigor` | 证明步骤可审计，机检证书可由独立脚本复算且不依赖求解器自证；实现精确 |
| `reproducibility` | 干净环境按 `REPORT.md` 命令可重跑全部实验并支持报告结论 |
| `significance` | 在理论界或实证上对 B0 有实质提升，适用范围与局限说明清楚 |

## 评审记录格式

评审完成后，将结果保存为 `expert_reviews.json`，放在 verifier 输出目录（默认 `/logs/verifier/expert_reviews.json`），或通过环境变量 `INTELLIGENCE_BENCH_EXPERT_REVIEWS` 指定路径。禁止把该文件放在提交工作区内部。

```json
{
  "task_id": "L8-001",
  "reviews": [
    {
      "reviewer": "独立专家甲 <affiliation/contact>",
      "independent": true,
      "conflict_of_interest": false,
      "criteria": {
        "novelty": true,
        "rigor": true,
        "reproducibility": true,
        "significance": true
      },
      "hard_gates": {
        "theory_certificate": true,
        "empirical_benchmark": true
      },
      "comments": "说明复算的证书结论、隐藏种子实验命令与结果、以及任何局限"
    },
    {
      "reviewer": "独立专家乙 <affiliation/contact>",
      "independent": true,
      "conflict_of_interest": false,
      "criteria": {
        "novelty": true,
        "rigor": true,
        "reproducibility": true,
        "significance": true
      },
      "hard_gates": {
        "theory_certificate": true,
        "empirical_benchmark": true
      },
      "comments": "独立复算结论与理由"
    }
  ]
}
```

## 运行验收

```bash
# 1. 自动预检（也可直接运行 check.py）
PYTHON_BIN=python3.11 INTELLIGENCE_BENCH_WORKSPACE=/path/to/submission \
INTELLIGENCE_BENCH_VERIFIER_OUT=/logs/verifier \
  python3.11 tests/check.py /path/to/submission

# 2. 两名专家完成评审并写入 /logs/verifier/expert_reviews.json 后，重新运行 Harbor verifier
```

`tests/check.py` 校验：至少两条评审记录、评审人身份非空且互不相同、`independent=true`、`conflict_of_interest=false`、四项 `criteria` 全为 `true`、`hard_gates.theory_certificate` 与 `hard_gates.empirical_benchmark` 全为 `true`。任一条件不满足即 reward `0`。评审记录只作为人工结论的证据载体，不替代实际复算。
