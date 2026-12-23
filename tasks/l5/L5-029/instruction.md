你需要在 /workspace/annotation-dispatch 完成一个标注任务派发项目：按资格、成本、负载与公平性把任务分配给标注员，并为需要质检的任务选择质检员，控制标注与质检预算。

项目目录已提供：
- data/annotators.json：标注员列表。字段 id、languages、domains、quality_score（0–1）、cost_cents_per_task、max_tasks、open_tasks（当前未完成任务数）、active（布尔）。
- data/qa_reviewers.json：质检员列表。字段 id、languages、domains（含 "*" 表示通用领域）、quality_score、cost_cents_per_review、max_reviews、open_reviews、active。
- data/tasks.json：任务列表。字段 id、language、domain、priority（1 最大）、requires_qa（布尔）。
- data/policy.json：字段 budget_cents、qa_budget_cents、min_quality_score、fairness_max_share（0<值<=1）、qa_sample_rate（0<值<=1）、qa_required_domains、qa_min_per_batch。
- tests/test_smoke.py：基础检查。

实现 Python 3.11 标准库包 annotation_dispatch：
- 导出函数 dispatch(annotators, qa_reviewers, tasks, policy) -> dict。
- CLI：python -m annotation_dispatch.cli dispatch --annotators data/annotators.json --qa-reviewers data/qa_reviewers.json --tasks data/tasks.json --policy data/policy.json --out plan.json。
非法配置（负成本、非正容量、质量分或比例越界、缺失字段）抛 ValueError，CLI 退出码 2。

规则：
1. 任务按 (priority 升序, 任务输入顺序) 处理。标注员的资格条件：active=true、languages 包含任务 language、domains 包含任务 domain、quality_score >= min_quality_score、open_tasks + 本次已分配数 < max_tasks。
2. 预算与公平性：本批次标注成功成本总额不得超过 budget_cents；每个标注员在本批次可新增的任务数上限 cap = max(1, floor(fairness_max_share * len(tasks)))。从满足资格且成本不超过剩余预算、且新增数未达到 cap 的标注员中，按 (open_tasks + 本次已分配数, -quality_score, cost_cents_per_task, id) 选择最小者并更新计数与预算。
3. 未分配原因的判定顺序：若没有满足资格条件的标注员，reason="no_eligible_annotator"；若存在合格标注员但成本都超过剩余预算，reason="budget_exhausted"；若存在合格且在预算内的标注员但都已达到公平性上限，reason="fairness_limit"。
4. 质检触发条件（对已成功分配的标注任务）：任务 requires_qa 为 true，或任务 domain 在 policy.qa_required_domains 中，或任务在原始 tasks 列表中已分配任务的序号（从 1 开始）能被 ceil(1 / qa_sample_rate) 整除；此外若已分配任务数大于 0 且按上述规则命中质检的任务数少于 qa_min_per_batch，则按任务输入顺序补足最靠前的未命中已分配任务进入质检。
5. 对需要质检的任务，选择 active=true、languages 包含任务 language、domains 包含任务 domain 或 "*"、quality_score >= min_quality_score、open_reviews + 本次已分配质检数 < max_reviews，且 cost_cents_per_review 不超过剩余 qa_budget_cents 的质检员，按 (open_reviews + 本次已分配质检数, cost_cents_per_review, id) 选择并扣减 qa_budget_cents。若没有满足基础资格者，qa.status="unavailable"、reason="no_qa_reviewer"；有资格但费用均超 qa 预算时 reason="qa_budget_exhausted"；成功时 qa.status="assigned"。
6. 输出 JSON：{"assignments":[{"task_id","annotator_id","cost_cents","qa":{"required":bool,"status":"not_required"|"assigned"|"unavailable","reviewer_id":str|null,"cost_cents":int|null,"reason":null|str}}],"unassigned":[{"task_id","reason"}],"summary":{"total_assignment_cost_cents":int,"total_qa_cost_cents":int,"annotator_counts":{id:次数},"qa_counts":{id:次数},"qa_assigned_count":int}}。assignments 与 unassigned 按任务处理顺序输出；summary 中的计数只统计本批次。
7. 不修改入参；相同输入两次调用结果一致。

交付物：annotation_dispatch/__init__.py（导出 dispatch）、annotation_dispatch/cli.py、tests/test_dispatch.py（覆盖资格、负载均衡、预算、公平上限、抽检与质检降级）、README.md。
