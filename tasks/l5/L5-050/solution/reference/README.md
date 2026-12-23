# data_product

使用 Python 3.11 标准库构建数据产品包：

```bash
python -m data_product build --input input --out product
```

退出码：

- `0`：全部验收通过并生成完整 product；
- `1`：存在阻断质量问题，仅生成 `quality-report.json`；
- `2`：输入 JSON 损坏或结构缺失，stderr 以 `INVALID_INPUT:` 开头，不写出文件。
