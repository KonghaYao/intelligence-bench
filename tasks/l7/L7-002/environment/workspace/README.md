# inkpress

`inkpress` 是内容团队使用的离线静态文档构建器。项目只依赖 Node.js 20+ 标准库，不需要 `npm install`，也不访问外网。

## 约定与承诺

- **命令行稳定**：`node bin/inkpress.js build` 执行增量构建，`--full` 忽略缓存重新渲染，`--clean` 先清空输出与缓存；`inkpress clean` 删除输出与缓存。
- **输出可复现**：相同的源文件、布局与局部模板，重复干净构建应得到逐字节一致的 `dist/` 与 `build-manifest.json`。
- **增量可靠**：增量构建必须与清空缓存后的全量构建在文件集合与逐文件内容上完全一致；修改页面、布局、被引用的局部模板以及删除源文件都不会留下旧内容或残留产物。
- **缓存是优化而非事实来源**：缓存损坏、缺失或与输出不一致时，构建器应安全重建，而不是复用错误产物或直接失败。
- **模板边界**：布局与局部模板只能来自配置的 `layouts/` 与 `partials/` 目录；越出目录的路径必须被拒绝。
- **文件格式**：Markdown 页面以 `---` 包围的元数据开头（支持 `title`、`layout`、`description`）；正文可以用 `{{> name }}` 引用 `partials/` 下的局部模板（省略扩展名时按 `.md` 解析）。布局使用 `{{ title }}`、`{{ description }}` 与 `{{ content }}` 占位符。

## 目录

```text
bin/inkpress.js       命令行入口
src/                  构建、Markdown 与模板实现
content/              示例 Markdown 页面
layouts/              页面布局（docs.html、page.html）
partials/             可复用的局部模板（nav.html、footer.html、tip.md）
test/                 node --test 测试
```

## 使用

```bash
# 增量构建：输出 dist/ 与 build-manifest.json，缓存写到 .inkpress-cache.json
node bin/inkpress.js build

# 全量构建（忽略缓存）
node bin/inkpress.js build --full

# 清理输出与缓存并全量构建
node bin/inkpress.js build --clean

# 删除输出与缓存
node bin/inkpress.js clean

# 运行测试
node --test
```

可选参数：`--source DIR`（默认 `content`）、`--layouts DIR`（默认 `layouts`）、`--partials DIR`（默认 `partials`）、`--out DIR`（默认 `dist`）、`--manifest FILE`（默认 `build-manifest.json`）、`--cache FILE`（默认 `.inkpress-cache.json`）。

`build-manifest.json` 记录输出页面列表（`source`、`output`、`title`、`hash`），供发布流水线核对产物。

## 已知限制

当前仓库没有整理过缺陷清单；现有自动化测试主要覆盖正常构建路径，尚未覆盖真实团队编辑页面、布局与局部模板的方式。README 中的承诺需要通过实际构建行为逐一验证。
