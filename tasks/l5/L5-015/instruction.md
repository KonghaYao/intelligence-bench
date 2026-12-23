实现一个确定性的批任务排程器及排程校验器，把带依赖和耗时的任务分配到固定并行槽位中，并验证排程满足依赖与容量约束。仅使用 Python 3.11 标准库。

输入 `jobs.json`：`{"parallelism": 2, "jobs": [{"id": "a", "deps": [], "duration": 3}, ...]}`。要求 id 唯一非空、duration 为正整数、parallelism 为正整数、deps 不含未知 id、自依赖或环。

交付物：根目录 `scheduler.py`，命令行接口：
1) `python3 scheduler.py plan <jobs.json>`：校验配置并按下方算法生成排程，输出 JSON；配置非法时退出码 2 并输出 `{"error": "..."}`。
2) `python3 scheduler.py verify <jobs.json> <schedule.json>`：独立校验给定排程；合法退出码 0 输出 `{"valid": true, "errors": []}`，非法退出码 1 并列出所有违规；输入结构非法退出码 2。

确定性排程算法（必须严格实现）：
- 时间为离散整数刻，t 从 0 开始；任务不可抢占，占用一个槽位持续 duration，finish = start + duration。
- 每个整数时刻 t：先释放 finish <= t 的任务；再把依赖均已完成（finish <= t）且未启动的任务加入就绪集合；按 id 字典序依次启动就绪任务，直到运行中任务数达到 parallelism 或就绪集合为空。
- 若仍有未完成任务但既无运行中任务也无就绪任务，则输入非法。
- 输出格式：`{"schedule": [{"id": "...", "start": int, "finish": int}, ...], "makespan": int, "critical_path": int, "verified": true}`；schedule 按 id 字典序；makespan 为最大 finish；critical_path 为依赖图最长加权路径长度（节点 duration 之和）。
- `plan` 生成后必须执行与 `verify` 相同的内部校验，通过才置 verified=true 并退出 0。
- `verify` 检查：覆盖全部且仅覆盖输入任务（不重不漏）、start >= 0、finish == start + duration、依赖 finish <= 后继 start、任意时刻并发运行数 <= parallelism；违规需在 errors 中给出可区分的描述。
