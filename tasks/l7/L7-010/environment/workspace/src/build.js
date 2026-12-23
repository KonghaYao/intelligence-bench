'use strict';

const fs = require('node:fs');
const path = require('node:path');
const { loadContent } = require('./content');
const { loadTemplates, renderPage, renderHome } = require('./render');
const { buildSearchIndex } = require('./search');
const { buildManifest } = require('./manifest');
const { validatePages } = require('./validate');
const {
  readCache,
  writeCache,
  snapshotContent,
  detectChanges,
} = require('./cache');

function writeJson(filePath, value) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  fs.writeFileSync(filePath, `${JSON.stringify(value, null, 2)}\n`, 'utf8');
}

function writeHtml(filePath, html) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  fs.writeFileSync(filePath, html, 'utf8');
}

function buildNav(pages) {
  const sections = new Map();
  for (const page of pages) {
    if (!sections.has(page.section)) sections.set(page.section, []);
    sections.get(page.section).push({
      slug: page.slug,
      title: page.title,
      url: `/pages/${page.slug}/`,
      order: page.order,
    });
  }
  const list = [];
  for (const [name, items] of sections.entries()) {
    list.push({ name, pages: items });
  }
  return { schema_version: 1, sections: list };
}

function fullBuild(options) {
  const config = JSON.parse(fs.readFileSync(options.configPath, 'utf8'));
  const templates = loadTemplates(options.templatesDir);
  const pages = loadContent(options.contentDir);

  const errors = validatePages(pages, options.contentDir);
  if (errors.length) {
    for (const err of errors) {
      process.stderr.write(`${err}\n`);
    }
    return 1;
  }

  const renderedOutputs = new Map();
  for (const page of pages) {
    const html = renderPage(page, config, templates);
    renderedOutputs.set(page.slug, html);
    writeHtml(path.join(options.outDir, 'pages', page.slug, 'index.html'), html);
  }
  writeHtml(path.join(options.outDir, 'index.html'), renderHome(pages, config, templates));
  writeJson(path.join(options.outDir, 'nav.json'), buildNav(pages));
  writeJson(
    path.join(options.outDir, 'search-index.json'),
    buildSearchIndex(pages, config)
  );
  writeJson(
    path.join(options.outDir, 'release-manifest.json'),
    buildManifest(pages, renderedOutputs)
  );
  writeCache(options.cacheDir, snapshotContent(options.contentDir));
  return 0;
}

function incrementalBuild(options) {
  const cache = readCache(options.cacheDir);
  if (!cache) {
    return fullBuild(options);
  }
  const current = snapshotContent(options.contentDir);
  const changes = detectChanges(cache.files, current);
  const touched = changes.changed.concat(changes.added);
  if (touched.length === 0) {
    // Nothing to render: keeps previous dist untouched.
    return 0;
  }
  for (const rel of touched) {
    const full = path.join(options.contentDir, rel);
    const text = fs.readFileSync(full, 'utf8');
    const { normalizePage } = require('./content');
    let page;
    try {
      page = normalizePage(rel, text);
    } catch (err) {
      process.stderr.write(`${rel}: invalid-content: ${err.message}\n`);
      return 1;
    }
    const config = JSON.parse(fs.readFileSync(options.configPath, 'utf8'));
    const templates = loadTemplates(options.templatesDir);
    const html = renderPage(page, config, templates);
    writeHtml(path.join(options.outDir, 'pages', page.slug, 'index.html'), html);
  }
  writeCache(options.cacheDir, current);
  return 0;
}

function build(options) {
  if (options.incremental) {
    return incrementalBuild(options);
  }
  return fullBuild(options);
}

module.exports = { build, fullBuild, incrementalBuild };
