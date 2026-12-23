你需要在 /workspace/tool-broker 完成一个工具选择与调用代理：对一批结构化请求，从工具注册表中选择满足约束的工具，校验参数，执行并处理失败重试、降级、配额和预算。

项目目录已提供：
- data/tools.json：工具注册表。
- data/requests.json：请求列表。
- mock_tools.py：已提供的执行器，暴露 call_tool(tool_id: str, payload: dict) -> dict，返回 {"ok": bool, "output": any, "error": str}；该模块按工具定义中的 simulate_fail_count 模拟前若干次调用失败。
- tests/test_smoke.py：基础检查。

工具对象字段：id、capabilities（列表）、input_schema、cost_cents、timeout_ms、rate_limit（本批次最多实际调用次数，含失败调用）、health（"healthy"、"degraded" 或 "down"）、priority（整数，小者优先）、regions（如 ["eu","us"] 或 ["global"]）、retries（失败后对同一工具重试次数，默认 0）、fallback（工具 id 列表）、simulate_fail_count（仅供 mock_tools 使用）。
input_schema 为简化 JSON Schema：键是字段名，值可含 type（"string"、"integer"、"boolean"）、required（默认 false）、default、min、max、max_length、enum。未声明的字段不允许出现。
请求对象字段：id、capability、input（字典）、constraints（可含 max_cost_cents、max_timeout_ms、region、max_retries（默认 1））、preferred_tool（可选）。

实现 Python 3.11 标准库包 tool_broker 与 CLI：
python -m tool_broker.cli dispatch --tools data/tools.json --requests data/requests.json [--budget-cents N] [--out result.json]

规则：
1. 按请求输入顺序处理。候选工具必须满足：capabilities 包含请求 capability；health 不为 "down"；请求如有 region，工具 regions 为 ["global"] 或包含该 region；cost_cents <= max_cost_cents（若请求给了该约束）；timeout_ms <= max_timeout_ms（若给了该约束）；剩余 rate_limit 大于 0。
2. 参数校验：在调用每个工具前，用该工具的 input_schema 校验并对请求 input 应用默认值，得到规范化 payload。缺少必填字段、类型错误、越界、未知字段或 enum 不匹配时该工具不可用，且不得调用 mock_tools。若 preferred_tool 可用且参数合法，优先尝试它；否则忽略并记录。没有 preferred_tool 时按 (cost_cents, timeout_ms, priority, id) 选择首个候选。
3. 调用失败（ok 为 false）时，同一工具最多重试请求 constraints.max_retries 次；失败调用也消耗 rate_limit。若重试后仍失败，依次尝试当前工具的 fallback 列表，再从其余候选中按排序选择尚未尝试且满足硬约束和参数校验的工具；不得重复尝试同一工具。只有被 fallback 列表跳过不满足硬约束的工具可直接跳过；全部失败时状态为 failed、reason="all_attempts_failed"。
4. 若 CLI 传入 --budget-cents，批次内成功调用工具的 cost_cents 累计不得超过该预算；选择工具时若预算不足，继续尝试更便宜的候选，若都不行则请求 failed、reason="budget_exhausted"。失败调用是否计入预算由实现明确定义：本任务规定只有成功调用计入预算，但所有实际调用均计入 rate_limit。
5. 输出 JSON：{"results":[...]}，顺序与输入一致。成功项含 request_id、status="success"、tool_id、payload、output、cost_cents、attempts（列表，每项含 tool_id、attempt、ok、error（无则 null））、fallback_used（布尔值）。失败项含 request_id、status="failed"、reason（"validation_error"、"no_eligible_tool"、"budget_exhausted" 或 "all_attempts_failed"）、attempts；若从未找到参数合法的工具且所有候选均参数不合法则为 validation_error，若没有任何通过健康/区域/成本/延迟过滤的候选则为 no_eligible_tool。请求的 capability 不存在于任何工具时也归为 validation_error。
6. 导出函数 dispatch(requests, tools, budget_cents=None, runner=None) -> dict；runner 默认使用 mock_tools.call_tool，测试可注入替身；不修改入参。
7. 输入非法（缺少必要字段、负数成本、未知 health 等）时抛 ValueError，CLI 返回退出码 2。

交付物：tool_broker/__init__.py、tool_broker/cli.py、tests/test_dispatch.py、README.md。
