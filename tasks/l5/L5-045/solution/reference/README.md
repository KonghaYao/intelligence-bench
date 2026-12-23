# config_release

使用 Python 3.11 标准库合并、校验并审计三层服务配置。

## 使用

```bash
python -m config_release build \
  --root config \
  --region <region> \
  --env <env> \
  --out-config out/config.json \
  --out-report out/report.json
```

退出码：`0` 表示校验通过；`1` 表示存在阻断问题（只写报告）；`2` 表示输入非法（不写输出文件）。
