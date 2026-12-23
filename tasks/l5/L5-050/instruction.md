场景：数据团队需要把多张原始 CSV 表与指标定义整理为可发布的数据产品包，并在交付前完成 schema、主键、空值、外键、行数、指标复算与对账验收。

工作区 `input/` 包含：
- `contract.json`：`{tables: {<table>: {columns: [{name, type（TEXT|INTEGER|REAL）, nullable 布尔, pk 布尔}], foreign_keys: [{column, ref_table, ref_column}]（可省略）, row_min（可省略）}}}`；
- `tables/<table>.csv`：UTF-8 CSV，含表头（列集合需与契约一致，顺序可不同）；
- `metrics.json`：`{definitions: {<指标名>: SQL 查询（返回单行单列数字）}, expected: {<指标名>: 数字}}`。

请用 Python 3.11 标准库实现包 `data_product`，提供命令 `python -m data_product build --input input --out product`，不得联网与使用第三方库。

验收规则：
- contract/metrics JSON 解析失败、表缺失或表头列集合与契约不一致记 `SCHEMA_MISMATCH`（后者为阻断问题；JSON 损坏与结构缺失为输入错误退出码 2）。
- 质量检查与阻断问题：字段按声明类型解析失败记 `TYPE_MISMATCH`；非空列出现空值或主键列为空记 `NULL_VIOLATION`；主键重复记 `PK_VIOLATION`；外键非空值在引用表引用列中不存在记 `FK_VIOLATION`；行数小于 row_min 记 `ROW_COUNT_TOO_LOW`；指标复算值与 expected 的绝对误差大于 1e-6 记 `METRIC_MISMATCH`；指标 SQL 执行失败记 `METRIC_ERROR`。
- 存在阻断问题：accepted 为 false、退出码 1，product 中只写 `quality-report.json`，不写数据表、data_card 或 manifest；全部通过退出码 0，写出：
  - `product/tables/<table>.csv`：按契约列顺序输出，行按主键元组升序稳定排序，统一使用 `\n` 行尾与最小引号策略，文件以单个换行结尾；
  - `product/metrics.json`：按指标名升序的 `{metric: 复算值数值}`；
  - `product/data_card.json`：`{tables: 按表名升序，每项含 name、row_count、columns（契约列顺序，每项 name/type/nullable/pk）、sha256、metrics: 与该表无关不填}`，以及 `metrics`（定义与复算值）、`generated_from`（`contract.json` 与 `metrics.json` 的 sha256）；
  - `product/manifest.json`：`files` 按相对 product 的 path 升序（每项 path、sha256、size），`bundle_sha256` 按 `path:sha256` 每行拼接后 sha256；
  - `product/quality-report.json`：`{accepted, checks: [{code, table, detail, passed}] 按 (code, table, detail) 升序, metrics: [{name, actual, expected, passed}] 按 name 升序, issues: [{code, table, detail}] 按 (code, table, detail) 升序, summary: {table_count, total_rows, issue_count}}`。
- 所有输出无时间戳，相同输入重复运行字节一致（product 内所有文件固定）。

交付物为 `data_product` 包、`__main__.py` 与最少使用说明。
