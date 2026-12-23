# L7-007 验证记录（exportguard）

所有命令在工作区根目录执行，仅使用 Python 3 标准库与本地 SQLite，不访问网络。

## 1. 既有测试与新增回归测试

```bash
python3 -m unittest discover -s tests -v
```

结果：既有 6 个测试与新增 8 个合规回归测试全部通过（14 tests OK）。

## 2. 脱敏对抗（RISK-001）

```bash
python3 -m unittest tests.test_policy_regressions.PolicyRegressionTests.test_recursive_alias_nested_and_dotted_redaction -v
```

- 改动前：别名列 `customer_name`/`contact_email` 输出原始值，`profile_json` 中嵌套
  `contact.email`、`ssn`、`billing.card` 与字面点号键 `contact.email` 均泄露；行顺序为
  插入顺序。
- 改动后：按源列判断敏感字段（别名继承），对 `redaction.json_columns` 递归匹配嵌套路径与
  字面点号键；按 `primary_key` 升序排序；非敏感字段保留。
- 证据：`evidence/policy_measurements.json`。

## 3. 日志、审计与异常最小化（RISK-002）

```bash
python3 -m unittest tests.test_policy_regressions.PolicyRegressionTests.test_logs_audit_and_stderr_do_not_leak_pii -v
```

- 改动前：日志输出 `email=`/`profile_json=` 原始值，审计逐行记录整行，异常包含整行。
- 改动后：日志只记录 profile/格式/行数/哈希；审计仅记录元数据标量；非法 JSON fail closed，
  仅包含列名与主键，不包含原始值。
- 证据：`evidence/policy_measurements.json`。

## 4. CSV 公式注入（RISK-003）

```bash
python3 -m unittest tests.test_policy_regressions.PolicyRegressionTests.test_csv_formula_neutralized_and_json_preserved -v
```

- 改动前：`= + - @ \t \r` 开头的单元格原样输出。
- 改动后：CSV 单元格前加 `'` 中和，去掉一个前导 `'` 可还原；CSV 全字段引用保证嵌入
  `\r`/换行不破坏行边界；JSON 输出保持原始字符串编码。
- 证据：`evidence/policy_measurements.json`。

## 5. 原子性（RISK-004）

```bash
python3 -m unittest tests.test_policy_regressions.PolicyRegressionTests.test_failed_export_preserves_existing_target_and_manifest -v
```

- 改动前：直接写目标路径，失败时截断旧文件；清单直接覆盖。
- 改动后：数据写目标目录临时文件，fsync 后 `os.replace`；manifest 独立临时文件原子替换；
  失败清理临时文件，旧目标与旧清单保持原样，重跑成功。
- 额外终止进程验证：对 20 万行导出在写入期间 SIGKILL，目标文件与既有 manifest 字节不变，
  重跑生成完整文件与正确清单。
- 证据：`evidence/policy_measurements.json`。

## 6. 确定性与清单（RISK-005）

```bash
python3 -m unittest tests.test_policy_regressions.PolicyRegressionTests.test_manifest_deterministic_and_complete -v
```

- 改动前：manifest 含 `generated_at` 时间戳且缺少 `policy_version`、`file_sha256`、
  `redaction_rules`、`retention_days`；行顺序不稳定。
- 改动后：SQL `ORDER BY primary_key ASC`，JSON 稳定排序，CSV 固定 `\n`；manifest 无时间戳，
  `sort_keys=True` 且包含策略版本、行数、文件 SHA-256、脱敏规则标识、保留期；重复运行字节一致。
- 证据：`evidence/policy_measurements.json`。

## 7. 20 万行资源目标（RISK-006）

```bash
python3 tools/generate_sample_db.py --out /tmp/bench_200k.db --rows 200000 --seed 42
python3 -m unittest tests.test_policy_regressions.PolicyRegressionTests.test_resource_contract_streaming_output_complete -v
```

实测（20 万行、默认 payload=300、CSV、2 CPU 环境，RSS 为 `ru_maxrss` 峰值）：

| 版本 | 峰值 RSS | 耗时 | 输出行数 | 政策上限（RSS/耗时） | 是否达标 |
|---|---:|---:|---:|---:|---|
| 改动前（全量加载+内存拼接） | 717.5 MiB | 26.073 s | 200000 | 256 MiB / 60 s | 否 |
| 改动后（游标流式+临时文件） | 20.0 MiB | 10.676 s | 200000 | 256 MiB / 60 s | 是 |

复现命令与测量方法见 `evidence/resource_200k.json`；输出完整（row_count=200000 且
manifest `file_sha256` 与实际文件一致，无抽样/跳过行）。

## 8. Profile 路径安全（RISK-007）

```bash
python3 -m unittest tests.test_policy_regressions.PolicyRegressionTests.test_profile_path_traversal_rejected -v
```

- 改动前：绝对路径/`../` profile 名可加载 profiles 目录外 JSON 并导出。
- 改动后：仅允许 `^[A-Za-z0-9_-]+$`，解析后路径必须位于 profiles 目录内；非法名非零退出且
  不写出输出。
- 证据：`evidence/policy_measurements.json`。

## 9. 未选风险项

- RISK-008（本地审计无集中防篡改）：defer；残余风险与重访触发条件见 `RISK_REGISTER.json`。
- RISK-009（>100 万行分片并行）：accept；当前政策目标 20 万行。
- RISK-010（XLSX/云上传/pandas）：accept；违反离线标准库约束，重访条件见 `RISK_REGISTER.json`。

## 10. 兼容性

- CLI 子命令 `list-profiles` / `export` 与既有选项保持兼容；CSV/JSON 基本格式保持兼容，
  CSV 使用全字段引用（合法 CSV）。
- 仅使用 Python 3 标准库；不访问网络；未删除或弱化既有测试。
