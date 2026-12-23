你需要在 /workspace/ci-dispatcher 完成一个测试任务派发项目：把待运行的测试作业拆分为分片，选择合规的 CI runner，并排出每个 runner 上的执行时间表。

项目目录已提供：
- fixtures/runners.json：runner 清单。字段：id、os、arch、labels（列表）、cpu_slots、mem_mb、gpu_count、max_slots（该 runner 最多接收的分片数）、shift_minutes、cost_cents_per_min、available_at_minute、online。
- fixtures/jobs.json：测试作业清单。字段：id、tests（测试数量）、required_labels、os（可空）、arch（可空）、gpu_required（布尔）、cpu_slots、mem_mb、work_minutes、max_shards、depends_on（作业 id 列表）。
- tests/test_smoke.py：基础接口检查。

请用 Python 3.11 标准库实现包 ci_dispatcher 及命令：
python -m ci_dispatcher.cli plan --runners fixtures/runners.json --jobs fixtures/jobs.json [--out plan.json]
未指定 --out 时输出到 stdout。正常输出退出码 0；参数或 JSON 非法时退出码 2。

派发与资源约束：
1. 每个作业可拆成 s 个分片，1 <= s <= min(max_shards, tests)。所有分片按测试数尽量均分：每个分片 tests 为正整数，总和等于作业 tests，任意两个分片测试数之差不超过 1。
2. 分片预计耗时 est_minutes = max(1, ceil(work_minutes * shard_tests / tests))。分片只能放到满足以下条件的 runner：online 为 true；required_labels 是 runner.labels 的子集；作业指定 os 或 arch 时必须匹配；gpu_required 为 true 时 runner.gpu_count>=1；作业 cpu_slots <= runner.cpu_slots 且 mem_mb <= runner.mem_mb；该 runner 已分配分片数小于 max_slots。
3. 同一 runner 上的分片串行执行且不能重叠：首个分片的 start_minute 等于 runner.available_at_minute，之后依次累加 est_minutes。runner 的最后一个 end_minute 不得超过 available_at_minute + shift_minutes。
4. 依赖约束：若作业 J 依赖作业 D，则 D 的所有分片必须全部结束（max end_minute）后才能开始 J 的任一分片（min start_minute >= D 的最大 end_minute）。由于 runner 时间表依赖分配结果，允许按依赖拓扑顺序处理作业；若图中存在环，则环中及被其阻塞的作业放入 unassigned，reason 为 "dependency_cycle"；依赖作业未成功派发时，后续作业 reason 为 "dependency_failed"。
5. 在满足全部约束的前提下尽量减少总费用 sum(est_minutes * cost_cents_per_min)；同费用下尽量减少最晚完成分钟数。允许使用贪心或有限搜索，但隐藏测试会给出总费用与完工时间的上限。
6. 输出 JSON：{"assignments":[{"job_id","shard_index","shard_count","runner_id","tests","start_minute","end_minute","cost_cents"}], "unassigned":[{"job_id","reason"}]}。shard_index 从 0 开始；assignments 按 (runner_id, start_minute, job_id, shard_index) 排序；unassigned 按作业输入顺序。无法满足资源或时间窗口的作业 reason 为 "no_feasible_runner"。
7. 同时导出函数 plan(runners: list[dict], jobs: list[dict]) -> dict，且不修改入参。

交付物：ci_dispatcher/__init__.py（导出 plan）、ci_dispatcher/cli.py、tests/test_planner.py、README.md。
