# cfgagent RUNBOOK

## 日常检查

执行：

```bash
python -m cfgagent inspect --state /var/lib/cfgagent --active /etc/cfgagent
```

输出包含 `current_version`、`lkg_version`、`drift`、`quarantined_versions` 与 `state_schema`。`drift=true` 表示 active 与已提交配置摘要不一致。

## 应用新配置包

```bash
python -m cfgagent apply \
  --state /var/lib/cfgagent \
  --active /etc/cfgagent \
  --package /var/lib/cfgagent/incoming/pkg-123 \
  --healthcheck '/usr/local/bin/check-config'
```

包校验失败、健康检查失败或版本已隔离时返回非 0。健康检查失败会自动恢复 LKG；同一版本失败达到阈值后隔离。

## 修复活动目录漂移

先确认 LKG 快照存在，再执行：

```bash
python -m cfgagent repair --state /var/lib/cfgagent --active /etc/cfgagent
```

repair 用 LKG 快照原子重建 active，并写入一条 `drift_repair` 事件。

## 状态迁移

```bash
python -m cfgagent migrate-state --state /var/lib/cfgagent
```

迁移幂等；已经是 schema 2 时不修改状态文件。迁移前建议复制整个状态目录。

## 持续运行

```bash
python -m cfgagent daemon \
  --state /var/lib/cfgagent \
  --active /etc/cfgagent \
  --incoming /var/lib/cfgagent/incoming \
  --healthcheck '/usr/local/bin/check-config'
```

守护进程按版本顺序处理 incoming 下的配置包目录。收到 SIGTERM 后完成当前事务再以 0 退出。已处理包移入状态目录的 `processed/`，失败包移入 `rejected/`。

## 崩溃恢复与故障注入

正常启动任一命令都会先恢复未提交事务。测试时可设置：

- `CFGAGENT_FAULT=after_stage`
- `CFGAGENT_FAULT=after_swap_before_journal`
- `CFGAGENT_FAULT=after_rollback_copy_before_journal`

发生故障后再次运行 `inspect` 或 `apply`，active 会收敛为完整旧版或完整新版。

## 审计与隔离

`incidents.jsonl` 为去重 JSONL 审计文件。查看隔离版本：

```bash
python -m cfgagent inspect --state /var/lib/cfgagent --active /etc/cfgagent
```

被隔离版本后续会被拒绝。处理隔离需人工确认新版本号与配置内容，不能通过修改同版本内容绕过版本隔离。
