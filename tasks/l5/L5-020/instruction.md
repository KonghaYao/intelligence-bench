实现一个多服务依赖升级计划工具，将并行加载、串行建图、并行版本解析、串行拓扑排序与最终校验组织为工作流。仅使用 Python 3.11 标准库。

输入工作区：
- `services/<目录>/deps.json`：`{"name": "svc-a", "dependencies": {"lib-x": "^1.2.0"}, "local_deps": ["svc-b"]}`；
- `registry/versions.json`：`{"lib-x": ["1.2.0", "1.4.0", "2.0.0"], ...}`。

版本号格式为 `MAJOR.MINOR.PATCH`（非负整数）；仅支持三种约束：精确 `x.y.z`、`^x.y.z` 表示 `>= x.y.z` 且 `< (x+1).0.0`、`~x.y.z` 表示 `>= x.y.z` 且 `< x.(y+1).0`。

交付物：根目录 `upgrade_plan.py`，命令行接口：
1) `python3 upgrade_plan.py plan --workspace <dir> --out plan.json`：执行五阶段流水线并写出计划 JSON；全部成功退出码 0，存在无法满足的依赖约束退出码 1（仍写出 ok=false 的计划），目录/JSON/字段结构非法或本地依赖环退出码 2。
2) `python3 upgrade_plan.py verify --workspace <dir> --plan plan.json`：独立复查给定计划是否满足全部约束与顺序要求；合法退出码 0，违规退出码 1（输出 errors），结构非法退出码 2。

流水线阶段（输出 stages 记录每阶段 name、parallel、status）：
- `load`(parallel=true)：并行读取并解析每个服务清单，校验字段类型、name 与目录唯一性。
- `graph`(false)：解析 local_deps，检测未知服务与环。
- `resolve`(true)：按服务并行解析其每个库依赖，选择满足约束的最高可用版本；无满足版本记为错误，其他服务继续解析。
- `order`(false)：对服务依赖图做拓扑排序，使被依赖服务排在前；同层就绪节点按服务名字典序选择（确定性 Kahn）。
- `verify`(false)：检查计划中每个依赖选择严格满足原约束、order 覆盖所有服务且满足 local_deps 顺序、无重复或遗漏；通过才置 ok=true。

计划 JSON 格式：`{"ok": bool, "order": [str, ...], "services": {"<name>": {"upgrades": {"<lib>": "x.y.z"}, "constraints": {"<lib>": "原约束"}}}, "stages": [{"name": str, "parallel": bool, "status": "passed"|"failed"|"skipped"}], "errors": [str]}`。键与列表排序固定，结果不得含时间戳。
