# cfgagent

本地配置代理，仅依赖 Python 3 标准库。

## 常用命令

- `python -m cfgagent migrate-state --state <dir>`
- `python -m cfgagent inspect --state <dir> --active <dir>`
- `python -m cfgagent apply --state <dir> --active <dir> --package <dir> --healthcheck <cmd>`
- `python -m cfgagent repair --state <dir> --active <dir>`
- `python -m cfgagent daemon --state <dir> --active <dir> --incoming <dir> --healthcheck <cmd>`

v1 状态 fixture 位于 `fixtures/state_v1/state.json`。

架构说明见 `docs/ADR.md`，运维说明见 `docs/RUNBOOK.md`。自动化测试可通过 `python -m unittest discover -s tests -v` 执行。
