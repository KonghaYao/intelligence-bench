# snapkeeper ADR

## 1. 对象布局

仓库根目录固定包含 `blobs/<sha256 前两位>/<sha256>`、`jobs/<job>/snapshots/<snapshot_id>.json`、`quarantine/` 与 `repo.lock`。另有 `repo.json` 保存仓库 schema 版本，`tmp/` 仅用于尚未提升的事务临时物。普通文件按内容寻址；空目录无 blob，仅记录在清单中。符号链接和特殊文件被拒绝。

## 2. 清单 schema v2

清单是 JSON 对象，字段包括 `schema_version`、`snapshot_id`、`job`、`created_at_ms`、`status`、`verified_at_ms`、`source_fingerprint` 与 `files`。每个 `files` 项包含 `path`、`type`（`file` 或 `dir`）、`size` 与 `sha256`。路径必须是安全的相对 POSIX 路径。v1 清单由迁移器规范化到 v2；读取器也兼容 v1 别名。

## 3. 锁与心跳

所有仓库写操作持有 `repo.lock`。锁文件为 JSON，至少包含 `pid` 与 `heartbeat_at_ms`，并附带随机 token。持有期间后台线程每秒刷新心跳。若心跳超过 5000ms、pid 不存在或锁内容陈旧，可删除并接管；若 pid 存活且心跳新鲜，写命令立即以非 0 退出。释放时仅在 token 匹配时删除锁，避免误删新持有者的锁。

## 4. 提升事务

backup 先计算源目录指纹，把文件对象写入内容寻址仓库的临时文件并校验后原子改名，再把 pending 清单写入 `tmp/`。随后校验清单与全部对象，并在 `tmp/` 中执行一次真实恢复，对文件集合、内容哈希与空目录结构逐项比对；再次检查源指纹未变化。只有全部成功后，清单才改为 verified，并通过同文件系统原子改名提升到 `jobs/<job>/snapshots/`。三种故障点都发生在提升前，因此不会暴露半成品快照。下一次写操作清理 `tmp/`。

## 5. 隔离与恢复

verify 检查清单结构和每个文件 blob 的 sha256 与大小。repair 将坏清单连同原始证据移动到 `quarantine/<job>/<snapshot_id>/manifest.json`，并在 `record.json` 记录原因与坏对象，不删除证据。restore 只接受 `jobs/<job>/snapshots/` 中的 verified 清单；先校验全部 blob，再在目标旁建立暂存目录写入并复核，最后原子改名落地。任何失败都清理暂存目录，不触碰目标。

## 6. 保留策略与 GC

prune 只在 verified 清单内按 `created_at_ms` 排序，保留最新 `max(keep, 1)` 个，因此最新 verified 永不被删除。quarantined 不参与 verified 计数且永不删除。GC 的引用集包含所有剩余 verified 与所有可解析的 quarantined 清单；若隔离证据无法安全解析，则保守跳过 blob GC。

## 7. 配置

backup 配置支持 JSON（以及可用时的 TOML）。支持顶层 `repo` 与 `jobs.<job>.source`，也支持简单的顶层 `source` 与 `jobs` 映射。相对路径相对于配置文件所在目录解析。
