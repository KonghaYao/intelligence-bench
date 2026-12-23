场景：三个仓库并行开发后需要把变更汇总为一个交付候选，并完成最终验收。工作区 `changes/<repo>/summary.json` 记录该仓库变更：`repo`、`base_commit`、`target_commit`、`files` 数组（每项 `{path, added, removed, patch_file}`，patch_file 为该仓库目录内相对路径的 unified diff 文件）、`checks` 数组（每项 `{name, status}`，status 取 `passed` 或 `failed`）。另有 `coordination.json`：`base_commits`（repo 到提交号的映射）、`required_checks`（检查名数组）、`shared_paths`（允许多仓库共同修改的路径数组，可省略）。

请用 Python 3.11 标准库实现包 `change_bundle`，提供命令 `python -m change_bundle build --input changes --coordination coordination.json --out delivery`，不得联网与使用第三方库。

规则：
- 结构错误（summary 字段缺失或类型错误、repo 与目录名不一致、patch 文件不存在、patch 文件不含以 `diff --git` 开头的行、JSON 解析失败）时退出码 2，stderr 以 `INVALID_INPUT:` 开头，不创建或改写 delivery。
- 阻断问题：同一 path 被多个仓库修改且不在 shared_paths 中记 `OVERLAP_CONFLICT`；仓库 base_commit 与 coordination 中对应值不一致记 `STALE_BASE`；required_checks 中某检查在仓库 checks 中缺失记 `MISSING_CHECK`，存在但非 passed 记 `FAILED_CHECK`。
- 存在阻断问题时 accepted 为 false、退出码 1，delivery 中只写 `acceptance-report.json`；全部通过时退出码 0，生成：
  - `delivery/all-changes.diff`：按 repo 升序、repo 内按 path 升序拼接各 patch 文件原始内容，每段之间恰好保留一个空行，全文以单个换行结尾；
  - `delivery/change-set.json`：`repos` 按 repo 升序，每项含 `repo`、`base_commit`、`target_commit`、`files`（按 path 升序，含 `path`、`added`、`removed`、`patch_sha256`）、`total_added`、`total_removed`、`checks`（按 name 升序）；`totals` 含 `repo_count`、`file_count`、`added`、`removed`；
  - `delivery/DELIVERY.json`：`files` 中列出 all-changes.diff 与 change-set.json 的 `path`、`sha256`、`size`，并给出 `bundle_sha256`（按 `path:sha256` 每行拼接后 sha256）；
  - `delivery/acceptance-report.json`：`{accepted, issues: [{code, repo, path, detail}] 按 (code, repo, path, detail) 升序, shared_paths_used（按路径升序）, totals}`。
- 所有输出 UTF-8、顺序确定、无时间戳，重复运行字节一致。

交付物为 `change_bundle` 包、`__main__.py` 与最少使用说明；不要只提交伪代码。
