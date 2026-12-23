# contract_accept

仅使用 Python 3.11 标准库实现契约片段合并、引用与依赖校验、基线兼容性比较和验收报告生成。

## 用法

    python -m contract_accept merge --contracts contracts --out integrated.json --report acceptance-report.json [--baseline baseline.json]

退出码：

- `0`：验收通过，已写出 integrated 契约和报告。
- `1`：存在阻断性问题，仅写出报告。
- `2`：输入结构错误，stderr 以 `INVALID_INPUT:` 开头，不写出文件。
