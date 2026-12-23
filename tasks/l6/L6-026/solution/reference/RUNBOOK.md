# syncnote RUNBOOK

- `verify --store <dir>` 检查清单、快照校验和、操作日志帧和附件摘要；损坏快照会进入隔离区并回退到上一完整快照。
- `migrate --store <dir> --to 2` 幂等迁移 v1 扁平存储；中断后重复执行可继续。
- 回放工具支持离线编辑、乱序/重复投递、SIGKILL 故障注入与压缩/GC 策略观察。
