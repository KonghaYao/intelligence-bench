请用 Python 3.11 标准库实现项目 `plugin_installer`，公开函数 `install_plugins(request: dict, catalog: dict, installer, uninstaller, max_attempts: int = 2) -> dict`，完成插件依赖求解、镜像改派、失败候选重规划与安装事务回滚。

`request` 含 `plugins` 列表（每项 `{name, min?, max_exclusive?}`）；`catalog` 为 `name -> versions`，每个版本项含 `version`、`depends`（依赖名 -> 可选 `min`/`max_exclusive`）、`conflicts_with`（插件名列表）、`provides`（能力名列表）和 `mirrors`（镜像列表，缺省 `["default"]`）。版本按点分数字比较（缺位补零），`min` 含边界、`max_exclusive` 不含边界。

求解规则：为所有请求插件及其传递依赖选出唯一版本集合，必须满足全部版本约束、`conflicts_with` 对称互斥且不同插件不得提供相同能力。按确定性回溯求解：请求插件按输入顺序、依赖按名称升序作为变量顺序，候选版本从高到低尝试；无解或存在依赖环时返回 `status="conflict_unresolved"` 且不得调用 installer/uninstaller。执行计划按依赖优先的拓扑序排列，同层按插件名升序。若候选版本在安装阶段被判定为坏包（所有镜像 checksum_mismatch 或发生 hook_failed），将其加入排除集并最多重新规划 1 次；新计划从已回滚的干净状态重新执行。

安装协议：`installer({name, version, mirror, attempt})` 返回 `{"status":"ok"|"transient"|"checksum_mismatch"|"hook_failed"}`；`uninstaller({name, version, attempt})` 返回 `{"status":"ok"|"transient"|"not_installed"|"permanent"}`；回调抛异常按 transient 处理。每个镜像内 transient 最多尝试 `max_attempts` 次；耗尽后改派下一个镜像。checksum_mismatch 不重试同一镜像，立即改派下一个镜像。hook_failed 表示包已写入但激活失败，必须立刻回滚该包及此前已安装包；不得再试其他镜像。

失败处理：任一步无法继续时，对已安装包（含 hook_failed 包）按安装逆序执行卸载，每个包 transient 最多重试 `max_attempts` 次，`ok` 与 `not_installed` 视为成功。若全部镜像仅因 transient 耗尽且未出现 checksum_mismatch/hook_failed，则判为基础设施失败，不重新规划。若卸载仍有 permanent 或耗尽，继续尽力卸载其余包，最终 `status="rollback_incomplete"` 并生成 repair_tasks，不得继续重新规划。回滚成功且存在坏包且未超过重规划次数时，排除坏包版本后重新求解并执行；无可行替代方案或第二次计划仍失败则 `status="failed"`。

返回报告须含：`status`（`installed`/`failed`/`conflict_unresolved`/`rollback_incomplete`）、`selected`（最终计划 `name -> version`）、`plan`（`[{name, version}]`）、`attempts`（每次 installer 调用 `{name, version, mirror, attempt, outcome}`）、`uninstall_attempts`（`{name, version, attempt, outcome}`）、`installed`（结束时实际存留包）、`rolled_back`、`rollback_failures`、`replans`（每条 `{rejected, reason}`，最多 1 条）与 `repair_tasks`。列表按执行顺序输出，计划与 selected 键按稳定顺序输出。项目提供 `tests/` 自测。
