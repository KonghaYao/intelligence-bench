你需要在 /workspace/docflow 完成一个文档处理流水线的派发项目：根据依赖图把 OCR、翻译、校对、摘要等步骤派发给合适的服务提供商，控制并发、配额与预算，并在失败时重试或降级。

项目目录已提供：
- data/providers.json：提供商列表。字段：id、capabilities（如 ["ocr","translate"]）、languages（语言代码列表，或 ["any"]）、concurrency（最大同时运行步骤数）、cost_cents_per_page、quota_pages（本批次最多处理的页数，失败调用也计入）、quality_score（0–1，越大越好）、speed_pages_per_min（数值）、retries（同一提供商失败后的重试次数）、fallback（提供商 id 列表）、online、simulate_fail_count（仅供 mock 使用）。
- data/workflow.json：含 max_parallel（全局并发上限）、budget_cents、documents（[{id,pages,language}]）、steps（[{id,document,capability,priority,depends_on}]）。
- mock_providers.py：已提供 run(provider_id, request) -> {"ok": bool, "output_key": str|None, "error": str|None}；同一提供商前 simulate_fail_count 次调用返回失败，成功时 output_key 为 "<provider_id>:<step_id>"。
- tests/test_smoke.py：基础检查。

实现 Python 3.11 标准库包 docflow 与 CLI：
python -m docflow.cli run --workflow data/workflow.json --providers data/providers.json [--out out/report.json]
未给 --out 时输出到 stdout。非法输入抛 ValueError，CLI 退出码 2；成功返回 0。

执行规则：
1. 用整数分钟做确定性离散事件模拟。步骤的 duration = max(1, ceil(document.pages / speed_pages_per_min))。步骤只有在所有 depends_on 步骤成功结束后才可开始，start_minute 必须不小于依赖步骤的最大 end_minute。
2. 任一时刻活跃步骤总数不超过 workflow.max_parallel，同一提供商的活跃步骤数不超过其 concurrency。就绪步骤按 (priority 升序, workflow 中 steps 的输入顺序) 启动；每个步骤在最早可启动的分钟启动，取能容纳它的提供商的可用槽位。
3. 提供商资格：capabilities 包含步骤 capability；languages 为 ["any"] 或包含文档 language；online=true；剩余 quota_pages >= 文档页数；本次成功成本 cost_cents_per_page * 文档页数不超过剩余预算。在合格者中优先选择步骤失败后产生的 fallback 目标（按 fallback 列表顺序），否则按 (cost_cents_per_page, -quality_score, id) 排序。
4. 每次尝试（含失败）都扣减页配额，失败尝试不扣预算；成功后累计成功成本并扣减全局预算，总成功成本不得超过 budget_cents。
5. 失败处理：同一提供商最多重试 retries 次；重试仍失败则按 fallback 列表和其余合格提供商的排序继续尝试，每个提供商对同一尝试原则上最多调用 retries+1 次，且不得重复同一提供商组合。所有尝试都失败时步骤失败，reason="all_providers_failed"。
6. 若没有满足能力、语言和在线条件的提供商，步骤 reason="no_capable_provider"；若存在这类提供商但没有一个在剩余预算内，reason="budget_exhausted"；若均因 quota_pages 不足，reason="quota_exhausted"。依赖步骤未成功时，后续步骤不执行，reason="dependency_failed"；依赖成环时环中步骤 reason="dependency_cycle"。
7. 输出 JSON：{"status":"completed"|"partial"|"failed","steps":[{"step_id","status":"success"|"failed"|"skipped","provider_id":str|null,"attempts":[{"provider_id","ok","error"}],"start_minute":int|null,"end_minute":int|null,"cost_cents":int,"output_key":str|null}],"unassigned":[{"step_id","reason"}],"total_cost_cents":int,"peak_parallel":int}。steps 与 unassigned 按 workflow 输入顺序输出；status 在全部步骤 success 时为 completed，全部未成功时为 failed，其余为 partial。
8. 导出函数 execute_workflow(workflow, providers, runner=None) -> dict；runner 默认 mock_providers.run，测试可注入替身；不修改入参。调度器需在模拟中记录每个提供商和全局的活跃重叠数并据此计算 peak_parallel。

交付物：docflow/__init__.py（导出 execute_workflow）、docflow/cli.py、tests/test_workflow.py（覆盖依赖、并发、预算、重试与降级）、README.md。
