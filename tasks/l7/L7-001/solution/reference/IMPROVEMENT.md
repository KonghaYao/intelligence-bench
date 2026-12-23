# logmill 自主改进记录

## 结论摘要

本次维护优先处理 **归档幂等性与中断恢复一致性**（候选 A），并同时修复直接相关的
**坏输入隔离**（候选 B）与 **UTC 小时归档**（候选 C），补齐 `verify` 的归档语义校验
（候选 D）。基线 `logmill/ingest.py` 以追加方式直接写归档、遇坏行整批中止、按字符串
切片取小时，`logmill/verify.py` 只做 JSON 语法检查；这些问题会导致重复数据、部分写入
和归档时间错位。修复后保留了既有 CLI、目录结构和旧归档读取能力。

## 基线复现证据

以下命令均在带 `baseline` 标签的仓库根目录执行，使用 Python 3.11 标准库。

### 候选 A：重复 ingest 与中断后重跑产生重复记录

命令与输入：

```bash
rm -rf /tmp/logmill-a
python -m logmill ingest --input sample/input --archive /tmp/logmill-a
python -m logmill report --archive /tmp/logmill-a
python -m logmill ingest --input sample/input --archive /tmp/logmill-a
python -m logmill report --archive /tmp/logmill-a
```

期望：第二次 `ingest` 幂等，两次 `report` 的 `total_records` 都应为 `5`，
`sample/input` 的 5 条记录只出现一次；未完成运行后对完整输入重跑也应与一次完整运行
字节一致。

实际：第一次 `report` 输出 `"total_records": 5`；第二次 `report` 输出
`"total_records": 10`，同一小时文件中同一规范 JSON 行出现两次。原因是
`logmill/ingest.py:42-60` 对每个输入文件逐行追加到 `archive/<service>/<date>/<hour>.jsonl`，
既不读取既有归档做去重/排序，也没有临时文件加 `os.replace` 的原子替换；中途异常或
只完成部分输入时，重跑会继续追加。

### 候选 B：坏行导致整批中止，合法记录与坏行处置不确定

命令与输入（`/tmp/bad-input/api/mixed.jsonl`）：

```text
{"timestamp":"2026-03-01T10:00:00Z","level":"info","message":"ok-1"}
{broken json
{"timestamp":"2026-03-01T10:01:00Z","level":"info","message":"ok-2"}
```

```bash
rm -rf /tmp/logmill-b
python -m logmill ingest --input /tmp/bad-input --archive /tmp/logmill-b
echo $?
find /tmp/logmill-b -type f 2>/dev/null || true
```

期望：返回 0；两条合法记录归档；坏行进入
`_quarantine/api.jsonl`，包含 `source`、`line`、`raw`，可重复执行。

实际：返回 1，stderr 为 `INGEST_ERROR: Expecting property name enclosed in double quotes: line 1 column 2 (char 1)`；
`/tmp/logmill-b/api/2026-03-01/10.jsonl` 只留下第一行 `ok-1`，后续合法行丢失，且不存在
隔离目录。对应 `logmill/ingest.py:44-52` 直接 `json.loads` 并在缺失字段时抛异常，未做
逐行异常隔离；`logmill/cli.py:42-48` 将异常直接转为退出码 1。

### 候选 C：带时区偏移的时间戳被归档到本地小时而非 UTC 小时

命令与输入（`/tmp/tz-input/tz/events.jsonl`）：

```text
{"timestamp":"2026-03-01T23:30:00-05:00","level":"info","message":"late"}
```

```bash
rm -rf /tmp/logmill-c
python -m logmill ingest --input /tmp/tz-input --archive /tmp/logmill-c
find /tmp/logmill-c -type f
```

期望：换算为 UTC 后为 `2026-03-02T04:30:00Z`，应写入
`/tmp/logmill-c/tz/2026-03-02/04.jsonl`。

实际：写入 `/tmp/logmill-c/tz/2026-03-01/23.jsonl`。原因是
`logmill/ingest.py:27-31` 的 `timestamp_bucket` 直接取 `timestamp[:10]` 与
`timestamp[11:13]`，完全忽略 `-05:00` 偏移。

### 候选 D：verify 不检查记录是否位于正确 UTC 桶或是否重复

输入：把 `{"timestamp":"2026-03-01T12:00:00Z",...}` 放入
`archive/api/2026-03-01/10.jsonl`。

期望：`python -m logmill verify --archive ...` 返回非 0，stderr 以
`INVALID_ARCHIVE:` 开头。

实际：基线 `logmill/verify.py:14-47` 仅检查路径形状、JSON 可解析和必需字段，
返回 0 并打印 `OK`，重复行与时区错桶都不会被报告。

## 候选事项比较

| 候选 | 收益 | 风险 | 影响面/修复成本 | 决策 |
|---|---|---|---|---|
| A 幂等/原子提交/中断恢复 | 消除重复记录与部分写入；相同输入字节一致；恢复可验证 | 需读取既有归档合并，内存随单服务归档规模增长；旧文件会被规范化重写 | 影响 `logmill/ingest.py` 的读写路径；约 80 行；中等成本 | **P0，首先处理**：直接影响数据完整性与可恢复性 |
| B 坏输入逐行隔离 | 单条坏日志不再阻塞整批；合法记录不丢失；隔离文件可审计 | 隔离文件格式需要稳定约定；坏行判断需覆盖缺字段/类型错误 | 仅 `ingest` 解析流程；约 40 行；低成本 | **P1，与 A 同批实现**：与整批中止的数据丢失强相关 |
| C UTC 小时归档 | 修正跨时区小时归档错误，使 verify 有确定语义 | 依赖 `datetime.fromisoformat`，要求时间戳带时区；无时区旧输入按约定隔离 | 替换桶计算与校验；约 25 行；低成本 | **P1，随 A 一起修复**：否则无故障重跑仍会产生错位归档 |
| D verify 语义校验 | 能发现错桶和重复记录，给回归测试提供独立证据 | 旧归档若本身有重复会被判非法；本仓库旧样例无重复，可兼容 | 扩展 `logmill/verify.py`；约 50 行；中低成本 | **P2，作为验证闭环实现** |

优先级排序：A > B ≈ C > D。先处理 A/B/C 是因为它们会直接造成数据重复、丢失或错位，
且相互影响恢复后的一致性；D 用于把语义固化为可验证的检查门禁。

明确不处理的范围：不引入压缩、保留策略、并发生产者锁或多进程锁文件；不改变归档目录和
隔离文件之外的公共格式；不引入第三方依赖、网络访问或流式分片外部排序（当前规模下在
内存中按小时合并足够且更易保证字节目录确定）。

## 实现改动

1. `logmill/ingest.py`
   - 读取既有归档和隔离文件，按 `(service, date, hour)` 收集规范 JSON 集合并去重；
   - 新记录用 `datetime.fromisoformat` 解析并强制带时区，转换到 UTC 决定归档路径；无时区
     或非法 JSON/缺失字段/类型错误逐行写入 `_quarantine/<service>.jsonl`；
   - 每个归档文件按规范行排序，通过同目录临时文件加 `os.replace` 原子替换；内容未变不重写；
   - 隔离条目按 `(source, line, raw)` 排序去重，重复运行保持字节一致。
2. `logmill/verify.py`
   - 保留路径结构、JSON 与字段检查；新增时间戳 UTC 桶与路径一致性检查、重复记录检查、
     小时范围检查。
3. `tests/test_regressions.py`
   - 新增 5 个回归测试：重复 ingest 字节一致、部分运行后完整重跑与无故障运行一致、坏行隔离、
     时区偏移归档、verify 拒绝错桶记录；这些测试在 `baseline` 上均失败。

## 验证与前后对照

执行命令：

```bash
python -m unittest discover -s tests -v
python -m logmill ingest --input sample/input --archive /tmp/logmill-a
python -m logmill report --archive /tmp/logmill-a
python -m logmill ingest --input sample/input --archive /tmp/logmill-a
python -m logmill report --archive /tmp/logmill-a
python -m logmill verify --archive /tmp/logmill-a
```

改动前（baseline）：原有 5 个基础测试通过；新增回归测试失败（重复记录、坏行中止返回 1、
时区归档到 `2026-03-01/23.jsonl`、verify 返回 0）；二次 `report` 为 10 条。

改动后（当前）：原有测试与新增 5 个回归测试全部通过；连续两次 ingest 后
`report` 均为 `"total_records": 5`，归档文件字节一致；坏行示例返回 0 且生成
`_quarantine/api.jsonl`（2 条，行号 2/4），合法 3 条完整归档；`-05:00` 示例归档到
`tz/2026-03-02/04.jsonl`；`verify` 对错桶示例返回非 0 并输出 `INVALID_ARCHIVE:`。

## 成功标准

1. 原测试 `python -m unittest discover -s tests -v` 全部通过；
2. `tests/test_regressions.py` 在 `baseline` 上失败、在当前版本通过；
3. 相同输入重复 ingest 的归档字节完全一致；只处理部分输入后对完整输入重跑，归档字节与
   一次完整运行一致且无重复；
4. 含坏行输入返回 0，合法记录全部归档，坏行全部且有确定顺序地出现在
   `_quarantine/<service>.jsonl`；
5. 带偏移时间戳按 UTC 小时归档，`verify` 能拒绝错桶/重复记录并兼容
   `sample/archive` 旧归档；全程不访问网络、不引入第三方依赖。
