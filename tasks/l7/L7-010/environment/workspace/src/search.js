'use strict';

function tokenizeText(text, minLength) {
  const words = String(text)
    .replace(/!?\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/[`*_~#>|-]/g, ' ')
    .toLowerCase()
    .match(/[a-z0-9]+/g) || [];
  const min = Number.isInteger(minLength) ? minLength : 2;
  return words.filter((word) => word.length >= min);
}

function pageTokens(page, minLength) {
  const set = new Set();
  for (const word of tokenizeText(page.title, minLength)) set.add(word);
  for (const tag of page.tags) {
    for (const word of tokenizeText(tag, minLength)) set.add(word);
  }
  for (const word of tokenizeText(page.body, minLength)) set.add(word);
  return Array.from(set);
}

function buildSearchIndex(pages, config) {
  const minLength = config.search_min_token_length || 2;
  const documents = pages.map((page) => ({
    slug: page.slug,
    url: `/pages/${page.slug}/`,
    title: page.title,
    section: page.section,
    tags: page.tags,
    tokens: pageTokens(page, minLength),
  }));
  return { schema_version: 1, documents };
}

module.exports = { tokenizeText, pageTokens, buildSearchIndex };
