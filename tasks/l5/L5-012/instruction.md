为空项目实现一个增量式静态文档站点构建器，将「发现变更 → 并行渲染与复制 → 串行完整性验证 → 原子提交清单」组织为可重复执行的流水线。仅使用 Python 3.11 标准库，离线运行。

输入目录：`content/` 下若干 `.md` 文件（文件名即页面名，`intro.md` → `intro.html`）；`assets/` 下任意静态资源（按相对路径复制）；输出目录由 `--out` 指定。

Markdown 子集转换规则（必须严格实现）：
- 以空行分隔块；若块首行以 `# ` 开头，输出 `<h1>标题</h1>`，否则输出 `<p>文本</p>`。
- 文本中的 `[文字](目标)` 转为 `<a href="目标">文字</a>`；若目标以 `.md` 结尾，href 改为对应 `.html`。
- 完整页面为 `<!doctype html><html><head><meta charset="utf-8"><title>{页面名}</title></head><body>{正文}</body></html>`，页面名为不含扩展名的文件名。

交付物：根目录 `site_builder.py`，提供子命令：
1) `python3 site_builder.py plan --content content --assets assets --out dist`：不写输出文件，向 stdout 输出 JSON。要求阶段顺序固定为 `discover`(parallel=false)、`render`(true)、`copy_assets`(true)、`verify`(false，task_ids 含 `link-integrity` 与 `output-presence`)、`commit_manifest`(false)；每项为 `{"name": ..., "parallel": ..., "task_ids": [...]}`，task_ids 按字典序。
2) `python3 site_builder.py build --content content --assets assets --out dist [--workers 4]`：
- discover 阶段计算源文件 SHA-256，并与 `dist/manifest.json` 中上次哈希比较，得到 changed 与 reused；未变化页面与资源必须复用已有输出，不得重写。
- render 与 copy_assets 仅处理变更文件并并行执行，并行度不超过 `--workers`。
- verify 为串行屏障：检查每个页面的内部 `.md` 链接目标在 content 中存在，且输出目录对应 `.html` 与资源文件存在；失败则写出 `dist/report.json`（verified=false 与错误列表），不更新 `dist/manifest.json`，退出码 1。
- 验证成功后原子更新 `dist/manifest.json`（记录相对路径与 sha256），再写 `dist/report.json`，退出码 0。

`dist/report.json` 至少包含：`verified`(bool)、`changed`（排序后的相对路径列表）、`reused`（排序后列表）、`stages`（执行顺序，含 name/parallel/task_ids）、`errors`（成功时为空数组）。

约束：相同输入重复构建需缓存命中、报告内容确定；构建失败不得写入半成品 manifest；不得修改 content 与 assets。
