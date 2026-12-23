'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const {
  escapeHtml,
  renderMarkdown,
  renderTemplate,
} = require('../src/render');

test('escapeHtml escapes markup characters', () => {
  assert.equal(escapeHtml('<a href="x">&</a>'), '&lt;a href=&quot;x&quot;&gt;&amp;&lt;/a&gt;');
});

test('renderMarkdown renders headings with anchors, lists and code blocks', () => {
  const html = renderMarkdown(
    '## Overview\n\nParagraph with `code` and [link](/pages/other/).\n\n- one\n- two\n\n```\nlet x = 1;\n```\n'
  );
  assert.match(html, /<h2 id="overview">Overview<\/h2>/);
  assert.match(html, /<code>code<\/code>/);
  assert.match(html, /<a href="\/pages\/other\/">link<\/a>/);
  assert.match(html, /<ul><li>one<\/li><li>two<\/li><\/ul>/);
  assert.match(html, /<pre><code>let x = 1;<\/code><\/pre>/);
});

test('renderTemplate substitutes placeholders without re-expanding values', () => {
  const out = renderTemplate('<p>{{title}} {{missing}}</p>', { title: '{{other}}' });
  assert.equal(out, '<p>{{other}} {{missing}}</p>');
});
