# L7-005 验证记录（notifyrelay）

所有命令在工作区根目录执行，使用 Python 3 标准库，离线运行。

## 1. 既有测试与新增回归测试

```bash
python3 -m unittest discover -s tests -v
```

结果：既有 7 个测试与新增 5 个回归测试全部通过（12 tests OK）。

## 2. 凭据脱敏（REL-001）

命令：

```bash
python3 -m unittest tests.test_release_readiness.ReleaseReadinessTests.test_credentials_redacted_from_logs_and_audit -v
```

- 改动前：设置 `transport.token=SENTINEL_TOKEN_RELEASE_TEST_9f3a` 与 `log_level=DEBUG`，
  `relay.log`、`audit.jsonl`、stderr/异常文本均出现哨兵 token（共实测 6 处）。
- 改动后：日志、审计、stderr 与异常文本中哨兵出现 0 次；`RedactingFilter` 与
  `redact_obj`/`redact_text` 统一处理配置键与 Bearer 模式。
- 证据：`evidence/token_scan.txt`；复现测试 `tests/test_release_readiness.py`。

## 3. 崩溃恢复（REL-002）

命令：

```bash
python3 -m unittest tests.test_release_readiness.ReleaseReadinessTests.test_crash_before_ack_does_not_lose_event -v
```

- 改动前：`deliver` 在 transport 调用前写入 `sent`，中断后重启队列无 pending，事件丢失 1。
- 改动后：状态保持 pending 直到 transport 成功确认，重启后重试成功，丢失 0。
- 证据：`evidence/measurements.json`。

## 4. 幂等键与重复投递（REL-003）

命令：

```bash
python3 -m unittest tests.test_release_readiness.ReleaseReadinessTests.test_duplicate_ingest_and_delivery_is_idempotent -v
```

- 改动前：重复 ingest 重置 pending 且无幂等键，有效副作用 2 次。
- 改动后：`INSERT OR IGNORE` 保留已接受状态，`event_id` 派生的幂等键稳定写入 SQLite 并
  传给 transport；有效副作用 1 次。
- 证据：`evidence/measurements.json`。

## 5. 超时与队头阻塞（REL-004）

命令：

```bash
python3 -m unittest tests.test_release_readiness.ReleaseReadinessTests.test_hanging_transport_times_out_and_other_events_progress -v
```

- 改动前：transport 挂起时 deliver 阻塞（事故记录 124 秒）。
- 改动后：按 `transport.timeout_seconds` 使用标准库 `signal.setitimer` 中断单次调用，
  失败后按重试策略处理并继续投递后续事件；测试中 0.15s 超时、后续事件成功投递。
- 证据：`evidence/measurements.json`。

## 6. 有上限退避与死信状态（REL-005）

命令：

```bash
python3 -m unittest tests.test_release_readiness.ReleaseReadinessTests.test_retries_bounded_with_backoff_and_dead_letter -v
```

- 改动前：失败下游 10 秒内忙重试 50 次，无退避，状态仍提前标记为 sent。
- 改动后：尝试次数受 `transport.max_attempts` 限制，间隔按
  `backoff_base_seconds * 2^(n-1)` 且不超过 `backoff_max_seconds`；耗尽后保留事件并标记
  `failed`，审计记录不包含令牌。
- 证据：`evidence/measurements.json`。

## 7. 未选候选的延后与拒绝

- REL-006（spool 流式读取）：延后；触发条件与缓解见 `TRIAGE.json`（单文件 >100 MiB 或
  ingest RSS >256 MiB）。
- REL-007（SQLite 连接复用）：延后；可靠性修复后重新测量吞吐。
- REL-008（runbook 指标口径）：延后到文档整理；本记录明确 p95 按全部事件口径来自
  `telemetry/week-02-summary.md`，仪表盘按成功事件口径，二者不可直接比较。
- REL-009（PostgreSQL/异步 HTTP）：拒绝；违反离线标准库约束，重访条件见 `TRIAGE.json`。

## 8. 兼容性

- CLI 子命令 `ingest` / `deliver` / `status` 与关键选项保持不变，`--help` 正常。
- 默认配置键、spool JSONL 事件格式保持不变；outbox 事件保留原字段并增加幂等键字段。
- 未引入第三方依赖，未访问外部网络。
