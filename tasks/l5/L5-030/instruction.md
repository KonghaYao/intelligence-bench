你需要在 /workspace/transcode-dispatch 完成一个视频转码任务派发项目：为每个转码作业选择满足编解码器、分辨率、GPU、CPU、带宽、地域和存储容量约束的转码节点及同区域存储，并安排不超并发上限的开始时间。

项目目录已提供：
- data/nodes.json：转码节点列表。字段 id、region、supported_codecs、max_resolution（"720p"、"1080p" 或 "4k"）、gpu_count、cpu_cores、bandwidth_mbps、speed_factor（>=0.1，数值越大越快）、max_concurrent_jobs、price_cents_per_min、online。
- data/storages.json：存储列表。字段 id、region、capacity_gb、used_gb、price_cents_per_gb、online。
- data/jobs.json：作业列表。字段 id、codec、resolution、gpu_required、min_bandwidth_mbps、cpu_cores、source_size_gb、output_size_gb、estimated_minutes、arrival_minute、deadline_minute、max_cost_cents、priority（1 最大）、allowed_regions（允许的节点与存储 region 列表）。
- tests/test_smoke.py：基础检查。

实现 Python 3.11 标准库包 transcode_dispatch：
- 导出函数 plan_transcode(nodes, storages, jobs) -> dict。
- CLI：python -m transcode_dispatch.cli plan --nodes data/nodes.json --storages data/storages.json --jobs data/jobs.json [--out plan.json]。
非法配置抛 ValueError，CLI 退出码 2。

规则：
1. 作业按 (priority 升序, arrival_minute 升序, jobs 输入顺序) 处理；已派发的作业占用节点并发槽位与存储容量，且这些占用在后续作业规划时保持累计。
2. 节点资格：online=true；job.codec 在 supported_codecs 中；节点 max_resolution 的能力等级不低于 job.resolution（720p < 1080p < 4k）；gpu_required 为 true 时 gpu_count >= 1；cpu_cores >= job.cpu_cores；bandwidth_mbps >= job.min_bandwidth_mbps；按 720p=1、1080p=2、4k=3 的映射需由实现校验。
3. 存储资格：online=true；region 与所选节点相同且在该 region 属于 job.allowed_regions；used_gb + 本批次已预留输出容量 + job.output_size_gb <= capacity_gb。
4. 时间约束：runtime = max(1, ceil(estimated_minutes / speed_factor))。为作业在节点上选择最早可行 start_minute：start_minute >= arrival_minute，且 [start_minute, start_minute + runtime) 区间内该节点重叠的已派发作业数小于 max_concurrent_jobs，并且 end_minute = start_minute + runtime <= deadline_minute。如果存在多个可行开始时间，取最小的一个。
5. 成本：transcode_cents = runtime * node.price_cents_per_min；storage_cents = job.output_size_gb * storage.price_cents_per_gb；total_cost_cents = transcode_cents + storage_cents，必须 <= job.max_cost_cents。在所有可行 (node, storage) 组合中选择 total_cost_cents 最小的组合；同成本按 (start_minute, node.id, storage.id) 字典序。
6. 未派发原因按以下优先级判定：没有满足在线、编解码器、分辨率、GPU、CPU、带宽要求的节点 -> "no_matching_node"；存在规格匹配节点但没有节点与存储同属 job.allowed_regions 且存储在线 -> "no_matching_storage"；组合因时间区间或 deadline 无法安排 -> "sla_infeasible"；存储累计容量不足 -> "storage_capacity_exhausted"；成本超过 max_cost_cents -> "cost_exceeded"。
7. 输出 JSON：{"assignments":[{"job_id","node_id","storage_id","region","runtime_minutes","start_minute","end_minute","cost_breakdown":{"transcode_cents","storage_cents"},"total_cost_cents"}],"unassigned":[{"job_id","reason"}],"summary":{"total_cost_cents":int,"peak_concurrency_by_node":{node_id:最大重叠数}}}。assignments 与 unassigned 按实际处理顺序输出；summary 统计全部 assignments。
8. 不修改入参；相同输入两次调用结果一致。

交付物：transcode_dispatch/__init__.py、transcode_dispatch/cli.py、tests/test_planner.py（覆盖硬件匹配、同区域存储、累计存储容量、并发时间窗、成本最优与所有原因）、README.md。
