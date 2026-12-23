# change_bundle

Python 3.11 标准库实现的确定性变更汇总与验收工具，不访问网络，不依赖第三方库。

## 使用

```bash
python -m change_bundle build --input changes --coordination coordination.json --out delivery
```

退出码：

- `0`：全部验收通过，生成完整交付目录。
- `1`：存在阻断问题，仅生成 `delivery/acceptance-report.json`。
- `2`：输入结构无效，stderr 以 `INVALID_INPUT:` 开头，且不会创建或改写 `delivery`。

输出均为 UTF-8，JSON 键与要求的数组均按确定顺序生成，不包含时间戳，重复运行字节一致。`bundle_sha256` 按 `files` 中升序条目的 `path:sha256` 每行（含行尾换行）拼接后计算。
