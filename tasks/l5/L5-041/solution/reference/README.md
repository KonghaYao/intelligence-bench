# acceptance_kit

Python 3.11 标准库实现的离线交付验收工具。

## 使用

`python -m acceptance_kit verify --deliverables deliverables --out dist`

工具先严格校验全部 manifest、路径和工作区文件；输入非法时退出码为 2，stderr 以 `INVALID_INPUT:` 开头且不改动输出目录。语义验收发现问题时退出码为 1，只写入 `dist/acceptance-report.json`。全部通过时退出码为 0，复制产物并生成 `dist/acceptance-report.json` 与 `dist/DELIVERY_MANIFEST.json`。

`DELIVERY_MANIFEST.json` 的 `files` 覆盖复制后的产物和验收报告，不包含该清单文件自身；`bundle_sha256` 按排序后的 `path:sha256` 行以换行连接后计算。输出不含时间戳，相同输入重复运行得到相同字节。
