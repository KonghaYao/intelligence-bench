# atlas-press

Offline static documentation site builder for the Atlas platform docs. It compiles
Markdown files with YAML-style frontmatter into static HTML pages, navigation data,
a search index, and a release manifest. It uses only the Node.js 20 standard library
and never accesses the network.

## Commands

```bash
npm test
npm run build
npm run bench
```

Direct CLI usage:

```bash
node bin/atlas-press.js build \
  --content content \
  --templates templates \
  --config atlas.config.json \
  --out dist \
  --cache .atlas-cache

node bin/atlas-press.js build --incremental
```

Run `node bin/atlas-press.js --help` for the complete option list.

## Repository layout

- `content/` — sample documentation corpus (Markdown + frontmatter)
- `templates/` — HTML templates with `{{placeholder}}` substitutions
- `atlas.config.json` — site-level configuration
- `bin/atlas-press.js` — CLI entry point
- `src/` — builder implementation
- `scripts/bench.js` — full and single-page incremental benchmark (prints JSON)
- `test/` — Node test runner suite (`node --test`)
- `docs/contract.md` — build, output, validation and incremental-build contract
- `docs/release-notes/`, `docs/feedback/` — notes collected from recent weekly releases
