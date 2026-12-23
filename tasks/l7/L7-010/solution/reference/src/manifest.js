'use strict';

const { sha256 } = require('./content');

function deterministicTimestamp() {
  const raw = process.env.SOURCE_DATE_EPOCH;
  if (raw && /^\d+$/.test(String(raw).trim())) {
    return new Date(Number(String(raw).trim()) * 1000).toISOString();
  }
  return '1970-01-01T00:00:00.000Z';
}

function buildManifest(pages, outputHashes) {
  const sourceSorted = pages
    .slice()
    .sort((a, b) => (a.source < b.source ? -1 : a.source > b.source ? 1 : 0));
  let contentHashInput = '';
  for (const page of sourceSorted) {
    contentHashInput += `${page.source}\0${page.content_hash}\n`;
  }
  const sortedPages = pages
    .slice()
    .sort((a, b) => (a.slug < b.slug ? -1 : a.slug > b.slug ? 1 : 0));
  const manifestPages = sortedPages.map((page) => {
    const outputPath = `pages/${page.slug}/index.html`;
    let outputHash = page.output_hash || '';
    if (!outputHash) {
      const value = outputHashes.get(page.slug);
      if (typeof value === 'string' && /^[0-9a-f]{64}$/.test(value)) {
        outputHash = value;
      } else if (value && Buffer.isBuffer(value)) {
        outputHash = sha256(value);
      } else if (typeof value === 'string') {
        outputHash = sha256(Buffer.from(value, 'utf8'));
      }
    }
    return {
      slug: page.slug,
      url: `/pages/${page.slug}/`,
      source: page.source,
      title: page.title,
      content_hash: page.content_hash,
      output: outputPath,
      output_hash: outputHash,
    };
  });
  return {
    schema_version: 1,
    generated_at: deterministicTimestamp(),
    content_hash: sha256(Buffer.from(contentHashInput, 'utf8')),
    page_count: manifestPages.length,
    pages: manifestPages,
  };
}

module.exports = { buildManifest, deterministicTimestamp };
