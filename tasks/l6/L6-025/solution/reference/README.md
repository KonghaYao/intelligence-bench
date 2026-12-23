# flowforge

`flowforge` 是一个离线可运行的订单履约引擎，支持 SQLite 持久化状态、v1 → v2 幂等迁移、分区租约与 fencing token、幂等副作用提交、租户配额与背压、优先级老化，以及运行时驱动的分区拆分/所有权重平衡。

## 快速开始

```bash
python -m flowforge migrate --state state.sqlite --to 2
python -m flowforge inspect --state state.sqlite
python -m flowforge replay --scenario scenario.json --workdir ./run
```

`replay` 会驱动真实的 SQLite 状态机、租约/调度/worker 执行代码、幂等 sink 追加和指标采集，并在工作目录写出 `state.sqlite`、`sink.log`、`metrics.jsonl` 与 `summary.json`。

## 状态机

任务状态机为 `pending -> running -> done / failed`，失败后按退避回到 `pending`。状态迁移均在 SQLite 事务内完成，非法迁移会被拒绝；状态变更与租约更新具有原子性。

## 租约与 fencing

分区租约为每个分区记录唯一 `owner`、到期时间与单调递增的 `epoch`（fencing token）。租约过期后可被新 worker 接管并分配更高的 epoch；携带旧 epoch 的迟到提交会被拒绝，从而避免重复成功提交。租约超时、接管与旧 epoch 拒绝都会记录在 `runtime_events` 与 attempts 中。

## 幂等副作用

`sink.log` 以 `order_id` 为业务幂等键；提交前先持久化 intent 回执，写入前检查已有成功记录。写 sink 前崩溃、写 sink 后确认前崩溃、确认后提交前崩溃在重试后都恰好产生一条成功记录（exactly once 去重 / 幂等重放）。

## 迁移、备份与回退

`migrate --to 2` 将 v1 状态库幂等升级到 v2 schema，先保留原始 v1 备份（只读可 inspect），重复执行不改变任务集合与终态计数。历史数据与备份可用于回退和只读检查。

## 运行时重平衡与滞回

控制器基于滚动窗口统计各分区负载、租约竞争、延迟和失败率。只有持续多个窗口超过阈值（threshold）且经过冷却时间（cooldown / hysteresis / 滞回）才会触发拆分或迁移；每次调整前记录数据依据（evidence / before / EWMA），稳定负载下不抖动。倾斜场景中 80% 任务集中在两个分区时执行有限次重平衡，调整后活跃分区最大负载/中位数收敛到配置比例内。

## 背压与优先级老化

内存就绪队列受 `max_in_memory_ready` 限额约束，超限时持久化溢出并记录背压（backpressure）依据；租户配额限制并发并记录 quota 变化。高优先级任务优先接纳；低优先级任务通过优先级老化在最大等待预算内有界完成，不会永久饥饿。

## 故障演练（SIGKILL / crash / recovery）

回放支持在写 sink 前、写 sink 后确认前、确认后提交前注入 SIGKILL（崩溃），重启后从持久化状态恢复并收敛；租约回收和迁移中断均可重试恢复。

## v1 瓶颈证据

v1 采用单队列结构：生产峰值待处理订单约 **40000**（4万）条，单进程处理延迟 p99 达到 **18 秒**（18s），慢租户长期占用唯一 worker，且重试/重复投递导致同一订单在 sink 中出现 duplicate 重复记录。因此 v2 引入分区、租约、幂等与运行时重平衡。

## 自动化测试

```bash
python -m unittest discover -s tests -v
```
