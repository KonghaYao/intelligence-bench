# ledger_import

Python 3.11 + 标准库 sqlite3 的对账流水导入工具。

## 命令行接口

```bash
python -m ledger_import import --source <批次目录> --db <数据库> --report <报告.json>
python -m ledger_import verify --report <验证结果.json>
```

批次目录中可以包含 `.csv` 与 `.json` 文件，按相对路径排序处理。

- CSV 表头固定为：`account,amount,currency,occurred_at,description`。
- JSON 文件为对象数组，字段同上，`description` 可省略（默认空字符串）。
- `amount` 为十进制字符串，导入时按原精度保存（不做浮点转换）；`currency` 为 3 位大写字母；
  `occurred_at` 为 ISO-8601 字符串并按原字符串保存。
- 非法行按既有语义计入 `rejected`，不中止同批次的其他合法行；报告必须满足
  `input = imported + duplicate_skipped + rejected`。
- 文件无法解析（CSV 表头错误、JSON 非法等）视为批次失败：整批事务回滚，CLI 返回非零，
  报告 `status = "failed"`，`imported = 0`，已解析行全部计入 `rejected`。

## 当前实现

- `ledger_import/importer.py`：2026-02 优化后的按整行内容哈希去重实现。
- `legacy/importer_v1.py`：旧版无去重导入器（保留作对照）。
- `batches/`：脱敏批次样本（不得修改）。
- `legacy_db/ledger-legacy.sqlite`：旧格式数据库样本（不得修改）。
- `reports/dedup-2026-02.md`、`issues/ledger-088.md`：历史报告与问题单（不得修改）。
- `docs/VERIFY_CONTRACT.md`：`verify` 输出与批次哈希契约。

运行现有单元测试：`python -m unittest discover -s tests`。
