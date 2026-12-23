# edgebuf

`edgebuf` 是面向太阳能远端网关的持久化遥测代理。它使用分段只追加日志、原子清单、确认水位、接收端 SQLite 幂等去重、按优先级分队列、普通遥测窗口聚合以及带滞回和冷却的运行模式控制。项目只使用 Python 3 标准库，不访问网络。

## 快速命令

- `python -m edgebuf migrate --data <dir> --to 2`
- `python -m edgebuf verify --data <dir>`
- `python -m edgebuf policy --data <dir> show`
- `python -m edgebuf policy --data <dir> apply --file policy.json`
- `python -m edgebuf policy --data <dir> rollback`
- `python -m edgebuf replay --scenario <json> --workdir <dir>`
- `python -m edgebuf backup --data <dir> --show`
- `python -m edgebuf run --data <dir> --receiver <dir> --drain-seconds 120`

## 操作手册

### 存储与恢复

数据目录包含 `manifest.json`、`segments/`、`ack.json`、`outbox/`、`config/`、`state/`、`quarantine/`、`migration/`、`metrics/` 和 `backup_v1/`。每个分段带头部、长度前缀、CRC32 记录和封存校验尾。代理启动时截断活动段的不完整尾部，并登记已写校验尾但尚未进入清单的封存段。`verify` 可重复执行。

### 策略

策略文件应用前会校验字段、范围、类型和校验和；写入使用临时文件加原子替换。无效更新写入拒绝日志且不改变当前策略。`rollback` 恢复上一份有效策略。运行时代理周期性读取当前策略；模式切换具有阈值、恢复成功数、滞回和冷却，并将证据写入 `metrics/events.jsonl` 和 `metrics/transitions.json`。

### 配额与丢弃

普通遥测在进入磁盘前检查常规数据预算；预算不足时按声明的 `drop_newest_routine` 策略丢弃整个采样刻的普通数据，并写入去重区间报告。报警使用独立保留预算且不随普通丢弃而丢失。内存中的发送对象受批大小和内存上限约束，未确认数据保留在磁盘分段中。

### v1 迁移

迁移器识别 `pending.jsonl`、`pending.log`、`v1_pending.jsonl` 等扁平文件，也识别扁平 v1 配置。原文件只读备份到 `backup_v1/`。坏 JSON 记录进入 `quarantine/quarantine.jsonl`，不阻塞其余记录。迁移水位逐条原子保存，重复执行幂等，中断后可续跑。

## 验收与测试

运行 `python -m unittest discover -s tests -v`。`scenarios/` 提供断网、稳定链路、抖动、电量、配额、崩溃和 v1 迁移示例。回放工具启动真实接收端进程和真实代理子进程，通过虚拟时钟、文件 RPC、断网窗口、电量曲线、配额和 SIGKILL 注入驱动真实存储与策略代码；`summary.json` 输出题目要求的全部字段。
