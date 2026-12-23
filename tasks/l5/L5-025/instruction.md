你需要在 /workspace/etl-placement 完成一个多区域 ETL 作业派发项目：为每个作业选择满足数据驻留合规、计算规格、存储容量、SLA 与成本约束的计算资源和存储资源，并支持作业依赖。

项目目录已提供：
- data/datasets.json：数据集清单。字段 id、home_region、size_gb、classification（"pii"、"internal" 或 "public"）、allowed_regions（允许处理/存放的区域列表）。输入数据和输出数据集都登记在这里。
- data/resources.json：资源清单。kind="compute" 的对象含 id、region、cpu、mem_gb、gpu_count、price_cents_per_min、queue_minutes、speed（数值，>=0.1）、transfer_cents_per_gb、max_jobs、online；kind="storage" 的对象含 id、region、capacity_gb、used_gb、price_cents_per_gb、online。
- data/jobs.json：作业清单。字段 id、priority（1 最大）、input_datasets（id 列表）、output_dataset（id）、cpu、mem_gb、gpu_count、estimated_minutes、sla_minutes、max_cost_cents、depends_on（作业 id 列表）。
- tests/test_smoke.py：基础检查。

请用 Python 3.11 标准库实现包 etl_placement 与 CLI：
python -m etl_placement.cli plan --datasets data/datasets.json --resources data/resources.json --jobs data/jobs.json [--out plan.json]

派发规则：
1. 作业处理顺序必须满足依赖；同一时刻有多个就绪作业时按 (priority 升序, jobs.json 中的输入顺序) 选取。依赖成环时把环中及受其阻塞的作业放入 unassigned，reason="dependency_cycle"；依赖作业未成功派发时，当前作业 reason="dependency_failed"。
2. 对每个作业枚举在线 compute 与在线 storage 组合。compute 必须满足 cpu/mem_gb/gpu_count 需求，且已分配作业数小于 max_jobs。所有输入数据集和输出数据集的 allowed_regions 都必须包含 compute.region。
3. 合规约束：若任一输入或输出数据集的 classification 为 "pii"，则 compute.region 必须等于所有 PII 数据集的 home_region，且存储资源 region 也必须等于该 home_region；不同 home_region 的 PII 数据不能在同一作业处理，直接视为不合规。
4. 存储必须与所选 compute 同 region，且 used_gb 加上本批次已为其他作业预留的输出大小加上当前输出数据集 size_gb 后不超过 capacity_gb。作业成功派发后立即占用该存储容量与 compute 的一个 max_jobs 名额。
5. 时间与成本：shard 速度换算后的运行分钟 runtime = max(1, ceil(estimated_minutes / speed))；总时间 = queue_minutes + runtime，必须 <= sla_minutes。总成本 total_cost_cents = price_cents_per_min * runtime + storage.price_cents_per_gb * output_size_gb + transfer_cents_per_gb * 跨区数据集大小之和；跨区数据集指 home_region 不等于 compute.region 的输入与输出数据集。总成本必须 <= max_cost_cents。优先选择 total_cost_cents 最小的合规组合；同成本按 (compute.id, storage.id) 字典序。
6. unassigned 的 reason 按以下优先级判定：找不到满足规格且在线的 compute -> "no_matching_compute"；存在满足规格的 compute 但无任一区域满足 allowed_regions/PII 合规 -> "compliance_blocked"；合规 compute 的 max_jobs 均用尽 -> "compute_capacity_exhausted"；无满足 region 的在线存储 -> "no_matching_storage"；存储容量不足 -> "storage_capacity_exhausted"；cost 或 SLA 超限 -> "cost_or_sla_exceeded"。
7. 输出 JSON：{"assignments":[{"job_id","compute_id","storage_id","region","input_datasets","output_dataset","runtime_minutes","total_minutes","cost_breakdown":{"compute_cents","storage_cents","transfer_cents"},"total_cost_cents"}], "unassigned":[{"job_id","reason"}]}。assignments 按实际处理顺序输出，unassigned 按作业输入顺序输出。
8. 导出函数 plan(datasets, resources, jobs) -> dict，不修改入参；配置非法（缺字段、非正容量、未知数据集）抛 ValueError，CLI 退出码 2。

交付物：etl_placement/__init__.py、etl_placement/cli.py、tests/test_placement.py、README.md。
