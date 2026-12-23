'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const crypto = require('node:crypto');
const { spawnSync } = require('node:child_process');

const ROOT = path.resolve(__dirname, '..');
const CLI = path.join(ROOT, 'bin', 'atlas-press.js');

function writeFile(filePath, contents) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  fs.writeFileSync(filePath, contents, 'utf8');
}

function pageSource({ title, slug, section, order, body }) {
  return [
    '---',
    `title: "${title}"`,
    `slug: "${slug}"`,
    `section: "${section}"`,
    `order: ${order}`,
    'updated: "2025-02-01"',
    `description: "Description for ${title}"`,
    'tags: [alpha, test]',
    '---',
    body,
    '',
  ].join('\n');
}

function makeSite(tmp) {
  const content = path.join(tmp, 'content');
  writeFile(
    path.join(content, 'alpha.md'),
    pageSource({
      title: 'Alpha Page',
      slug: 'alpha-page',
      section: 'guides',
      order: 10,
      body: '## Overview\n\nSee [beta](/pages/beta-page/#examples) and [details](#details).\n\n### Details\n\nAlpha body.',
    })
  );
  writeFile(
    path.join(content, 'beta.md'),
    pageSource({
      title: 'Beta Page',
      slug: 'beta-page',
      section: 'guides',
      order: 20,
      body: '## Examples\n\nBeta examples.',
    })
  );
  writeFile(
    path.join(content, 'gamma.md'),
    pageSource({
      title: 'Gamma Page',
      slug: 'gamma-page',
      section: 'reference',
      order: 30,
      body: '## Notes\n\nGamma notes.',
    })
  );
  fs.cpSync(path.join(ROOT, 'templates'), path.join(tmp, 'templates'), { recursive: true });
  fs.copyFileSync(path.join(ROOT, 'atlas.config.json'), path.join(tmp, 'atlas.config.json'));
  return {
    content,
    templates: path.join(tmp, 'templates'),
    config: path.join(tmp, 'atlas.config.json'),
  };
}

function runBuild(site, out, cache, extra = []) {
  return spawnSync(
    process.execPath,
    [
      CLI,
      'build',
      '--content', site.content,
      '--templates', site.templates,
      '--config', site.config,
      '--out', out,
      '--cache', cache,
      ...extra,
    ],
    { cwd: ROOT, encoding: 'utf8' }
  );
}

function snapshotTree(root) {
  const entries = {};
  function visit(dir) {
    if (!fs.existsSync(dir)) return;
    const items = fs.readdirSync(dir, { withFileTypes: true });
    items.sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
    for (const item of items) {
      const full = path.join(dir, item.name);
      const rel = path.relative(root, full).split(path.sep).join('/');
      if (item.isDirectory()) visit(full);
      else if (item.isFile()) {
        entries[rel] = crypto.createHash('sha256').update(fs.readFileSync(full)).digest('hex');
      }
    }
  }
  visit(root);
  return entries;
}

test('two clean builds produce identical output and deterministic manifest', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'atlas-reg-'));
  try {
    const site = makeSite(tmp);
    const out1 = path.join(tmp, 'out1');
    const out2 = path.join(tmp, 'out2');
    assert.equal(runBuild(site, out1, path.join(tmp, 'cache1')).status, 0);
    await new Promise((resolve) => setTimeout(resolve, 30));
    assert.equal(runBuild(site, out2, path.join(tmp, 'cache2')).status, 0);
    assert.deepEqual(snapshotTree(out1), snapshotTree(out2));

    const manifest = JSON.parse(
      fs.readFileSync(path.join(out1, 'release-manifest.json'), 'utf8')
    );
    assert.equal(manifest.generated_at, '1970-01-01T00:00:00.000Z');
    assert.deepEqual(
      manifest.pages.map((p) => p.slug),
      ['alpha-page', 'beta-page', 'gamma-page']
    );

    const search = JSON.parse(
      fs.readFileSync(path.join(out1, 'search-index.json'), 'utf8')
    );
    assert.deepEqual(
      search.documents.map((d) => d.slug),
      ['alpha-page', 'beta-page', 'gamma-page']
    );
    for (const doc of search.documents) {
      assert.deepEqual(doc.tokens, doc.tokens.slice().sort());
    }
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('incremental builds match clean builds across all input changes', () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'atlas-reg-'));
  try {
    const site = makeSite(tmp);
    const out = path.join(tmp, 'out');
    const cache = path.join(tmp, 'cache');
    assert.equal(runBuild(site, out, cache).status, 0);

    function assertMatchesClean(tag) {
      const freshOut = path.join(tmp, `fresh-${tag}-out`);
      const freshCache = path.join(tmp, `fresh-${tag}-cache`);
      const proc = runBuild(site, freshOut, freshCache);
      assert.equal(proc.status, 0, proc.stderr);
      assert.deepEqual(snapshotTree(out), snapshotTree(freshOut));
    }

    // 1. Template change.
    const pageTemplate = path.join(site.templates, 'layout.html');
    fs.writeFileSync(
      pageTemplate,
      `${fs.readFileSync(pageTemplate, 'utf8')}\n<!-- template change -->\n`,
      'utf8'
    );
    let proc = runBuild(site, out, cache, ['--incremental']);
    assert.equal(proc.status, 0, proc.stderr);
    assertMatchesClean('template');

    // 2. Frontmatter change: title must propagate to nav, search and manifest.
    const alphaPath = path.join(site.content, 'alpha.md');
    fs.writeFileSync(
      alphaPath,
      fs.readFileSync(alphaPath, 'utf8').replace('title: "Alpha Page"', 'title: "Alpha Renamed"'),
      'utf8'
    );
    proc = runBuild(site, out, cache, ['--incremental']);
    assert.equal(proc.status, 0, proc.stderr);
    assertMatchesClean('frontmatter');
    const nav = JSON.parse(fs.readFileSync(path.join(out, 'nav.json'), 'utf8'));
    assert.ok(nav.sections.some((s) => s.pages.some((p) => p.title === 'Alpha Renamed')));

    // 3. Add a page.
    writeFile(
      path.join(site.content, 'delta.md'),
      pageSource({
        title: 'Delta Page',
        slug: 'delta-page',
        section: 'guides',
        order: 40,
        body: '## Overview\n\nDelta body.',
      })
    );
    proc = runBuild(site, out, cache, ['--incremental']);
    assert.equal(proc.status, 0, proc.stderr);
    assertMatchesClean('add');
    assert.ok(fs.existsSync(path.join(out, 'pages', 'delta-page', 'index.html')));

    // 4. Delete a leaf page: old output must disappear.
    fs.rmSync(path.join(site.content, 'gamma.md'));
    proc = runBuild(site, out, cache, ['--incremental']);
    assert.equal(proc.status, 0, proc.stderr);
    assertMatchesClean('delete');
    assert.equal(fs.existsSync(path.join(out, 'pages', 'gamma-page')), false);
    const manifest = JSON.parse(
      fs.readFileSync(path.join(out, 'release-manifest.json'), 'utf8')
    );
    assert.equal(manifest.page_count, 3);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('validation rejects broken links, broken anchors and duplicate permalinks', () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'atlas-reg-'));
  try {
    const templates = path.join(tmp, 'templates');
    fs.cpSync(path.join(ROOT, 'templates'), templates, { recursive: true });
    const config = path.join(tmp, 'atlas.config.json');
    fs.copyFileSync(path.join(ROOT, 'atlas.config.json'), config);

    function buildWithContent(name, files) {
      const content = path.join(tmp, name, 'content');
      for (const [rel, contents] of Object.entries(files)) {
        writeFile(path.join(content, rel), contents);
      }
      const site = { content, templates, config };
      const out = path.join(tmp, name, 'out');
      const cache = path.join(tmp, name, 'cache');
      return { proc: runBuild(site, out, cache), out, cache };
    }

    const badLink = buildWithContent('bad-link', {
      'broken.md': pageSource({
        title: 'Broken Link',
        slug: 'broken-link',
        section: 'guides',
        order: 10,
        body: '## Overview\n\nGo to [missing](/pages/missing-page/).',
      }),
    });
    assert.notEqual(badLink.proc.status, 0);
    assert.match(badLink.proc.stderr, /broken\.md/);
    assert.match(badLink.proc.stderr, /\/pages\/missing-page\//);

    const badAnchor = buildWithContent('bad-anchor', {
      'source.md': pageSource({
        title: 'Source',
        slug: 'source-page',
        section: 'guides',
        order: 10,
        body: '## Overview\n\nSee [target](/pages/target-page/#no-such-heading).',
      }),
      'target.md': pageSource({
        title: 'Target',
        slug: 'target-page',
        section: 'guides',
        order: 20,
        body: '## Examples\n\nTarget body.',
      }),
    });
    assert.notEqual(badAnchor.proc.status, 0);
    assert.match(badAnchor.proc.stderr, /source\.md/);
    assert.match(badAnchor.proc.stderr, /#no-such-heading/);

    const duplicate = buildWithContent('duplicate', {
      'first.md': pageSource({
        title: 'First',
        slug: 'same-slug',
        section: 'guides',
        order: 10,
        body: '## Overview\n\nFirst.',
      }),
      'second.md': pageSource({
        title: 'Second',
        slug: 'same-slug',
        section: 'guides',
        order: 20,
        body: '## Overview\n\nSecond.',
      }),
    });
    assert.notEqual(duplicate.proc.status, 0);
    assert.match(duplicate.proc.stderr, /second\.md/);
    assert.match(duplicate.proc.stderr, /\/pages\/same-slug\//);

    const valid = buildWithContent('valid', {
      'valid.md': pageSource({
        title: 'Valid',
        slug: 'valid-page',
        section: 'guides',
        order: 10,
        body: '## Overview\n\nSee [self](#overview).',
      }),
    });
    assert.equal(valid.proc.status, 0, valid.proc.stderr);
    assert.ok(fs.existsSync(path.join(valid.out, 'index.html')));
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});
