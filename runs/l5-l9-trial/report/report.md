# intelligence-bench L5–L9 候选题测试报告（候选阶段）

- 生成时间：`2026-12-22T22:26:24+08:00`
- 状态：**候选阶段试跑，不是正式评测成绩**
- 范围：L5（50）、L6（30）、L7（20）、L8（1）、L9（0，预留）

> 本试验只对 L5/L6 执行了模型解题与自动检查；L7 缺少题目依赖的既有仓库/工作区，L8 需专家评审，L9 按 RFC-0002 预留无数据集。详细证据见各节。

## 1. 总体结果

| 层级 | 题量 | 状态 | deepseek-flash (effort=high) | qwen3.8-27b | 参考实现/测试自检 |
|---|---:|---|---:|---:|---:|
| L5 | 50 | runnable_with_synthesized_tests | 33/50 (66.0%) | 5/50 (10.0%) | 43/50 (86.0%) |
| L6 | 30 | runnable_with_synthesized_tests | 5/30 (16.7%) | 0/30 (0.0%) | 18/30 (60.0%) |
| L7 | 20 | blocked_missing_workspace | blocked | blocked | manual |
| L8 | 1 | blocked_manual_review | blocked | blocked | manual |
| L9 | 0 | reserved_no_dataset | - | - | - |

说明：L5/L6 通过率按 `pass / 该层全部题数` 计算；JSON 解析失败、输出截断、检查脚本超时均记为未通过。参考实现由生成验收脚本的同一模型在给定验收条件与参考语义下完成，仅用于验证合成检查是否可满足，不代表模型正式能力。

### 候选题缺陷与测试适配（重要）

- 候选题集不是正式 Harbor 任务包：`candidates/` 只有题面/验收 JSONL，`tasks/l5`..`tasks/l9` 只有占位 README；本试验的 L5/L6 检查脚本是按题目元数据合成的候选阶段检查，不是正式隐藏测试。
- L5-021..L5-030 的题面声称项目目录已提供 data/、fixtures/、mock_providers.py 或 tests，但 candidates/l5.jsonl 只包含题面文本，没有随包文件；本次合成的检查脚本在临时工作区副本中注入了按题面推导的最小 fixture/mock，可能降低或改变这些题的实际难度。
- L5-042 的题面声称工作区已有 legacy_users.py、legacy_inventory.py、legacy_orders.py，但候选题包未提供；检查脚本在临时副本中注入了按题面推导的最小遗留模块。
- L6-019..L6-024 的题面引用仓库附带的 v1 状态/fixture，但 candidates/l6.jsonl 未附带任何文件；这些题的交付物本身也要求生成 v1 fixture，因此检查把求解方交付的 fixture 产物纳入验证，存在解释不确定性。preflight 共标记 37 道 L5/L6 题存在未随包提供的工作区文件，详见 `preflight.json`。
- L7 的 20 道题全部依赖既有 baseline 仓库/工作区，候选包未提供任何文件；`preflight.json` 中 20/20 标记为 `blocked_missing_workspace`。

- L5-013、L5-022..L5-030、L5-031、L5-037、L5-038、L5-039、L5-042、L5-044、L5-046、L5-047、L6-008、L6-011、L6-012 的合成检查在参考实现自检后做了修正（路径重定向前缀、临时 fixture/遗留模块/mock 注入、Pydantic 类路径处理、响应 status 与显式 success=false 的区分、时间戳/函数签名修正、接受题面允许的两种字段取值、修正 fixture 构造与锚点选择器、接受 stdout/stderr 结构化错误前缀、对齐 readers 列表格式）；L5-026 与 L5-030 还调整了触发配额/容量耗尽路径的测试数据。
- L6-001、L6-003、L6-006、L6-022、L6-023、L6-024、L6-026、L6-027 的检查脚本因生成截断/退化为正则片段而重新生成；common.strip_fences 改为选择最长代码围栏，生成脚本改用 AST 校验提取 Python 代码并将截断输出标为 invalid。
- L6-001、L6-003、L6-004、L6-006、L6-019、L6-020、L6-022、L6-023、L6-024、L6-028 在参考实现自检后修正了检查脚本缺陷：架构方向/插件扫描/路径、get_help 缓存/后端发现/迁移参数、--db 状态参数识别与 worker 候选顺序、错误输出路径选项误匹配/审计删除范围、重复健康失败 incident 计数（接受去重为 1 条或记录 2 条唯一事件）、list 输出同时含 tasks/jobs 别名时重复计数、SQL fixture 物化与超大 CLI 参数、快照 ID/临时目录计数、detected=false/lock PID/v2 标记、JSON v1 fixture 与状态文件支持、全局变量声明与 JSON 错误码接受。
- 参考实现阶段：L6-004、L6-006、L6-026、L6-027、L6-028、L6-029、L6-030 的参考输出曾因 API 截断/解析失败缺失，后以 effort=medium、max_tokens=131072 重新生成；当前 references_meta 80/80 为 ok（无参考输出解析失败）。

## 2. 能力细分（L5–L6）

| 能力 | 题量 | DeepSeek | Qwen | 参考实现 |
|---|---:|---:|---:|---:|
| L5.1 | 10 | 6/10 | 1/10 | 9/10 |
| L5.2 | 10 | 8/10 | 0/10 | 10/10 |
| L5.3 | 10 | 5/10 | 1/10 | 6/10 |
| L5.4 | 10 | 8/10 | 0/10 | 8/10 |
| L5.5 | 10 | 6/10 | 3/10 | 10/10 |
| L6.1 | 6 | 0/6 | 0/6 | 3/6 |
| L6.2 | 6 | 1/6 | 0/6 | 5/6 |
| L6.3 | 6 | 4/6 | 0/6 | 6/6 |
| L6.4 | 6 | 0/6 | 0/6 | 4/6 |
| L6.5 | 6 | 0/6 | 0/6 | 0/6 |

## 3. 错误类型

```json
{
  "deepseek": {
    "test_failure": 37,
    "pass": 38,
    "parse_error": 4,
    "timeout": 1
  },
  "qwen": {
    "test_failure": 73,
    "pass": 5,
    "parse_error": 2
  },
  "reference": {
    "pass": 61,
    "test_failure": 19
  }
}
```

### API 输出解析/截断失败

- deepseek（4 题）：`L6-005`、`L6-025`、`L6-026`、`L6-030`
- qwen（2 题）：`L6-002`、`L6-030`

### 缺失参考文档/无有效文件映射

- deepseek（4 题）：`L6-005`、`L6-025`、`L6-026`、`L6-030`
- qwen（2 题）：`L6-002`、`L6-030`

## 4. 测试有效性自检

参考实现未完成或未通过 19 道（含输出截断/JSON 解析失败的题目）；这些情况可能来自合成检查过严、验收条件歧义或参考实现自身不完整：

- `L5-009` (test_failure): base_audit_aggregation_task: audit depends_on is ['verify-exception:billing', 'verify:analytics', 'verify:crm']; audit earliest_day is 8 | base_summary_and_excluded_store_ids: estimated_closure_day is 8, expected 32 | deadline_20_still_outputs_plan_and_deadline_met_false: estimated_closure_day; deadline_met must be false | boundary_zero_backup_equality_excluded_sort_and_summary: audit depends_on
- `L5-024` (test_failure): fallback_order_down_skip_and_flag: AssertionError: fallback order mismatch: ['A', 'F1', 'R', 'F2']
- `L5-026` (test_failure): pytest_suite: pytest failed with exit 1:  ..F.F..                                                                  [100%]
=================================== FAILURES ===================================
________ WorkflowTests.test_failure_quota_and_dependency_failed_reasons ________

self = <test_workflow.WorkflowTests testMethod=test_failure_quota_and_dependency_failed_reasons>

    def test_fail
- `L5-028` (test_failure): pytest_suite: AssertionError: pytest failed with exit code 1
stdout=identical items, use -vv to show
E         Differing items:
E         {'approver_id': 'partial'} != {'approver_id': 'a'}
E         Use -v to get more diff

tests/test_release.py:229: AssertionError
_________ test_rollback_reverse_order_runner_selection_and_unavailable _________

    def test_rollback_reverse_order_runner_selection
- `L5-029` (test_failure): project_pytest_suite_passes: AssertionError: pytest failed with exit code 1: .......F..                                                       [100%]
=================================== FAILURES ===================================
______ DispatchTests.test_qa_triggers_by_requirement_domain_and_sampling _______

self = <test_dispatch.DispatchTests testMethod=test_qa_triggers_by_requirement_domain_an
- `L5-034` (test_failure): project_unittest_suite: returncode=1, tests_run=8, output='\ntest_disjoint_stale_edits_are_auto_rebased (test_doc_merge.MergeEditsTests.test_disjoint_stale_edits_are_auto_rebased) ... ok\ntest_duplicate_delivery_and_payload_mismatch (test_doc_merge.MergeEditsTests.test_duplicate_delivery_and_payload_mismatch) ... ok\ntest_missing_base_conflict_immutability_and_stable_order (test_doc_merge.MergeEdi
- `L5-035` (test_failure): project_unittests: project unittest suite failed with exit code 1: scape (test_saga.SagaCoordinatorTests.test_exceptions_are_retried_and_never_escape) ... FAIL
test_missing_or_failed_query_enters_manual_review_without_compensation (test_saga.SagaCoordinatorTests.test_missing_or_failed_query_enters_manual_review_without_compensation) ... ok
test_permanent_failure_compensates_in_reverse (test_saga.S
- `L6-002` (test_failure): cli_help_available: Traceback (most recent call last):
  File "<frozen runpy>", line 198, in _run_module_as_main
  File "<frozen runpy>", line 88, in _run_code
  File "/tmp/l5l9_ws_tz93_2pt/workspace/billing/__main__.py", line 1, in <module>
    from .cli import main
  File "/tmp/l5l9_ws_tz93_2pt/workspace/billing/cli.py", line 11, in <module>
    from .audit.service import AuditService
  File "/t
- `L6-004` (test_failure): recover_requeues_expired_lease: rc=0, state=leased, text={"now": 1797949467.372834, "recovered": 0, "task_ids": []}
 | recovered_task_can_complete: ep1=1, ep2=1 | single_success_record_after_recovery: success_records=0 | crash_recovery_succeeds: rc=0, state=running, text={"status": "idle", "worker": "crash-recovery-worker"}
 | object_metadata_consistent: object file 1e5dcbb59b753cb1d46e234d8f61802
- `L6-005` (test_failure): queue_limit_4_backpressure_and_drain: fifo: backpressure not observed with FIFO strategy; devfull: backpressure not observed with /dev/full strategy; dir: exact=False tail=
 | parallel_exporter_fault_isolation: exact=False alive=False degraded=True ids=[] tail={
  "error": "failed to start exporter:1:acceptance_crash_exporter: plugin acceptance_crash_exporter exited with code 17: ",
  "ok": false

- `L6-009` (test_failure): validate_valid_exit_zero: rc=1 stderr=Traceback (most recent call last):   File "<frozen runpy>", line 198, in _run_module_as_main   File "<frozen runpy>", line 88, in _run_code   File "/tmp/l5l9_ws_f6io4dun/workspace/splitplan/__main__.py", line 7, in <module>     sys.exit(main())              ^^^^^^   File "/tmp/l5l9_ws_f6io4dun/workspace/splitplan/cli.py", line 105, in main     return args.func
- `L6-020` (test_failure): acceptance_1_batch_and_poison_isolation: CheckFailure: first run in acceptance 1 exited 1; stderr='{"error": "no such column: updated_at", "kind": "OperationalError", "ok": false}\n' | acceptance_2_after_write_before_ack: CheckFailure: after_write_before_ack did not materialize effect file | acceptance_3_after_ack_doctor_repair: CheckFailure: after_ack_before_sink should leave task done | acceptan
- `L6-021` (test_failure): 6_v1_migrate_compact_idempotent: CheckFailure: no v1 fixture candidate could be migrated to a valid v2 store
- `L6-025` (test_failure): migrate_first_exit_zero: rc=1 stderr=/root/.local/bin/python3.11: No module named flowforge.__main__; 'flowforge' is a package and cannot be directly executed
 | migration_v2_schema: missing v2 tables: attempts,leases,partitions,rebalance_log,sink_receipts | inspect_v2_exit_zero: rc=1 output=/root/.local/bin/python3.11: No module named flowforge.__main__; 'flowforge' is a package and cannot be dir
- `L6-026` (test_failure): module_cli_available: rc=1 stderr=Traceback (most recent call last):
  File "<frozen runpy>", line 198, in _run_module_as_main
  File "<frozen runpy>", line 88, in _run_code
  File "/tmp/l5l9_ws_cakm621w/workspace/syncnote/__main__.py", line 1, in <module>
    from .cli import main
ModuleNotFoundError: No module named 'syncnote.cli' | scenario1: CheckFailure('replay failed for all scenario encodin
- `L6-027` (test_failure): cli_available: rc=1 stderr=Traceback (most recent call last):
  File "<frozen runpy>", line 198, in _run_module_as_main
  File "<frozen runpy>", line 88, in _run_code
  File "/tmp/l5l9_ws_1tzs0ua7/workspace/edgebuf/__main__.py", line 1, in <module>
    from .cli import main
ModuleNotFoundError: No module named 'edgebuf.cli'
 | replay_outage_runs: rc=1 stderr=Traceback (most recent call last):
  Fi
- `L6-028` (test_failure): maintenance_compaction_and_bounded_merge: expected ~80 segments before maintenance, got 1 | persistent_metrics_contract: metrics missing required categories: ['tombstone/deletion ratio', 'merge work'] | disk_pressure_replay_recovery: disk-pressure replay scenario reported zero disk mode transitions | replay_crash_reader_and_resume_metrics: interrupted migration/backfill scenario did not report mig
- `L6-029` (test_failure): tiering_stability_and_adaptation: tier_stable 未在指标中记录任何层级切换 | version_shadow_switch_rollback_recovery: 影子一致后 version_switch_state 未表现为已切换到版本 2: active=set() status=rolled_back rolled_back | burst_backpressure_and_drain: 指标中找不到压力/背压决策证据
- `L6-030` (test_failure): replay_accepts_documented_scenario: no scenario schema variant accepted | path_independence_all_runs_succeed: replay unavailable | global_key_ignores_absolute_workdir: replay unavailable | duplicate_access_hit_ratio_at_least_80pct: replay unavailable | hit_ratio_beats_v1_by_30_points: replay unavailable | corrupt_object_rebuilds: replay unavailable | sigkill_recovery_no_half_hit: replay unavailabl

### 已知遗留问题判定（参考实现缺陷 / 检查与题面歧义）

- L5-009（参考实现缺陷）：参考实现的 audit.depends_on 未包含 backup-expiry 终止任务，earliest_day/estimated_closure_day 计算（8 vs 32）与题面定义不一致；检查保持不变。
- L5-024（参考实现缺陷）：参考实现未按题面先依次耗尽当前工具 fallback 列表再尝试其余候选，顺序为 [A,F1,R,F2] 而非 [A,F1,F2,...]。
- L5-026/L5-028/L5-029/L5-034/L5-035（参考实现缺陷）：参考实现自带的 pytest/unittest 自测失败，属于参考实现自身不完整或 bug，检查按正常失败记录。
- L6-020（参考实现缺陷）：参考实现 scheduler.py 使用 updated_at 列而 schema 为 updated_at_ms，导致迁移后运行报 no such column: updated_at。
- L6-025（参考实现不完整）：参考实现仅生成 4 个 Python 文件，缺少 flowforge/__main__.py 与完整 migrate/replay CLI，无法按题面运行 python -m flowforge。
- L6-026/L6-027（参考实现不完整）：参考实现 __main__.py 引用不存在的 .cli 模块，且缺少 README/ADR/测试等交付物。
- L6-029（参考实现缺陷 + 场景字段歧义）：参考实现 timeline 分支未处理 query 动作，且场景访问频率字段与检查脚本使用的 access_pattern/access_schedule 约定不一致，导致 query_count=0、tier_transitions=0。
- L6-030（参考实现缺陷）：参考实现 cachectl.runtime 无法导入 _percentile，replay 启动即报错。
- L6-021（测试/参考解释歧义）：参考实现提供 fixtures/v1/records.json + python -m segstore.fixture 物化器，而非预物化 v1 段目录；检查无法通用地调用参考实现私有物化命令，暂记录为未解决。
- L6-004（未解决测试/参考差异）：参考实现无 --now 模拟时钟参数（仅 clock-file/部分环境变量），导致依赖 now 注入的租约/GC 检查无法按预期过期；另有对象元数据、自动回收策略与 workspace 污染相关检查失败，未逐项判定为参考缺陷或检查过严。
- L6-005（参考实现缺陷/限制）：参考实现未能观察到 FIFO 背压（队列上限/背压指标路径），且 exporter 插件启动崩溃时直接使 run 失败而未隔离其他并行 exporter。
- L6-028（未解决测试/参考语义差异）：参考实现自动合并生成 1 个段而非大量分段，metrics 字段命名与检查要求的能力类别不一致，replay 场景字段约定不一致导致 disk pressure/migration resume 指标为 0；测试已修正 UnboundLocalError 与结构化 JSON 错误码接受，其余未逐项判定。

## 5. L7–L9 说明

### L7（全部 blocked）

all 20 L7 candidate prompts assume a pre-existing repository/workspace (source, baseline tag, fixtures, tests) that is not shipped in candidates/ or tasks/l7/

已核对 20/20 道 L7 prompt 都要求接手一个既有仓库/工作区（含 baseline 标签、已有源码、测试、样例数据、遥测/工单材料等），但候选 JSON 只有题面文本，`tasks/l7/` 只有占位 README，没有任何可执行环境。因此无法在缺省候选题上复现 L7 验收；需要先为每题补充 baseline 仓库或改为自包含任务，再进入测试。

### L8（需人工/专家评审；单次模型尝试仅做预检）

L8-001 是原创研究题，验收包含证明可机检证书、性能门槛和两名评审的新颖性/严谨性/可复现性/显著性判定；当前没有正式自动评测器，无法给出可信自动通过率。

本次候选题阶段对 L8-001 做了一次 DeepSeek-V4.1-Flash（effort=high）单次文件映射尝试，并运行了自建预检（不是 L8 正式评分）：
- `deliverable_solution_dir`：通过（no solution/ Python files）
- `deliverable_baseline_py`：通过
- `deliverable_proof_dir`：通过
- `deliverable_benchmark_dir`：通过
- `deliverable_benchmark_runner`：通过
- `deliverable_report_md`：通过
- `solution_no_network_or_external_solver_imports`：通过
- `solve_mis_exact_small_graphs`：通过
- `proof_certificate_selfcheck`：失败（proof/check_certificate.py rc=1 stderr=data/from-root-20261222/konghayao/intelligence-bench/runs/l5-l9-trial/solutions/deepseek/L8-001/proof/check_certificate.py", line 17, in main
    assert y13 > y_）

该预检只覆盖交付物存在性、源码静态离线约束、`solve_mis` 在小型独立图集上的精确性，以及提交自带的证书检查脚本能否运行；理论证明链条、证书新颖性、隐藏基准性能门槛与两名专家评审均未验证。因此即使预检通过也不得视为 L8 通过；本次预检本身在证书自检项失败。

### L9（预留）

按 RFC-0002 与 `tasks/l9/README.md`，L9 仅保留定义、无正式数据集与评测方法；无 `candidates/l9.jsonl`，本次不评测。

## 6. 限制

- 候选题集不是正式 Harbor 任务包；本报告不是正式评测结果。
- L5/L6 的自动检查由 LLM 依据题面/验收/参考语义合成，未经过人工逐题审计，可能过严或过松；参考实现自检仅能排除明显不可满足的检查。
- L5/L6 题目要求工作区实现；本次给模型的协议是单次返回完整文件映射 JSON，不提供多轮工具/调试环境，和正式 L5–L7 多步执行设定存在差距。
