你需要在 /workspace/model-gateway 完成一个模型推理请求路由网关：为每个请求选择满足能力、地域、成本、延迟与配额约束的模型实例，处理上游失败降级与熔断，并暴露 HTTP 接口。

项目目录已提供：
- data/models.json：模型列表。字段：id、upstream、region、context_window、modalities（如 ["text","image"]）、supports_tools（布尔）、input_cost_cents_per_1k、output_cost_cents_per_1k、latency_ms、quality_tier（1–5，越大越好）、rpm_limit（每分钟最大上游调用次数）、health（"healthy"、"degraded" 或 "down"）。
- data/quotas.json：{"tenants": {"租户名": {"budget_cents": 整数, "rpm_limit": 整数}}}。
- data/requests.json：请求列表。字段：request_id、tenant、input_tokens、output_tokens、modality、requires_tools、max_cost_cents（可缺省）、max_latency_ms（可缺省）、region（可缺省）、policy（"cost"、"latency"、"quality"、"balanced" 之一）。
- mock_upstream.py：已提供 call(model_id, request) -> {"ok": bool, "output": str|None, "error": str|None}；可读取模型字段模拟返回。
- tests/test_smoke.py：基础检查。

实现 Python 3.11 标准库包 gateway：
- gateway/router.py 提供类 Router(models, quotas, upstream=None, clock=None)；upstream 默认调用 mock_upstream.call；clock 返回毫秒时间戳，缺省用 time.monotonic()*1000。
- gateway/server.py 提供可运行的 HTTP 服务及 create_server(router, host="127.0.0.1", port=0) 工厂。
- CLI：python -m gateway.server --models data/models.json --quotas data/quotas.json --port 8080。

路由规则（Router.route(request, now_ms=None) 与 HTTP 共用）：
1. 估算成本 cost_cents = ceil((input_tokens * input_cost_cents_per_1k + output_tokens * output_cost_cents_per_1k) / 1000)。输入非法（未知 policy、负 token、租户不存在等）抛 ValueError。
2. 先检查租户：该租户在最近 60,000ms 内已成功路由次数达到 rpm_limit（窗口包含 now_ms，旧记录满足 ts <= now_ms-60000 时移除）时返回 {"request_id","status":"rejected","reason":"quota_exceeded"}。
3. 候选模型必须满足：health != "down"；上下文窗口 >= input_tokens + output_tokens；modality ∈ modalities；requires_tools 为真时 supports_tools 为真；请求指定 region 时模型 region 等于该 region 或为 "global"；latency_ms <= max_latency_ms（如有）；cost_cents <= max_cost_cents（如有）；最近 60,000ms 内该模型上游调用次数 < rpm_limit；未处于熔断开启状态。
4. 若没有任何模型满足第 3 条，返回 status="unavailable"、reason="no_eligible_model"。若存在满足第 3 条的模型，但所有模型的成本都超过该租户剩余预算，返回 status="rejected"、reason="tenant_budget_exhausted"。
5. 候选排序：cost 为 (cost_cents, latency_ms, -quality_tier, id)；latency 为 (latency_ms, cost_cents, -quality_tier, id)；quality 为 (-quality_tier, cost_cents, latency_ms, id)；balanced 为 (cost_cents + ceil(latency_ms/100), -quality_tier, latency_ms, id)。按排序依次尝试候选；某候选上游失败则继续下一个，成功则停止。
6. 配额与熔断记账：每次实际上游调用（成功或失败）都计入该模型的 RPM 窗口；只有成功响应计 1 次租户 RPM 并扣减租户预算、重置该模型连续失败计数。模型连续失败达到 2 次时，从该次失败的 now_ms 起开启 60,000ms 熔断（期间不作为候选）；熔断到期后允许再次尝试并重新计数。
7. 成功返回 {"request_id","status":"ok","model_id","region","estimated_cost_cents","fallback_used":bool,"attempts":[{"model_id","ok","error"}]}；全部候选失败返回 {"request_id","status":"unavailable","reason":"all_upstreams_failed","attempts":[...]}。fallback_used 在选中的不是排序第一个候选时为 true。
8. HTTP：GET /health 返回 200 {"status":"ok"}；POST /v1/route 接收单条请求 JSON，成功返回 200，reason 为 quota_exceeded 或 tenant_budget_exhausted 返回 429，no_eligible_model 或 all_upstreams_failed 返回 503，响应体为上述结果 JSON；非法 JSON 返回 400。服务应可被测试在同一进程线程中启动并关闭。

交付物：gateway/__init__.py（导出 Router、create_server）、gateway/router.py、gateway/server.py、tests/test_router.py（覆盖硬约束、四种策略、配额窗口、预算、上游降级、熔断与 HTTP）、README.md。
