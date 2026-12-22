# 示例与任务模板

本目录只提供 Harbor 原生任务目录结构的**占位模板**，不是正式试题，也不包含任何正式题面、答案或隐藏测试。

```text
tasks/lN/<task-id>/
├── instruction.md
├── task.toml
├── environment/
│   └── Dockerfile
├── solution/
│   └── solve.sh
└── tests/
    ├── test.sh
    └── test_*.py
```

`task-template/` 给出同名占位文件。正式题目应在候选索引核验后按 RFC-0002 补齐：

- `instruction.md`：给模型的题目要求；
- `task.toml`：题目元数据、能力标签、交付物、验收条件与证据来源；
- `environment/`：可复现考试环境；
- `solution/`：参考解答；
- `tests/`：自动验收程序。

具体 Harbor 字段以接入时的 Harbor 版本为准，本模板仅示意目录结构与元数据字段位置。
