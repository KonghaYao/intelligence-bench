为一个离线 Python 3.11 项目实现本地 CI 编排器：读取 JSON 配置，展开矩阵、解析依赖、按 wave 并行执行并汇总验证结果。仅使用标准库。

交付物：根目录 `ci_runner.py`，命令行接口：
- `python3 ci_runner.py plan <ci.json>`：输出 `{"waves": [["实例id", ...], ...]}`；配置非法时退出码 2 并输出 `{"error": "..."}`。
- `python3 ci_runner.py run <ci.json> [--report report.json] [--max-parallel N] [--fail-fast]`：执行并写报告（默认 `report.json`）；退出码 0=全部成功，1=存在失败或跳过，2=配置非法。

配置格式：`{"max_parallel": 2, "jobs": {...}}`，每个 job 为 `{"cmd": "shell 命令", "needs": ["job名"], "matrix": {"维度": ["值", ...]}}`。`needs` 与 `matrix` 可省略。

语义要求：
- `needs` 引用不存在的 job、存在依赖环、矩阵为空或含重复值等均视为非法配置（退出码 2），且 `run` 不得启动任何命令。
- 含 `matrix` 的 job 按笛卡尔积展开，实例 id 为 `job[键=值,键=值]`（键按字典序），例如 `test[py=3.10]`；实例执行时注入环境变量 `MATRIX_<大写键>=值`（如 `MATRIX_PY=3.10`）。下游依赖原 job 名表示依赖其全部展开实例。
- wave 计算：无依赖实例在 wave 0，其余为 1 + 所有依赖所在 wave 最大值；每层按实例 id 字典序排序。
- run 按 wave 推进，同一 wave 内并行执行不超过 `max_parallel`（`--max-parallel` 覆盖配置）；命令通过 shell 在工作目录执行，并设置 `CI_JOB_ID` 为实例 id。
- 依赖失败或被跳过的实例不执行并标记 `skipped`；无依赖关系的分支继续执行。`--fail-fast` 时，首个失败出现后不再启动任何尚未开始的实例（标记 skipped）。
- 执行结束后进入串行校验汇总阶段：确认每个实例恰好出现一次、状态合法、waves 与计划一致，然后写出最终报告并返回退出码。

报告格式：`{"status": "success"|"failed", "waves": [[...]], "jobs": {"<instance_id>": {"status": "success"|"failed"|"skipped", "exit_code": int|null}}, "summary": {"succeeded": int, "failed": int, "skipped": int}}`，键按字典序输出。
