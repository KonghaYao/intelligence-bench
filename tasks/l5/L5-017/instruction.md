实现一个分片数据归并流水线，将并行解析、串行去重合并、并行分组聚合与最终不变量校验组织成确定性工作流。仅使用 Python 3.11 标准库。

输入：`shards/` 目录下若干 `.jsonl` 文件，每行一个 JSON 记录 `{"id": int, "group": str, "value": number, "source": str}`。

交付物：根目录 `mergeflow.py`，命令行接口：
- `python3 mergeflow.py plan --input shards`：输出阶段计划 JSON，阶段固定为 `scan`(parallel=false)、`parse`(true)、`merge`(false)、`aggregate`(true)、`verify`(false)，含每个阶段的 tasks 列表（排序）。
- `python3 mergeflow.py run --input shards --out result.json [--workers 4]`：执行流水线并写结果；退出码 0=ok 为 true，1=ok 为 false，2=参数或目录不可用。

流水线语义：
- scan：按文件名排序枚举全部 `.jsonl` 文件。
- parse：以不超过 `--workers` 的并发逐文件解析；畸形 JSON 行或字段类型错误记录到 errors（包含 file 与 line，行号从 1 开始），其余合法记录进入合并。
- merge：串行屏障。按 id 合并记录：完全相同的重复记录去重；同一 id 但 value 或 group 不同的记录视为冲突，记入 conflicts（含 id 与涉及的 source 列表），冲突 id 不进入聚合。
- aggregate：对非冲突记录按 group 分组并行聚合，每组输出 `count`、`sum`（按 id 升序累加，保证确定性）、`min`、`max`。
- verify：串行不变量检查：合法记录数 + 错误行数等于总行数；各组 count 之和等于合并后记录数；conflicts 与重复检查一致。校验失败时仍写出 result.json 并置 ok=false。仅当 errors 与 conflicts 均为空且不变量通过时 ok=true。

结果 JSON：`{"ok": bool, "total_lines": int, "valid_records": int, "groups": {"<group>": {"count": int, "sum": float, "min": number, "max": number}}, "errors": [{"file": str, "line": int, "message": str}], "conflicts": [{"id": int, "sources": [str]}], "stages": [{"name": str, "parallel": bool, "status": "passed"|"failed"}]}`。所有列表与对象键排序；结果不得包含时间戳，且 `--workers 1` 与 `--workers 4` 输出必须字节级一致。
