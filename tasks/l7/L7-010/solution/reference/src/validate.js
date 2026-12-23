'use strict';

const { extractLinks } = require('./content');

function validatePages(pages) {
  const errors = [];
  const slugMap = new Map();
  for (const page of pages) {
    if (slugMap.has(page.slug)) {
      const first = slugMap.get(page.slug);
      errors.push(
        `${page.source}: duplicate-permalink: /pages/${page.slug}/ (already defined by ${first.source})`
      );
      continue;
    }
    slugMap.set(page.slug, page);
  }
  for (const page of pages) {
    const links = Array.isArray(page.links) ? page.links : extractLinks(page.body);
    for (const target of links) {
      if (target.startsWith('#')) {
        const anchor = target.slice(1);
        if (!anchor || !page.anchors[anchor]) {
          errors.push(`${page.source}: broken-anchor: ${target}`);
        }
        continue;
      }
      if (!target.startsWith('/pages/')) continue;
      const rest = target.slice('/pages/'.length);
      const hashIdx = rest.indexOf('#');
      const pathPart = hashIdx === -1 ? rest : rest.slice(0, hashIdx);
      const anchor = hashIdx === -1 ? '' : rest.slice(hashIdx + 1);
      const segments = pathPart.split('/').filter(Boolean);
      const slug = segments.length === 1 ? segments[0] : '';
      const targetPage = slug ? slugMap.get(slug) : null;
      if (!targetPage) {
        errors.push(`${page.source}: broken-link: ${target}`);
      } else if (anchor && !targetPage.anchors[anchor]) {
        errors.push(`${page.source}: broken-anchor: ${target}`);
      }
    }
  }
  return errors;
}

module.exports = { validatePages };
