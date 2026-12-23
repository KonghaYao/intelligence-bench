场景：三个团队分别交付了 billing、inventory、gateway 三个组件，工作区 `deliverables/<组件名>/` 下各含 `manifest.json` 与产物文件，需要编写最终验收工具，确认交付物完整、依赖版本匹配、测试证据齐全后汇总成可发布的交付包。

请用 Python 3.11 标准库实现包 `acceptance_kit`，提供命令 `python -m acceptance_kit verify --deliverables deliverables --out dist`。不得联网，不得依赖第三方库。

输入 `manifest.json` 字段：`component`（与目录名一致的非空字符串）、`version`（形如 1.2.3 的非负整数语义化版本）、`artifacts`（非空数组，每项含 `path`、`required` 布尔、`sha256` 小写 64 位十六进制）、`tests`（含 `passed`、`failed` 非负整数以及 `log` 相对路径）、`depends_on`（数组，每项含 `component` 与使用 `>=x.y.z`、`<x.y.z`、`=x.y.z` 逗号组合的版本约束，可省略）。所有路径必须是相对路径且不得包含 `..` 或以 `/` 开头。

验收规则：
- 任一 manifest 结构非法、路径越界、版本格式错误、组件名重复，或组件目录中存在未在 manifest 声明的文件时，视为输入错误：退出码 2，stderr 输出以 `INVALID_INPUT:` 开头的信息，不创建也不改写 `dist`。
- 对每个组件检查：必需产物存在且实际 sha256 与声明一致（`MISSING_ARTIFACT`、`HASH_MISMATCH`）；非必需产物缺失不报错但不得计入汇总；测试失败数为 0 且日志存在并包含一行 `RESULT: PASS`（`TEST_FAILED`、`MISSING_TEST_LOG`、`INVALID_TEST_LOG`）；依赖组件存在且版本满足全部约束（`MISSING_DEPENDENCY`、`VERSION_UNSATISFIED`）。
- 存在任一问题时 `accepted` 为 false、退出码 1，`dist` 中只允许写 `dist/acceptance-report.json`，不得写 `DELIVERY_MANIFEST.json` 或复制产物；全部通过时退出码 0，在 `dist/<component>/<path>` 复制所有已声明的存在产物，并写入 `dist/DELIVERY_MANIFEST.json` 与 `dist/acceptance-report.json`。

固定输出格式：
- `acceptance-report.json`：`accepted` 布尔、`components`（按 component 升序，每项含 `component`、`version`、`artifact_count`、`total_bytes`、`status` 取 `accepted` 或 `rejected`）、`issues`（按 `code`、`component`、`detail` 升序，每项含 `code`、`component`、`detail`）、`summary`（`component_count`、`artifact_count`、`total_bytes`、`issue_count`、`accepted_count`）。
- `DELIVERY_MANIFEST.json`：`files`（按相对 `dist` 的 path 字典序，每项含 `path`、`sha256`、`size`）、`bundle_sha256`（将所有 `files` 项按 `path:sha256` 每行拼接后计算 sha256）、`summary`（`component_count`、`file_count`、`total_bytes`）。
- 所有 JSON 使用 UTF-8，键序与数组顺序确定，不含时间戳，相同输入重复运行字节一致。

交付物为可导入的 `acceptance_kit` 包、`__main__.py` 入口与最少使用说明；不要只提交伪代码或手工示例报告。
