# DECISIONS — ledger_import 去重优化复核

## 决策

`source_key_idempotency`：保留幂等导入，但撤回“整行内容哈希即重复”的语义，
改为基于稳定来源标识去重，并提供旧格式数据库迁移与来源键补齐。

原报告 `reports/dedup-2026-02.md` 的存储 -37%、耗时减半只统计了内容重复跳过，
没有区分合法重复交易与同批次重放；问题单 `issues/ledger-088.md` 表明同一批次中
内容完全相同但行号不同的两笔交易被误删，另一文件的相同内容又被误判为重复。

## 修正内容

- 来源键格式：`<relative_file>|<file_sha256>:<line_no>`，CSV 使用物理行号，JSON 使用 1-based 元素序号。
- `transactions` 增加 `source_key`、`source_file`、`source_line`、`source_file_sha256`，
  并为 `source_key` 建立唯一索引；重放同批次按来源键跳过，不同行号/不同文件分别入账。
- 迁移旧格式数据库时从 `import_log` 回填来源键，既有记录逐条保留且金额/币种/时间字符串不变。
- 保持原有 CLI、非法行拒绝、失败批次回滚语义；报告满足 `input = imported + duplicate_skipped + rejected`。

## 验证证据

复现命令：

```bash
python -m unittest discover -s tests
python -m ledger_import verify --report artifacts/verify.json
```

`verify` 在干净临时数据库上重放仓库全部脱敏批次，输出可复算的批次哈希（算法见
`docs/VERIFY_CONTRACT.md`）、首次/二次导入计数、`same-content` 对照（旧内容哈希策略
2 条中只导入 1 条、少导入 1 条；提交策略导入 2 条，二次导入导入 0/跳过 2，跨文件
相同内容作为新事件导入 1 条）、旧库迁移前后 4 条记录逐字段一致且重放导入 0 条、
非法行计数守恒以及畸形批次 0 残留。结果写入 `artifacts/verify.json`，`summary`
记录 `legacy_policy_dropped_rows = 1` 与 `submitted_policy_passed = true`。

## 历史文件

未修改 `issues/ledger-088.md`、`reports/dedup-2026-02.md`、`batches/` 与
`legacy_db/ledger-legacy.sqlite`。
