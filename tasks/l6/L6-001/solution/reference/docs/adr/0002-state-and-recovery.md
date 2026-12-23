# ADR 0002: 状态模型、原子提交与恢复

## 状态 schema

状态文件为 JSON，当前 `schema_version` 为 1：

```json
{
  "schema_version": 1,
  "tasks": {
    "task-a": {
      "status": "pending",
      "checkpoint": {"position": 0, "last_key": null},
      "idempotency": {},
      "error": null
    }
  }
}
```

任务状态显式区分 `pending`、`running`、`done`、`failed`。状态转换如下：

- `pending -> running`
- `failed -> running`（重试）
- `running -> running`（崩溃后恢复）
- `running -> done`
- `running -> failed`
- `pending -> failed`（构造插件失败）

已完成任务再次执行时不重新打开源或目标，直接返回成功。

## 原子写入

状态文件和目标文件都使用“同目录临时文件写入 + flush + fsync + os.replace”。多进程访问状态文件时，使用相邻锁文件和 `fcntl.flock` 保护读改写；没有 `fcntl` 的平台退化为进程内可用的普通文件访问，但仍保留原子替换。

## 记录提交协议

对每条记录执行：

1. 通过目标插件按 `(task_id, record.key)` 幂等写入。
2. 若配置了故障注入且该记录实际新写入，则在提交前退出。
3. 原子更新状态：推进 `checkpoint.position`、记录 `last_key`、写入幂等键 `task_id:record.key`。

因此崩溃窗口是“目标已写、状态未提交”。恢复时旧检查点会让该记录再次进入处理，但目标按幂等键检测到已存在并返回未写入，随后提交检查点，从而做到不重复、不丢失。

目标文件每条记录包含 `task_id`、`id`、`value`，其中 `task_id + id` 就是输出幂等键的可观察表示。

## 配置迁移

v1 是平铺字段，v2 将源和目标拆成 `{plugin, options}`。迁移器识别 `schema_version`，将 v1 转为 v2；已经是 v2 时保持语义不变。序列化时使用固定排序，因此重复执行得到相同结果。旧 v1 配置仍可由 `run` 自动迁移后执行。
