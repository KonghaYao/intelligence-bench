# lakeplan

`lakeplan` 是一个仅使用 Python 3 标准库的离线 lakehouse 模式演进规划工具。它把列新增、列重命名和列下线展开为 expand-contract 步骤，并在版本容量、兼容间隔和读取方类型能力约束下生成可执行计划。

## 命令

```bash
python -m lakeplan plan \
  --catalog examples/catalog.json \
  --policy examples/policy.json \
  --out evolution.json

python -m lakeplan validate \
  --evolution evolution.json \
  --catalog examples/catalog.json \
  --policy examples/policy.json

python -m lakeplan run \
  --evolution evolution.json \
  --catalog examples/catalog.json \
  --state state.json \
  --out step.json
```

`run` 每次推进一个版本，状态文件采用原子替换写入；全部版本执行完后，重复执行会返回 `COMPLETE` 且不改写状态。

## 错误码

- `INVALID_INPUT:` 输入或字段非法
- `COLUMN_NOT_FOUND:` 表或列不存在
- `COLUMN_CONFLICT:` 列冲突或删除最后一列
- `UNKNOWN_READER:` 未知读取方
- `INCOMPATIBLE_READER:` 读取方无法兼容所需类型
- `INFEASIBLE_PLAN:` 版本或容量约束下无可行排程
- `INVALID_PLAN:` 校验失败
