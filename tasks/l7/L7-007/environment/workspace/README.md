# exportguard

`exportguard` 是一个仅依赖 Python 3 标准库的客户数据导出工具：读取本地 SQLite 数据源，
按 profile 对字段做脱敏，写出 CSV/JSON 导出包、清单（manifest）与审计记录。

## 目录

- `exportguard/`：源码与 CLI
- `policies/data-export-policy.md`：法务与数据平台发布的导出策略（硬性条款）
- `config/exportguard.json`：默认配置
- `profiles/analytics_export.json`：分析团队导出 profile
- `data/sample.db`：由 `tools/generate_sample_db.py` 生成的样例数据库
- `tools/generate_sample_db.py`：确定性样例/压测数据生成器
- `tools/check_export.py`：清单与文件一致性检查工具
- `tickets/`、`audit-prep/`、`logs/`：近期工单、审计准备笔记与试运行日志
- `tests/`：既有测试（离线，`python3 -m unittest discover -s tests`）

## 快速命令

```bash
python3 -m exportguard --help
python3 -m exportguard list-profiles --profiles-dir profiles
python3 -m exportguard export --db data/sample.db --profile analytics_export \
  --profiles-dir profiles --out var/export.csv --manifest var/export.manifest.json \
  --audit var/export.audit.jsonl --log-file var/export.log --format csv
python3 tools/check_export.py --db data/sample.db --profile analytics_export \
  --profiles-dir profiles --out var/export.csv --manifest var/export.manifest.json
python3 -m unittest discover -s tests -v
```

CLI 子命令、profile 结构与 CSV/JSON 基本格式属于兼容性契约；`--format` 可由输出文件后缀
推断（`.json` 为 JSON，其余为 CSV）。
