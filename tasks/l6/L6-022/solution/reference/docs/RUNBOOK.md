# snapkeeper RUNBOOK

## 故障定位

1. 运行 `python -m snapkeeper list --repo <repo> --job <job> --json`，分别查看 `verified` 与 `quarantined`。
2. 运行 `python -m snapkeeper verify --repo <repo> --job <job> --json`。输出中的 `invalid[].snapshot_id`、`invalid[].objects[].sha256` 与 `blob` 指出坏快照及坏对象。
3. 若进程因 `SNAPKEEPER_FAULT` 退出，检查仓库 `tmp/`；这些文件不会被 list 或 restore 视为快照。执行任意写命令（backup、prune、verify --repair、migrate）会清理它们。

## 证据保留

执行 `verify --repair` 会把坏清单移动到 `quarantine/<job>/<snapshot_id>/manifest.json`，并把原因、坏对象与隔离时间写入同目录 `record.json`。不得手工删除 quarantine。即使坏 blob 已被破坏，prune 的 GC 仍将 quarantine 清单引用的对象视为引用，避免销毁证据。

## 锁接管

先读取 `repo.lock` 的 `pid` 与 `heartbeat_at_ms`。若 pid 已不存在，或当前时间减心跳超过 5000ms，可运行下一次写命令自动接管；若 pid 存活且心跳新鲜，不得手工删除锁，应等待持有者退出。`backup`、`prune` 与 `verify --repair` 在冲突时返回非 0。

## 恢复演练

1. 选择 verified 快照：`list --json` 中 `verified` 列表的 `snapshot_id`。
2. 恢复到不存在的新目录：`python -m snapkeeper restore --repo <repo> --job <job> --snapshot <id> --target /tmp/restore-drill`。
3. 比较文件集合、文件 sha256 与空目录；如 restore 返回非 0，目标目录不会留下半成品。
4. 对 quarantined 快照执行 restore 必须失败，且目标目录不得被创建。

## 保留与 GC 演练

先确认至少存在两个 verified 快照，再执行 `prune --keep 1`。检查最新 verified 仍在、旧 verified 被淘汰、quarantine 证据仍在，并重新恢复最新 verified。

## v1 迁移

对 v1 仓库副本执行 `python -m snapkeeper migrate --repo <repo>`，然后执行 verify。再次执行 migrate 应报告 `migrated_manifests: 0`，且清单字节与快照集合不变。迁移前建议复制整个仓库作为额外证据。
