# ADR: cfgagent 配置一致性与恢复模型

## 状态模型

状态目录中的 `state.json` 使用持久化 `schema_version`。当前版本为 2，包含：`current_version/current_digest/current_files`、`lkg_version/lkg_digest/lkg_files`、`quarantined_versions`、`failure_counts`、`processed_txns` 与成功应用历史。v1 状态文件可通过 `migrate-state` 幂等升级；已经为 v2 时不重写文件。

LKG 快照是不可变目录 `state_dir/lkg/<文件集合摘要>`。只有候选配置通过健康检查后才写入新快照并推进 LKG；旧快照不会被覆盖，因此失败配置不会破坏最后一个已验证券本。

## 原子切换与回滚

候选包先复制到 active 同文件系统的隐藏暂存目录，逐文件写入并 `fsync`。随后在状态目录写入事务日志（记录候选摘要、旧 LKG、回滚来源及暂存/备份路径），再通过同目录重命名完成 active 切换：旧 active 移到备份位置，暂存目录改名为 active。目录重命名是原子的，因此 active 不会出现新旧文件混合。

健康检查以 active 为工作目录执行。健康检查通过后再次校验 active 文件摘要，随后物化 LKG 快照并原子写入状态文件；最后删除备份和事务日志。健康检查失败时，事务日志先标记为 `health_failed`，再用 LKG 快照构造回滚目录并原子替换 active。恢复过程中 active 始终保持为完整目录之一。

## LKG 与隔离

LKG 只在健康检查通过并完成提交后推进。健康检查失败或回滚不改变 LKG。每个版本的失败次数持久化；达到阈值（默认 2，可用 `CFGAGENT_QUARANTINE_THRESHOLD` 调整）后加入 `quarantined_versions`。被隔离版本在暂存和切换之前即被拒绝，不影响 active 和其他版本。

## 崩溃恢复

所有会修改 active 的 apply 操作都有事务日志。下一次 inspect/apply/repair/daemon 启动时先恢复未提交事务：

- 如果状态已提交且 active 摘要匹配，视为完成，只清理残留目录。
- 如果尚未提交，根据日志与目录摘要选择恢复 LKG/旧 active，并记录恢复事件。
- 健康检查已经判定失败但尚未写状态时，恢复过程补齐失败计数、隔离状态与审计事件；`processed_txns` 保证只计数一次。

`CFGAGENT_FAULT` 提供 `after_stage`、`after_swap_before_journal`、`after_rollback_copy_before_journal` 三个确定性崩溃点供测试。孤立暂存目录在没有事务日志时由恢复流程清理。

## 审计

业务失败、回滚与手工漂移修复写入 `incidents.jsonl`。每条记录包含事件 id、版本、阶段、原因、回滚目标版本以及前后目录摘要。事件 id 由语义字段与事务 id 计算，重复恢复同一事务不会重复追加。
