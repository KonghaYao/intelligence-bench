你需要在 /workspace/release-orchestrator 完成一个发布编排项目：为多仓库发布步骤选择执行 runner、工具与审批人，安排满足依赖、并发、资源锁和时间约束的执行顺序，并生成逆序回滚计划。

项目目录已提供：
- data/repos.json：仓库列表。字段 repo、allowed_tools。
- data/runners.json：执行器列表。字段 id、tools、environments、regions、secret_scopes（可访问的仓库名列表）、max_parallel（同一时刻最多并发步骤数）、cost_cents_per_min、online。
- data/approvers.json：审批人列表。字段 id、scopes（可审批仓库列表）、can_approve（风险等级列表，如 ["low","medium"]）、on_call（布尔）、max_pending、current_pending。
- data/release.json：发布单。字段 release_id、environment、region、change_risk（"low"、"medium"、"high"）、requires_approval、freeze_window、steps（数组，每项含 id、repo、action、tool_candidates（按偏好顺序）、rollback_tool_candidates（按偏好顺序）、estimated_minutes、depends_on、needs_lock（可空字符串））。
- tests/test_smoke.py：基础检查。

实现 Python 3.11 标准库包 release_orchestrator：
- 导出函数 plan_release(repos, runners, release, approvers) -> dict。
- CLI：python -m release_orchestrator.cli plan --repos data/repos.json --runners data/runners.json --release data/release.json --approvers data/approvers.json [--out plan.json]。
非法配置抛 ValueError，CLI 退出码 2。

规则：
1. 发布前校验：若 release.freeze_window 为 true，返回 status="blocked"、reason="freeze_window"；若任一步引用未知 repo 或 release 信息缺少必要字段，返回 blocked、reason="unknown_repo"；依赖成环返回 blocked、reason="dependency_cycle"。
2. 审批：若 requires_approval 为 true，从 approvers 中选择 on_call=true、scopes 包含发布步骤涉及的全部 repo、can_approve 包含 change_risk 且 current_pending < max_pending 的审批人，按 (current_pending, id) 选择最小者并记入 approval；找不到则返回 blocked、reason="no_approver"。若 requires_approval 为 false，approval 为 {"required": false, "approver_id": null}。
3. 步骤的 (runner, tool) 对必须满足：runner.online 为 true；environment 在 runner.environments 中；release.region 在 runner.regions 中（或 runner.regions 含 "global"）；step.repo 在 runner.secret_scopes 中；tool 同时存在于 repo.allowed_tools、step.tool_candidates 与 runner.tools 中。
4. 从分钟 0 开始做确定性调度。只有 depends_on 都已成功排期的步骤才就绪；每轮按 release.steps 输入顺序处理就绪步骤。对每个步骤，在所有合法 (runner, tool) 对中计算允许的最早 start_minute：start_minute 必须 >= 所有依赖步骤的最大 end_minute；在 [start, start+estimated_minutes) 区间内，runner 的已排步骤重叠数必须小于 runner.max_parallel；若 needs_lock 非空，该锁在该区间内不能被任何已排步骤占用（同一锁的区间不得重叠）。在所有可行对中，按 (end_minute 升序, tool_candidates 中的下标升序, runner.cost_cents_per_min 升序, runner.id 升序) 选择；若同一 runner 下多个 tool 可行，优先更靠前的 tool 候选。cost_cents = estimated_minutes * runner.cost_cents_per_min。
5. 若步骤没有合法的 (runner, tool) 对，进入 unscheduled，reason="no_eligible_runner"；若其依赖未成功排期，reason="dependency_failed"。存在 unscheduled 且没有阻塞性错误时，status="partial"；所有步骤均成功排期时 status="ready"。
6. 回滚计划仅针对成功排期的步骤，按 (end_minute, start_minute, 步骤在 release.steps 中的下标) 降序生成。每项从 step.rollback_tool_candidates 中选第一个被 repo.allowed_tools 允许且存在合法 runner 的工具，并在合法 runner 中按 (cost_cents_per_min, id) 选择最小者；找不到时将 status 记为 "unavailable"、reason="no_eligible_runner"，其余字段为 null。合法 runner 仍须满足 online、environment、region、secret_scopes 条件（不要求当前时间槽空闲）。
7. 输出 JSON：{"release_id","status":"ready"|"partial"|"blocked","reason":null|字符串,"approval":{"required":bool,"approver_id":str|null},"steps":[{"step_id","runner_id","tool","start_minute","end_minute","cost_cents","lock":str|null}],"rollback":[{"step_id","tool":str|null,"runner_id":str|null,"status":"ready"|"unavailable","reason":null|str}],"unscheduled":[{"step_id","reason"}],"total_cost_cents":int}。steps 按 start_minute、再按 release 输入顺序排序；unscheduled 按 release 输入顺序。

交付物：release_orchestrator/__init__.py、release_orchestrator/cli.py、tests/test_release.py（覆盖工具选择、并发、锁、审批、冻结、依赖环与回滚）、README.md。
