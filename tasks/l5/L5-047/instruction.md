场景：多个模块各自维护 Markdown 文档与可运行示例，需要集成为静态文档站点，并在发布前验证内部链接、锚点与全部示例是否可运行。

工作区 `src/modules/<module>/module.json` 结构：`{module, docs: [{id, title, order, file}], examples: [{name, file, expect_exit}]}`，file 相对该模块目录。请用 Python 3.11 标准库实现包 `docs_bundle`，提供命令 `python -m docs_bundle build --src src --out site --report site/acceptance-report.json`，不得联网与使用第三方库。

转换与验收规则：
- 支持的 Markdown 子集：`#`、`##`、`###` 标题；段落；三重反引号代码块；`- ` 无序列表；链接 `[文本](target)`。锚点 slug 规则：取标题文本，小写化，把空白与除字母数字、连字符、下划线、汉字之外的字符替换为 `-`，合并连续 `-` 并去掉首尾 `-`；同页重复 slug 依次追加 `-2`、`-3`。
- 链接 target 形式：`<doc-id>`、`<doc-id>#<anchor>`、`example:<name>` 或 `http(s)://...`。外部链接不校验；内部链接目标文档不存在或锚点不存在记 `BROKEN_LINK`；`example:<name>` 未在任一声明示例中出现记 `UNKNOWN_EXAMPLE`。
- 所有模块按 module 名升序，文档按 (order, id) 升序生成页面，页面名为 `<doc-id>.html`，并生成 `site/index.html` 按该顺序列出文档链接；每个标题带 `id` 属性，内部链接改写为相对站点根的文件名（如 `other.html#anchor`），`example:` 链接渲染为该示例文件路径文本。
- 每个声明示例文件必须存在（`MISSING_EXAMPLE`），并在其模块目录下以 `python3 <file>` 执行，退出码必须等于 expect_exit（`EXAMPLE_FAILED`）；每个示例必须至少被某篇文档以 `example:<name>` 引用（`UNREFERENCED_EXAMPLE`）。
- 重复 doc id 记 `DUPLICATE_DOC`；module.json 结构非法或 JSON 损坏：退出码 2，stderr 以 `INVALID_INPUT:` 开头，不写任何输出文件。
- 任一阻断问题：accepted 为 false、退出码 1，只写报告；全部通过：退出码 0，写出全部 HTML、index.html、`site/manifest.json` 与报告。manifest 包含按 doc id 升序的 `{pages: [{id, title, path, sha256}], index_sha256}`。
- 报告格式：`{accepted, pages: [doc id], links_checked, examples: [{name, status: passed|failed, exit_code}], issues: [{code, subject, detail}] 按 (code, subject, detail) 升序, summary: {module_count, page_count, example_count, issue_count}}`。所有输出确定性、无时间戳，重复运行字节一致。

交付物为 `docs_bundle` 包、`__main__.py` 与最少使用说明。
