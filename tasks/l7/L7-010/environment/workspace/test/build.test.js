'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawnSync } = require('node:child_process');

const ROOT = path.resolve(__dirname, '..');
const CLI = path.join(ROOT, 'bin', 'atlas-press.js');

function writeFile(filePath, contents) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  fs.writeFileSync(filePath, contents, 'utf8');
}

function makeFixture(tmp) {
  const content = path.join(tmp, 'content');
  writeFile(
    path.join(content, 'guides', 'alpha.md'),
    [
      '---',
      'title: "Alpha Guide"',
      'slug: "alpha-guide"',
      'section: "guides"',
      'order: 10',
      'updated: "2025-01-10"',
      'description: "Alpha summary"',
      'tags: [alpha, setup]',
      '---',
      '## Overview',
      '',
      'This is the alpha page with a [beta link](/pages/beta-guide/).',
      '',
    ].join('\n')
  );
  writeFile(
    path.join(content, 'guides', 'beta.md'),
    [
      '---',
      'title: "Beta Guide"',
      'slug: "beta-guide"',
      'section: "guides"',
      'order: 20',
      'updated: "2025-01-11"',
      'description: "Beta summary"',
      'tags: [beta]',
      '---',
      '## Examples',
      '',
      'Beta body text.',
      '',
    ].join('\n')
  );
}

test('build writes pages, navigation, search index and manifest', () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'atlas-test-'));
  try {
    makeFixture(tmp);
    const out = path.join(tmp, 'dist');
    const cache = path.join(tmp, 'cache');
    const proc = spawnSync(
      process.execPath,
      [
        CLI,
        'build',
        '--content', path.join(tmp, 'content'),
        '--templates', path.join(ROOT, 'templates'),
        '--config', path.join(ROOT, 'atlas.config.json'),
        '--out', out,
        '--cache', cache,
      ],
      { cwd: ROOT, encoding: 'utf8' }
    );
    assert.equal(proc.status, 0, proc.stderr);
    assert.ok(fs.existsSync(path.join(out, 'index.html')));
    assert.ok(fs.existsSync(path.join(out, 'pages', 'alpha-guide', 'index.html')));
    assert.ok(fs.existsSync(path.join(out, 'pages', 'beta-guide', 'index.html')));

    const nav = JSON.parse(fs.readFileSync(path.join(out, 'nav.json'), 'utf8'));
    assert.equal(nav.schema_version, 1);
    assert.equal(nav.sections.length, 1);
    assert.deepEqual(
      nav.sections[0].pages.map((p) => p.slug),
      ['alpha-guide', 'beta-guide']
    );

    const search = JSON.parse(fs.readFileSync(path.join(out, 'search-index.json'), 'utf8'));
    assert.equal(search.documents.length, 2);
    const alphaDoc = search.documents.find((d) => d.slug === 'alpha-guide');
    assert.ok(alphaDoc.tokens.includes('alpha'));
    assert.ok(alphaDoc.tokens.includes('overview'));

    const manifest = JSON.parse(
      fs.readFileSync(path.join(out, 'release-manifest.json'), 'utf8')
    );
    assert.equal(manifest.schema_version, 1);
    assert.equal(manifest.page_count, 2);
    assert.equal(manifest.pages.length, 2);
    assert.equal(manifest.generated_at.length > 0, true);
    for (const entry of manifest.pages) {
      assert.match(entry.content_hash, /^[0-9a-f]{64}$/);
      assert.match(entry.output_hash, /^[0-9a-f]{64}$/);
      assert.equal(entry.output, `pages/${entry.slug}/index.html`);
    }
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('build fails on invalid frontmatter', () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'atlas-test-'));
  try {
    const content = path.join(tmp, 'content');
    writeFile(path.join(content, 'broken.md'), '---\ntitle: "No slug"\n---\nBody\n');
    const proc = spawnSync(
      process.execPath,
      [
        CLI,
        'build',
        '--content', content,
        '--templates', path.join(ROOT, 'templates'),
        '--config', path.join(ROOT, 'atlas.config.json'),
        '--out', path.join(tmp, 'dist'),
        '--cache', path.join(tmp, 'cache'),
      ],
      { cwd: ROOT, encoding: 'utf8' }
    );
    assert.notEqual(proc.status, 0);
    assert.match(proc.stderr, /invalid-content/);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});
