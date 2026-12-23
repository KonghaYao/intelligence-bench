场景：多个团队提交了独立插件子包，需要统一校验依赖与命令冲突、打包成可分发目录，并在加载阶段按依赖顺序执行冒烟验收。

工作区 `plugins/<id>/` 下含 `plugin.json` 与 `main.py`。`plugin.json` 结构：`{id, version（x.y.z）, api_version（整数）, requires: [{plugin, constraint}]（可省略）, provides: [命令名], config: 任意 JSON 对象（可省略）, smoke: {command, args, expect}（可省略）}`，constraint 为逗号分隔的 `>=x.y.z`、`<x.y.z`、`=x.y.z`。host 文件 `host.json`：`{host_id, api_version}`。`main.py` 必须定义 `register(ctx)`，返回 `{命令名: 可调用对象}`，可调用对象接收 args 字典并返回 JSON 可序列化字典；`ctx` 为 `{plugin_id, config}`。

请用 Python 3.11 标准库实现包 `plugin_builder`，提供两个命令（不得联网与使用第三方库）：
- `python -m plugin_builder build --src plugins --host host.json --out dist`
- `python -m plugin_builder verify --dist dist --report verify-report.json`

build 规则：
- plugin.json 结构非法、JSON 损坏、main.py 缺失或 host.json 非法：退出码 2，stderr 以 `INVALID_INPUT:` 开头，不写 dist。
- 阻断问题：重复插件 id 记 `DUPLICATE_PLUGIN`；api_version 与 host 不一致记 `API_MISMATCH`；依赖缺失记 `MISSING_DEPENDENCY`；版本约束不满足记 `VERSION_UNSATISFIED`；依赖成环记 `DEPENDENCY_CYCLE`；不同插件声明同一命令记 `COMMAND_CONFLICT`。
- 有问题时 accepted 为 false、退出码 1，dist 中只写 `acceptance-report.json`；全部通过退出码 0：把每个插件目录原样复制到 `dist/plugins/<id>/`，生成 `dist/registry.json`（`{host_id, api_version, plugins: 按 id 升序, command_map: 按命令名字典序, load_order: 依赖优先且同层按 id 字典序}`）、`dist/DELIVERY.json`（`files: 按相对 path 升序，含 path、sha256、size；bundle_sha256 按 path:sha256 每行拼接后 sha256`）与 `dist/acceptance-report.json`。`plugins` 每项含 `id`、`version`、`requires`、`provides`。

verify 规则：
- registry.json 缺失或非法：退出码 2。
- 校验 DELIVERY.json 中每个文件的 sha256 与 size（不符记 `DELIVERY_HASH_MISMATCH`），按 load_order 通过 importlib 加载每个插件 main.py 并调用 `register(ctx)`：导入失败记 `LOAD_FAILED`，返回命令集合与 provides 不一致记 `COMMAND_MISMATCH`；对声明 smoke 的插件调用其命令并比较返回值与 expect（字典与列表递归精确相等），异常或不等记 `SMOKE_FAILED`。
- 退出码：无问题 0；存在问题 1，问题列表按 `(code, plugin, detail)` 升序写入报告 `{accepted, load_order, smoke_order, command_map, issues, summary}`；不得修改 dist 中既有文件（可写 `--report`）。build 与 verify 的报告均无时间戳，重复运行字节一致。

交付物为 `plugin_builder` 包、`__main__.py` 与最少使用说明。
