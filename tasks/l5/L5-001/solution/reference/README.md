# release_decomposer

仅使用 Python 3 标准库的确定性发布计划生成器。

## 用法

python -m release_decomposer plan --brief case.json --out plan.json
python -m release_decomposer validate --plan plan.json

plan 失败时返回 2，并向 stderr 输出 INVALID_BRIEF:、UNKNOWN_DEPENDENCY: 或 DEPENDENCY_CYCLE:。
validate 合法时输出 VALID 并返回 0，否则返回非 0 并输出错误码。
