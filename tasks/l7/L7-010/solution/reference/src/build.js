'use strict';

const fs = require('node:fs');
const path = require('node:path');
const { loadContent, normalizePage, sha256 } = require('./content');
const { loadTemplates, renderPage, renderHome } = require('./render');
const { buildSearchIndex, pageTokens } = require('./search');
const { buildManifest } = require('./manifest');
const { validatePages } = require('./validate');
const {
  CACHE_VERSION,
  loadCache,
  saveCache,
  hashTemplatesDir,
  hashFile,
  scanContentFiles,
} = require('./cache');

function writeJson(filePath, value) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  fs.writeFileSync(filePath, `${JSON.stringify(value)}\n`, 'utf8');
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
  const names = Array.from(sections.keys()).sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
  const list = names.map((name) => {
    const items = sections
      .get(name)
      .slice()
      .sort((a, b) => {
        if (a.order !== b.order) return a.order - b.order;
        return a.slug < b.slug ? -1 : a.slug > b.slug ? 1 : 0;
      });
    return { name, pages: items };
  });
  return { schema_version: 1, sections: list };
}

function toMeta(page) {
  return {
    slug: page.slug,
    source: page.source,
    title: page.title,
    section: page.section,
    order: page.order,
    updated: page.updated,
    description: page.description,
    tags: page.tags,
    content_hash: page.content_hash,
    anchors: page.anchors,
    links: page.links || [],
    tokens: page.tokens || [],
    output_hash: page.output_hash || '',
  };
}

function buildTokenTable(metas) {
  const set = new Set();
  for (const meta of metas) {
    for (const token of meta.tokens) set.add(token);
  }
  return Array.from(set).sort();
}

function cachePagesFromMetas(metas, table) {
  const index = new Map();
  for (let i = 0; i < table.length; i += 1) index.set(table[i], i);
  const pages = {};
  for (const meta of metas) {
    pages[meta.slug] = {
      slug: meta.slug,
      source: meta.source,
      title: meta.title,
      section: meta.section,
      order: meta.order,
      tags: meta.tags,
      content_hash: meta.content_hash,
      anchors: meta.anchors,
      links: meta.links,
      token_ids: meta.tokens.map((token) => index.get(token)),
      output_hash: meta.output_hash,
    };
  }
  return pages;
}

function loadSite(options) {
  const configRaw = fs.readFileSync(options.configPath, 'utf8');
  const config = JSON.parse(configRaw);
  const templates = loadTemplates(options.templatesDir);
  return {
    config,
    templates,
    templatesHash: hashTemplatesDir(options.templatesDir),
    configHash: hashFile(options.configPath),
  };
}

function printErrors(errors) {
  for (const err of errors) {
    process.stderr.write(`${err}\n`);
  }
}

function fullBuild(options) {
  const site = loadSite(options);
  let pages;
  try {
    pages = loadContent(options.contentDir);
  } catch (err) {
    process.stderr.write(`${err.message}\n`);
    return 1;
  }
  const errors = validatePages(pages);
  if (errors.length) {
    printErrors(errors);
    return 1;
  }
  const minLength = site.config.search_min_token_length || 2;
  const metas = pages.map((page) => ({
    ...page,
    tokens: pageTokens(page, minLength),
  }));
  const rendered = new Map();
  for (const page of metas) {
    const html = renderPage(page, site.config, site.templates);
    rendered.set(page.slug, html);
    page.output_hash = sha256(Buffer.from(html, 'utf8'));
  }
  fs.rmSync(options.outDir, { recursive: true, force: true });
  for (const page of metas) {
    writeHtml(
      path.join(options.outDir, 'pages', page.slug, 'index.html'),
      rendered.get(page.slug)
    );
  }
  writeHtml(path.join(options.outDir, 'index.html'), renderHome(metas, site.config, site.templates));
  writeJson(path.join(options.outDir, 'nav.json'), buildNav(metas));
  writeJson(
    path.join(options.outDir, 'search-index.json'),
    buildSearchIndex(metas, site.config)
  );
  const outputHashes = new Map();
  for (const page of metas) outputHashes.set(page.slug, page.output_hash);
  writeJson(
    path.join(options.outDir, 'release-manifest.json'),
    buildManifest(metas, outputHashes)
  );

  const contentState = scanContentFiles(options.contentDir);
  const tokenTable = buildTokenTable(metas);
  saveCache(options.cacheDir, {
    version: CACHE_VERSION,
    content_dir: options.contentDir,
    templates_hash: site.templatesHash,
    config_hash: site.configHash,
    files: contentState.files,
    token_table: tokenTable,
    pages: cachePagesFromMetas(metas, tokenTable),
  });
  return 0;
}

function pruneRemovedPages(outDir, previousSlugs, currentSlugs) {
  for (const slug of previousSlugs) {
    if (!currentSlugs.has(slug)) {
      fs.rmSync(path.join(outDir, 'pages', slug), { recursive: true, force: true });
    }
  }
}

function incrementalBuild(options) {
  const site = loadSite(options);
  const cache = loadCache(options.cacheDir);
  if (
    !cache ||
    cache.content_dir !== options.contentDir ||
    cache.templates_hash !== site.templatesHash ||
    cache.config_hash !== site.configHash
  ) {
    return fullBuild(options);
  }
  const contentState = scanContentFiles(options.contentDir);
  const prevFiles = cache.files;
  const tokenTable = cache.token_table || [];
  const pagesBySlug = new Map();
  const unchangedSources = new Set();

  for (const meta of Object.values(cache.pages)) {
    const rel = meta.source;
    const cur = contentState.files[rel];
    const prev = prevFiles[rel];
    if (!cur) continue; // page deleted
    if (prev && prev.mtimeMs === cur.mtimeMs && prev.size === cur.size) {
      const page = {
        ...meta,
        tokens: meta.token_ids.map((id) => tokenTable[id]),
      };
      pagesBySlug.set(page.slug, page);
      unchangedSources.add(rel);
    }
  }

  const minLength = site.config.search_min_token_length || 2;
  const changedPages = new Map();
  const errors = [];
  for (const rel of Object.keys(contentState.files)) {
    if (unchangedSources.has(rel)) continue;
    const fullPath = path.join(options.contentDir, rel);
    const text = fs.readFileSync(fullPath, 'utf8');
    let page;
    try {
      page = normalizePage(rel, text);
    } catch (err) {
      errors.push(`${rel}: invalid-content: ${err.message}`);
      continue;
    }
    page.tokens = pageTokens(page, minLength);
    pagesBySlug.set(page.slug, page);
    changedPages.set(page.slug, page);
  }
  if (errors.length) {
    printErrors(errors);
    return 1;
  }

  const pages = Array.from(pagesBySlug.values());
  const validationErrors = validatePages(pages);
  if (validationErrors.length) {
    printErrors(validationErrors);
    return 1;
  }

  for (const page of pages) {
    const outPath = path.join(options.outDir, 'pages', page.slug, 'index.html');
    const needsRender = changedPages.has(page.slug) || !fs.existsSync(outPath);
    if (!needsRender) continue;
    let renderSource = changedPages.get(page.slug) || page;
    if (!renderSource.body) {
      const text = fs.readFileSync(path.join(options.contentDir, renderSource.source), 'utf8');
      renderSource = { ...normalizePage(renderSource.source, text), tokens: renderSource.tokens };
    }
    const html = renderPage(renderSource, site.config, site.templates);
    writeHtml(outPath, html);
    page.output_hash = sha256(Buffer.from(html, 'utf8'));
  }

  const metas = pages.map((page) => toMeta(page));
  writeHtml(path.join(options.outDir, 'index.html'), renderHome(metas, site.config, site.templates));
  writeJson(path.join(options.outDir, 'nav.json'), buildNav(metas));
  writeJson(
    path.join(options.outDir, 'search-index.json'),
    buildSearchIndex(metas, site.config)
  );
  const outputHashes = new Map();
  for (const meta of metas) {
    if (!meta.output_hash) {
      const html = fs.readFileSync(
        path.join(options.outDir, 'pages', meta.slug, 'index.html'),
        'utf8'
      );
      meta.output_hash = sha256(Buffer.from(html, 'utf8'));
    }
    outputHashes.set(meta.slug, meta.output_hash);
  }
  writeJson(
    path.join(options.outDir, 'release-manifest.json'),
    buildManifest(metas, outputHashes)
  );
  const currentSlugs = new Set(metas.map((meta) => meta.slug));
  pruneRemovedPages(options.outDir, Object.keys(cache.pages), currentSlugs);

  const newTokenTable = buildTokenTable(metas);
  saveCache(options.cacheDir, {
    version: CACHE_VERSION,
    content_dir: options.contentDir,
    templates_hash: site.templatesHash,
    config_hash: site.configHash,
    files: contentState.files,
    token_table: newTokenTable,
    pages: cachePagesFromMetas(metas, newTokenTable),
  });
  return 0;
}

function build(options) {
  if (options.incremental) {
    return incrementalBuild(options);
  }
  return fullBuild(options);
}

module.exports = { build, fullBuild, incrementalBuild };
