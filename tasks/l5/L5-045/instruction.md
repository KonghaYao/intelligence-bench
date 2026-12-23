场景：服务发布前需要合并 base、区域、环境三层配置，按 schema 做类型与键校验，并对敏感值进行发布前审计，最终输出可用配置与验收报告。

工作区 `config/` 包含：`base.json`、`regions/<region>.json`、`envs/<env>.json`、`schema.json`。请用 Python 3.11 标准库实现包 `config_release`，提供命令 `python -m config_release build --root config --region <region> --env <env> --out-config out/config.json --out-report out/report.json`，不得联网与使用第三方库。

合并语义：按 base、region、env 顺序覆盖；对象逐层递归合并，数组与标量由高优先级层整体替换。schema 为树形对象描述，节点含 `type`（`object`、`string`、`integer`、`boolean`、`array`，其中 `array` 含 `items` 类型）、`properties`（子节点）、`required`（必填子键数组，仅 object 使用）；顶层另有 `secret_keys`（敏感键名数组，按小写比较，键名等于敏感词或以下划线分词包含该词即命中）。

验收规则：
- base/region/env JSON 解析失败、schema 非法、region 或 env 文件不存在时：退出码 2，stderr 以 `INVALID_INPUT:` 开头，不写任何输出文件。
- 阻断问题：缺少必填键记 `MISSING_REQUIRED`；值类型或数组元素类型不符记 `TYPE_MISMATCH`；出现 schema 未声明的键记 `UNKNOWN_KEY`；命中 secret_keys 的键其值为非 `vault://` 且非 `env:` 开头的引用（含非字符串值）记 `SECRET_LEAK`。
- 存在任一问题时 accepted 为 false、退出码 1，只写 report 不写 config；全部通过时退出码 0，config 写合并后的完整配置，report 写：`{accepted, layers: [base, region, env 中实际参与的文件相对路径], resolved（合并配置）, redacted（结构相同但命中 secret_keys 的值统一替换为 ***）, issues: [{code, path, detail}] 按 (code, path, detail) 升序, checks: {missing_required, type_mismatch, unknown_key, secret_leak 各计数}, summary: {layer_count, leaf_count, issue_count}}`。
- 键路径用点号连接，数组下标不进入路径（数组作为整体校验 items 类型）。所有输出 UTF-8、顺序确定、无时间戳，重复运行字节一致。

交付物为 `config_release` 包、`__main__.py` 与最少使用说明。
