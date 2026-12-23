'use strict';

const { sha256 } = require('./content');

function buildManifest(pages, renderedOutputs) {
  const sourceHashes = pages
    .slice()
    .sort((a, b) => (a.source < b.source ? -1 : a.source > b.source ? 1 : 0));
  let contentHashInput = '';
  for (const page of sourceHashes) {
    contentHashInput += `${page.source}\0${page.content_hash}\n`;
  }
  const manifestPages = pages.map((page) => {
    const outputPath = `pages/${page.slug}/index.html`;
    const html = renderedOutputs.get(page.slug) || '';
    return {
      slug: page.slug,
      url: `/pages/${page.slug}/`,
      source: page.source,
      title: page.title,
      content_hash: page.content_hash,
      output: outputPath,
      output_hash: sha256(Buffer.from(html, 'utf8')),
    };
  });
  return {
    schema_version: 1,
    generated_at: new Date().toISOString(),
    content_hash: sha256(Buffer.from(contentHashInput, 'utf8')),
    page_count: manifestPages.length,
    pages: manifestPages,
  };
}

module.exports = { buildManifest };
