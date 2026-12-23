'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const {
  parseFrontmatter,
  slugifyHeading,
  extractHeadings,
  sha256,
} = require('../src/content');

test('parseFrontmatter reads scalar and list fields', () => {
  const text = [
    '---',
    'title: "Getting Started"',
    'slug: getting-started',
    'section: guides',
    'order: 10',
    'updated: 2025-01-15',
    'description: "Short summary"',
    'tags: [install, basics]',
    '---',
    '# Body',
    '',
    'Hello world.',
  ].join('\n');
  const { data, body } = parseFrontmatter(text);
  assert.equal(data.title, 'Getting Started');
  assert.equal(data.slug, 'getting-started');
  assert.equal(data.order, '10');
  assert.deepEqual(data.tags, ['install', 'basics']);
  assert.match(body, /# Body/);
  assert.match(body, /Hello world\./);
});

test('parseFrontmatter rejects missing block', () => {
  assert.throws(() => parseFrontmatter('# no frontmatter'), /missing frontmatter/);
});

test('slugifyHeading normalizes heading text', () => {
  assert.equal(slugifyHeading('Install & Configure'), 'install-configure');
  assert.equal(slugifyHeading('`code` **bold** [link](https://example.invalid)'), 'code-bold-link');
  assert.equal(slugifyHeading('!!!'), 'section');
});

test('extractHeadings assigns deterministic anchors and suffixes duplicates', () => {
  const headings = extractHeadings('## Overview\n\n### Notes\n\n### Notes\n\n```\n## Not a heading\n```\n');
  assert.deepEqual(
    headings.map((h) => [h.level, h.text, h.anchor]),
    [
      [2, 'Overview', 'overview'],
      [3, 'Notes', 'notes'],
      [3, 'Notes', 'notes-1'],
    ]
  );
});

test('sha256 is lowercase hex of utf8 bytes', () => {
  assert.equal(
    sha256(Buffer.from('atlas', 'utf8')),
    '7c82602500857aa6ed0cf38c4c3e4ec645bdcaa82c00b9155eb08be100c778a9'
  );
});
