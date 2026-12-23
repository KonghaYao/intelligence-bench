# plugin_builder

仅依赖 Python 3.11 标准库。

## 构建

```bash
python -m plugin_builder build --src plugins --host host.json --out dist
```

## 校验

```bash
python -m plugin_builder verify --dist dist --report verify-report.json
```

退出码：0 表示通过；1 表示存在验收阻断问题；2 表示输入或 registry 非法。
