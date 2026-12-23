# notifyrelay

`notifyrelay` 是一个仅依赖 Python 3 标准库的内网通知投递服务：从本地 spool 读取
JSONL 事件，写入 SQLite 队列，再通过可替换的 transport 投递给下游，并提供运维 CLI。

## 目录

- `notifyrelay/`：服务源码与 CLI 入口
- `config/default.json`：默认配置键
- `docs/release-policy.md`：发布策略（凭据、投递语义、重试、SLO）
- `docs/runbook.md`：试运行期间的值班手册
- `samples/spool/`：样例 spool 事件
- `telemetry/`：近两周遥测摘要与值班批注
- `incidents/`、`tickets/`：事故记录与反馈工单
- `tools/`：`replay.py`（重放）、`fault_inject.py`（故障注入）、`load.py`（负载生成）
- `tests/`：既有测试（离线，`python3 -m unittest discover -s tests`）

## 快速开始

```bash
python3 -m notifyrelay --help
python3 -m notifyrelay ingest --spool samples/spool --config config/default.json
python3 -m notifyrelay deliver --config config/default.json
python3 -m notifyrelay status --config config/default.json
python3 -m unittest discover -s tests -v
```

spool 事件格式为每行一个 JSON 对象，至少包含 `event_id`、`type`、`recipient`、
`payload`；`event_id` 在队列中唯一。CLI 子命令、配置键和 spool 格式属于兼容性契约。
