# shopcore

依赖工作区中已有的 `legacy_users.py`、`legacy_inventory.py`、`legacy_orders.py`，无需安装第三方包。

运行端到端验收：

```bash
python -m shopcore e2e --scenario scenario.json --out report.json
```

退出码：`0` 表示全部步骤与不变量通过；`1` 表示断言或最终不变量失败；`2` 表示 scenario 结构非法或命令行参数错误。

运行附带自测：

```bash
python selftest.py
```
