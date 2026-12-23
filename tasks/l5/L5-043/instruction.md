场景：平台多个服务各自维护 API 契约片段，联合发布前需要合并为统一契约，并与上一版本集成契约做兼容性比较，给出最终验收结论。

工作区 `contracts/` 下每份 `<service>.json` 结构：`service`（与文件名一致的字符串）、`version`（x.y.z 语义化版本）、`schemas`（对象，键为 schema 名，值为仅含 `type`、`required`、`properties` 的子集；`type` 取 `object`、`string`、`integer`、`boolean`、`array`，`array` 还含 `items` 类型；`properties` 的值同样是 schema）、`endpoints`（数组，每项含 `method` 大写、`path` 以 `/` 开头、`request_schema` 与 `response_schema`（字符串，`<schema>` 指本服务，`<service>#<schema>` 指跨服务引用，也可为 null）、`status_codes` 整数数组）、`depends_on`（数组，每项含 `service` 与逗号分隔的 `>=x.y.z`、`<x.y.z`、`=x.y.z` 约束，可省略）。

请用 Python 3.11 标准库实现包 `contract_accept`，提供命令 `python -m contract_accept merge --contracts contracts --out integrated.json --report acceptance-report.json [--baseline baseline.json]`，不得联网与使用第三方库。

合并与验收规则：
- 输入文件缺失、JSON 解析失败、必需字段缺失或类型错误、版本或路径格式非法时，视为结构错误：退出码 2，stderr 以 `INVALID_INPUT:` 开头，不写任何输出文件。
- 合并时将 schema 键限定为 `<service>.<schema>`；端点输出按 `(path, method)` 升序，每项含 `method`、`path`、`service`、`request_schema`、`response_schema`（已解析为限定名或 null）、`status_codes`；`services` 按服务名升序记录 version 与端点数量。
- 阻断性问题：两个服务声明相同 `(method, path)` 记 `PATH_CONFLICT`；引用不存在的 schema 记 `UNRESOLVED_REF`；依赖服务不存在记 `MISSING_DEPENDENCY`，版本不满足约束记 `VERSION_UNSATISFIED`。
- 提供 `--baseline` 时（基线为已合并契约格式），将当前合并结果与基线比较：删除端点记 `ENDPOINT_REMOVED`；同一端点请求 schema 新增必填字段记 `REQUEST_REQUIRED_ADDED`，请求字段类型变化记 `REQUEST_TYPE_CHANGED`；响应 schema 删除字段记 `RESPONSE_FIELD_REMOVED`，响应字段类型变化记 `RESPONSE_TYPE_CHANGED`。以上均为阻断性问题；新增端点记非阻断的 `ENDPOINT_ADDED`。顶层 `required` 变化按字段集合比较，仅新增可选字段不记问题。
- 存在阻断性问题时 `accepted` 为 false、退出码 1，只写报告不写 integrated 输出；无阻断问题时退出码 0，写出 integrated 与报告。

报告格式：`{accepted, issues: [{code, severity: blocking|info, service, detail}] 按 (code, service, detail) 升序, compatibility: {status: compatible|incompatible|no_baseline, breaking, additions}, summary: {service_count, endpoint_count, schema_count, issue_count}}`。所有 JSON 使用 UTF-8、顺序确定、无时间戳，重复运行字节一致。交付物为 `contract_accept` 包、`__main__.py` 与最少使用说明。
