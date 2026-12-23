# metering-ledger

Python 3 标准库实现的本地计费账本引擎，使用 SQLite 持久化，支持追加式账本、审计、规则版本、迟到调整、幂等重放与租户隔离。

## 快速运行

默认数据库为当前目录下的 `billing.db`，也可用 `--db` 或环境变量 `BILLING_DB` 指定。

```bash
python -m billing check-boundaries
python -m billing --db demo.db load-rule --tenant t1 --file examples/rules_v1.json
python -m billing --db demo.db ingest --tenant t1 --file examples/events_t1.jsonl
python -m billing --db demo.db rate --tenant t1
python -m billing --db demo.db report --tenant t1
```

加载 v2 规则：

```bash
python -m billing --db demo.db migrate-rules --tenant t1 --from-version v1 --to-file examples/rules_v2.json
python -m billing --db demo.db ingest --tenant t1 --file examples/events_v2.jsonl
python -m billing --db demo.db rate --tenant t1
```

结算账期并处理迟到事件：

```bash
python -m billing --db demo.db settle-period --tenant t1 --period 2024-01
python -m billing --db demo.db ingest --tenant t1 --file examples/events_late.jsonl
python -m billing --db demo.db rate --tenant t1
```

故障注入（写入第二条分录前模拟崩溃）：

```bash
BILLING_FAIL_BEFORE_ENTRY=2 python -m billing --db demo.db rate --tenant t1
python -m billing --db demo.db rate --tenant t1
```

也可传入 `--fail-before-entry 2`。崩溃后重新执行同一批次或直接重跑 `rate`，已记账事件会通过 `rated_events` 去重，不会重复生成分录或审计行。

## 自动化测试

```bash
python -m unittest discover -s tests -v
```

## 命令一览

- `check-boundaries`：输出顶层模块依赖图，并检查分层违规与循环依赖。
- `init`：初始化数据库。
- `load-rule`：加载并校验规则。
- `migrate-rules`：幂等加载新规则版本并记录迁移。
- `ingest`：接收 JSONL 事件并幂等登记。
- `rate`：按事件发生时间选择规则、计算费用并写入账本与审计。
- `report`：按租户输出余额和流水。
- `settle-period`：结算账期，之后落入该账期的事件以调整分录入账。
- `quota`：从账本余额投影计算配额状态。
- `audit`：按租户查询审计记录。

所有查询必须且只能指定一个租户；同一命令重复给出不同租户会直接失败。
