# segmentd

`segmentd` 是一个只使用 Python 3 标准库的本地文档搜索服务。索引存储于本地目录，写入器与多个查询器是独立进程，共享存储但不共享内存。

## 数据模型

- 文本语义固定为：Unicode NFKC -> casefold -> 按非字母数字字符切分为词项。
- 查询支持所有词项的逻辑与，以及字段精确过滤。
- 重复 `doc_id` 视为更新；删除与再次插入按提交序号生效。
- v2 使用不可变分段（段内保存记录、倒排词项表、墓碑集合、提交序号范围、schema 版本和校验和）与原子发布的清单。
- 提交先写完整分段并 fsync，再写临时清单、fsync，最后原子重命名发布。查询一次固定清单代次并持有带心跳的读者租约。
- 回收器只删除既不在当前/上一完整清单中、也不被任何未过期读者租约固定的旧段；过期租约按 TTL 审计回收。

## 常用命令

```bash
python -m segmentd build --store store --input corpus.jsonl
python -m segmentd ingest --store store --input batch.jsonl
python -m segmentd search --store store --query "alpha beta" --filter category=books
python -m segmentd search --store store --query alpha --ids-only
python -m segmentd maintain --store store
python -m segmentd migrate --store store --to 2
python -m segmentd rollback --store store
python -m segmentd verify --store store
python -m segmentd verify --store store --v1
python -m segmentd gc --store store
python -m segmentd metrics --store store
python -m segmentd replay --scenario scenarios/smoke.json --workdir replay-out
```

输入既可为 JSON 数组/对象，也可为 JSONL。写入批次是一个原子提交：批次中的 100 个新增、更新和删除要么全部在同一个新代次中可见，要么全部不可见。

## 格式演进

`build --format 1` 或 `build --v1` 生成 v1 单体 `index.json`。`migrate --to 2` 会保留只读 `v1_backup.json`，分批生成 v2 段，并在状态文件 `state/migration.json` 中记录检查点；迁移中断后可再次执行同一命令续跑。旧文档缺少 `category` 时默认值为 `uncategorized`。迁移完成后的再次执行是幂等的。

`rollback` 回到上一完整 v2 清单；若只有 v1 单索引或没有上一 v2 清单，则回退为 v1 只读查询模式。

## 维护与压力状态机

配置位于 `<store>/config.json`。磁盘水位使用 `<store>` 的占用与 `disk_limit_bytes` 的比值，状态机包含 `normal`、`pressure`、`emergency`，并带恢复滞回。压力状态下批量写入返回可重试错误：

```json
{"error":{"code":"DISK_PRESSURE_RETRYABLE","message":"...","retryable":true}}
```

现有完整快照仍可查询。维护控制器先回收无引用旧段与过期租约，暂停非必要合并，并记录待处理维护；空间恢复且通过滞回后，补做一次必要的合并。合并受小段数量、删除比例、查询延迟、写入放大、每轮字节预算、冷却和段数上限约束。

## Replay

`replay` 启动真实写入器与并行查询器子进程，支持查询并发、SIGKILL 故障点和虚拟磁盘配额注入。输出 `<workdir>/summary.json`，至少包含：

`segments_before`、`segments_after`、`merge_events`、`merge_bytes_written`、`disk_mode_transitions`、`p99_ms`、`snapshot_generations`、`search_errors`、`migration_resume_count`。

场景常用字段：

```json
{
  "initial_documents": 1000,
  "query_workers": 4,
  "query": "alpha",
  "batches": [
    {"generate": {"add": 100, "update": 20, "delete": 10}},
    {"operations": [{"doc_id": "x", "text": "alpha"}]}
  ],
  "maintenance_rounds": 1,
  "faults": [{"batch": 0, "stage": "segment_write"}],
  "disk_events": [{"after_batch": 0, "limit_bytes": 10000}],
  "v1": false
}
```

故障阶段包括 `segment_write`、`manifest_tmp`、`manifest_switch`、`gc`/`reclaim` 和 `migration`。
