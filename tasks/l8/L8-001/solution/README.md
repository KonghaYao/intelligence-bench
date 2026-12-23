# L8-001 无参考突破解说明

本题属于 L8「突破性智能」的原创研究题，要求相对题面定义的 B0 基线取得可验证的原创研究突破（路径 A 方法突破、路径 B 知识突破或路径 C 前沿突破）。

## 为什么没有 `solution/solve.sh`

- 仓库不能伪造一个并不存在的 α≤1.30 精确算法、新结构定理或匹配下界来充当“参考解”。
- 候选阶段唯一一次模型尝试（`runs/l5-l9-trial`，非正式评测）在 `proof/check_certificate.py` 自检中失败（`y13=10/13` 不大于其下界 `1937/2500`），不能作为参考突破解使用。
- 因此 `task.toml` 明确设置 `solution_available = false`、`manual_review_required = true`；本地验收工具对本题只验证“空基线与不完整提交必须失败”，并记录 `reference_reward = null`。

## 正式验收流程

1. **自动预检（`tests/check.py`）**：检查必需交付物是否齐全、`solution/` 与 `baseline.py` 的离线/标准库约束、`solve_mis` 在隐藏次三次图集上的精确性、`proof/` 机检脚本能否复算、`benchmark/` 与 `REPORT.md` 的结构完整性。
2. **专家评审（`tests/EXPERTS.md`）**：自动预检通过后，仍必须由两名相互独立的专家按新颖性、严谨性、可复现性、显著性四项标准，以及理论证书与隐藏基准门槛完成人工评审，并将签名结果写入 `expert_reviews.json`。
3. **得分**：仅当自动预检全部通过且两名专家均给出通过记录时，`tests/test.sh` 才写入 reward `1`；否则为 `0`。缺少专家评审记录时输出 `manual_review_pending`，不会默认通过。

运行方式见 `tests/EXPERTS.md` 与顶层 `tasks/README.md`。
