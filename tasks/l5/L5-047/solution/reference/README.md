# docs_bundle

使用 Python 3.11 标准库构建并验收静态文档站点。

## 构建

```bash
python -m docs_bundle build --src src --out site --report site/acceptance-report.json
```

- `src/modules/<module>/module.json` 描述模块文档与示例。
- 全部通过时退出码为 0，并生成 HTML、`index.html`、`manifest.json` 与报告。
- 存在验收问题时退出码为 1，仅写报告。
- 输入结构非法或 JSON 损坏时退出码为 2，并输出以 `INVALID_INPUT:` 开头的错误信息。
