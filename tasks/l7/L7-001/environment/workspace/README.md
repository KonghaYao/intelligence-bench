# logmill

`logmill` 是运行在离线主机上的日志归档器：它把多个服务产生的 JSONL 日志按 UTC 小时
归档到本地目录，并提供校验与汇总命令。项目只依赖 Python 3 标准库，不访问网络。

## 命令

```bash
python -m logmill ingest --input INPUT_DIR --archive ARCHIVE_DIR
python -m logmill verify --archive ARCHIVE_DIR
python -m logmill report --archive ARCHIVE_DIR
```

- `ingest` 的默认路径为 `--input input`、`--archive archive`。
- `verify` 与 `report` 的默认 `--archive` 为 `archive`。

## 输入约定

输入目录按服务分目录：`<INPUT_DIR>/<service>/` 下可以放任意层级的 `*.jsonl` 文件。
每行是一条 JSON 对象，至少包含：

- `timestamp`：ISO 8601 时间戳，必须带时区偏移（`Z` 或 `+08:00` 等）；
- `level`：字符串；
- `message`：字符串。

其余字段原样保留。空行忽略。服务名、目录与方法都由输入目录结构决定。

## 归档格式

合法记录归档到：

```text
<ARCHIVE_DIR>/<service>/<YYYY-MM-DD>/<HH>.jsonl
```

其中日期与小时是记录时间戳换算到 UTC 后的结果。归档行使用紧凑、键排序、UTF-8 的
规范 JSON（`sort_keys=True, separators=(",", ":"), ensure_ascii=False`），同一个
归档文件内按规范 JSON 字符串升序排列并去除重复记录。

坏输入（非法 JSON、不是对象、缺少必需字段、非法时间戳）不能中断整批处理：它们被写入
`<ARCHIVE_DIR>/_quarantine/<service>.jsonl`，每行是
`{"source": "<相对输入路径>", "line": <1-based 行号>, "raw": "<原始行>"}`，
按 `(source, line)` 升序排列。`ingest` 在只有坏输入被隔离时仍返回 0。

## 设计承诺

1. **确定性、幂等与可恢复**：相同输入重复执行 `ingest` 得到字节一致的归档；即使上一次
   处理中断只留下部分归档文件，再次对完整输入执行后，归档集合与字节应与一次无故障完整
   运行相同，且没有重复记录。
2. **坏输入隔离**：任何坏行都只进入隔离文件，合法记录完整归档；坏输入不会导致整批中止。
3. **UTC 小时归档**：带时区偏移的时间戳必须换算为 UTC 后再决定归档路径。
4. **校验**：`verify` 检查归档路径结构、每行 JSON 与必需字段、重复记录，以及每条记录的
   UTC 小时是否与所在路径一致；通过时打印 `OK` 并返回 0，否则在 stderr 打印
   `INVALID_ARCHIVE: ...` 并返回非 0。
5. **汇总**：`report` 输出 JSON，包含 `services`（每个服务的 `records` 与 `hours`）、
   `total_records` 与 `quarantined` 数量。
6. **兼容性**：保持上述目录结构与 CLI；旧版本生成的、没有隔离目录的归档仍然可以被
   `verify`、`report` 和后续 `ingest` 正常读写。

## 仓库内容

- `sample/input/`：示例输入；
- `sample/archive/`：由早期版本生成的示例归档；
- `tests/`：基础测试（单次成功运行、校验、汇总）。

运行测试：

```bash
python -m unittest discover -s tests -v
```
