实现一个本地备份流水线，将并行快照、串行编目、恢复校验、原子提交与保留策略裁剪组织为可验证的工作流。仅使用 Python 3.11 标准库，不联网。

配置 `backup.json`：`{"sources": [{"name": "db", "path": "data/db"}, ...], "verify_restore": true, "retention": 2}`。

交付物：根目录 `backup_flow.py`，命令行接口：
1) `python3 backup_flow.py plan --config backup.json`：输出阶段计划，固定为 `snapshot`(parallel=true)、`catalog`(false)、`restore_verify`(false)、`commit`(false)、`prune`(false)，每项含 `name`、`parallel`。
2) `python3 backup_flow.py run --config backup.json --dest backups --run-id r1`：执行流水线，向 stdout 输出结果 JSON；成功退出码 0，校验失败退出码 1，参数非法或 run_id 已存在退出码 2。
3) `python3 backup_flow.py verify-run --dest backups --run-id r1`：对已提交备份重新计算哈希并核对清单；一致退出码 0，不一致退出码 1（输出 errors），目标不存在退出码 2。

阶段语义：
- snapshot：并行处理每个 source 目录，将文件复制到暂存目录 `backups/.staging-<run_id>/snapshot/<source名>/<相对路径>`，并计算每个文件 SHA-256；任一 source 不存在或读取失败则整个 run 失败，清理暂存目录且不创建最终目录。
- catalog：串行屏障。对暂存区全部文件按 `(source, path)` 排序生成 `manifest.json`：`{"run_id": ..., "entries": [{"source": str, "path": str, "size": int, "sha256": str}], "total_files": int, "total_bytes": int}`。
- restore_verify：若 `verify_restore` 为 true，将暂存区文件重新复制到临时恢复目录并再次计算哈希，与 manifest 逐项比对；数量、路径或哈希不一致则失败（退出码 1），不提交。
- commit：将暂存目录原子重命名为最终目录 `backups/<run_id>/`；若最终目录已存在则直接退出码 2，不得覆盖。
- prune：提交成功后按 run_id 字典序保留最大的 `retention` 个已提交备份目录（仅处理 `backups/` 下非点开头的目录），删除其余目录并在结果中列出 `pruned`（排序）。

stdout 结果 JSON：`{"status": "success"|"failed", "run_id": str, "files": int, "total_bytes": int, "verified": bool, "pruned": [str]}`；失败时带有 `error` 字段。
