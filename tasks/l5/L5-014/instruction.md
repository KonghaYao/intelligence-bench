实现一个面向微服务配置仓库的发布前校验工作流，把单文件校验、跨文件引用检查与环境策略检查串成带门禁的阶段流水线。仅使用 Python 3.11 标准库，不联网。

输入目录：`configs/` 下若干 `*.json` 服务配置，字段为 `service`（唯一字符串）、`port`（整数）、`replicas`（整数）、`env`（dev/staging/prod）、`depends_on`（服务名数组）、`debug`（bool，可选，默认 false）。另有 `rules.json`：`{"ports": {"min": 1024, "max": 65535}, "replicas": {"min": 1, "max": 10}, "prod_min_replicas": 3, "prod_debug_forbidden": true}`。

交付物：根目录 `cfgcheck.py`，命令行接口：
1) `python3 cfgcheck.py plan --configs configs --rules rules.json`：输出 `{"stages": [{"name": "schema", "parallel": true, "depends_on": []}, {"name": "crossref", "parallel": false, "depends_on": ["schema"]}, {"name": "policy", "parallel": false, "depends_on": ["crossref"]}, {"name": "report", "parallel": false, "depends_on": ["policy"]}]}`。
2) `python3 cfgcheck.py check --configs configs --rules rules.json --report report.json`：执行流水线并写报告；退出码 0=全部通过，1=存在校验错误，2=参数或规则文件不可读/结构非法。

阶段与门禁语义：
- schema 阶段并行校验每个配置文件：必须是 JSON 对象，字段类型正确、env 合法、service 不得重复，port/replicas 范围符合 rules。每条错误记录 `{stage, file, field, message}`。
- 门禁：schema 有任何错误时，crossref 与 policy 不执行并在报告中标记 skipped，直接进入 report 阶段。
- crossref 阶段串行检查：depends_on 中服务存在、无自依赖、port 在所有配置中唯一；有错误则 policy 跳过。
- policy 阶段串行检查：env 为 prod 时 replicas >= prod_min_replicas；若 prod_debug_forbidden 为 true，则 env 为 prod 时 debug 不得为 true。
- report 阶段按 (stage, file, field, message) 排序聚合错误，计算 ok，并原子写出 report.json；即使前置阶段失败也必须产出可诊断报告。

报告格式：`{"ok": bool, "stages": [{"name": "schema", "status": "passed"|"failed"|"skipped", "errors": [...]}, ...], "summary": {"errors": int, "files": int}}`。同一输入两次运行报告字节级一致（不含时间戳）。
