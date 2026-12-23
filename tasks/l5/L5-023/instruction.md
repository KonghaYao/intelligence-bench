你需要在 /workspace/incident-router 完成一个运维事件派发项目：按服务归属、严重级、值班时段、技能、工具权限和当前负载选择响应工程师，并在无人可用时按升级链处理。

项目目录已提供：
- data/services.json：字段 service、team、tier、allowed_tools（列表）、runbook_url、escalation（按顺序排列的升级项，如 "team:sre" 或 "manager:alice"）。
- data/engineers.json：字段 id、teams（列表）、skills（列表）、tools（列表）、timezone（如 "+08:00" 或 "-05:00"）、shift_local（{"start":"09:00","end":"18:00"}，start 大于 end 表示跨午夜）、max_concurrent（整数）、open_incidents（整数）、hourly_cost_cents、oncall（布尔值）。
- data/incidents.json：字段 id、service、severity（P0–P3）、timestamp（UTC ISO-8601，可带 Z 或偏移）、required_skills、required_tools。
- tests/test_smoke.py：基础检查。

实现 Python 3.11 标准库包 incident_router 与 CLI：
python -m incident_router.cli plan --services data/services.json --engineers data/engineers.json --incidents data/incidents.json [--out plan.json]

处理规则：
1. 事件按严重级 P0、P1、P2、P3 排序，同严重级按 timestamp 升序，再按 id 字典序处理。每派发一个事件，相应工程师的已占用事件数加 1。
2. 先检查事件要求的工具是否都在所属服务的 allowed_tools 中；若有工具不被允许，事件进入 unassigned，reason="tool_not_allowed"。
3. 将事件 UTC 时间转换到工程师时区判断是否在 shift_local 内。跨午夜班次（如 22:00–06:00）按覆盖跨日处理。工程师可用于本事件的容量为 open_incidents + 本批次已分配数 < max_concurrent。
4. 基础合格条件：oncall 为 true、在值班时段、具备全部 required_skills、具备全部 required_tools、容量未满。首选阶段只考虑 teams 包含服务 team 的工程师。
5. 选择排序固定为 (当前占用数, hourly_cost_cents, id) 字典序，当前占用数包含 open_incidents 与本批次新增。P0 需要两名不同工程师；只有同一阶段能提供两名合格候选时才接受该阶段；P1–P3 只需一名。
6. 若当前阶段候选不足，按 escalation 顺序逐项尝试：
   - "team:<name>"：要求工程师 teams 包含该 name，其余条件与基础合格条件相同。
   - "manager:<id>"：按 id 找工程师，只要求 oncall=true、在值班时段、具备 required_tools 且容量未满；required_skills 不强制，但输出中必须把 stage 记为对应的升级项。
7. 若升级链耗尽仍无人满足，unassigned 中记录 reason="insufficient_responders"（P0 找不到两名也使用该原因）。服务不存在时 reason="unknown_service"。
8. 输出 JSON：{"assignments":[{"incident_id","severity","stage","primary":{"engineer_id","tools"},"secondary":null或{"engineer_id","tools"},"runbook_url"}], "unassigned":[{"incident_id","reason"}]}。tools 为事件 required_tools 的去重列表（保持输入顺序）；stage 为首选成功时的 "owner_team"，或升级项原文。assignments 与 unassigned 均按第 1 条的处理顺序排列。
9. 导出函数 assign_incidents(services, engineers, incidents) -> dict，不修改入参；配置字段缺失或时间格式非法时抛出 ValueError，CLI 对应退出码 2。

交付物：incident_router/__init__.py、incident_router/cli.py、tests/test_router.py、README.md。
