'use strict';

const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');

const SLUG_RE = /^[a-z0-9][a-z0-9-]*$/;
const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;

function sha256(data) {
  return crypto.createHash('sha256').update(data).digest('hex');
}

function parseValue(raw) {
  const value = raw.trim();
  if (value.startsWith('[') && value.endsWith(']')) {
    return value
      .slice(1, -1)
      .split(',')
      .map((item) => item.trim().replace(/^["']|["']$/g, ''))
      .filter((item) => item !== '');
  }
  if (
    (value.startsWith('"') && value.endsWith('"')) ||
    (value.startsWith("'") && value.endsWith("'"))
  ) {
    return value.slice(1, -1);
  }
  return value;
}

function parseFrontmatter(text) {
  const match = /^---\r?\n([\s\S]*?)\r?\n---\r?\n?([\s\S]*)$/.exec(text);
  if (!match) {
    throw new Error('missing frontmatter block');
  }
  const data = {};
  for (const rawLine of match[1].split(/\r?\n/)) {
    if (!rawLine.trim()) continue;
    const idx = rawLine.indexOf(':');
    if (idx === -1) {
      throw new Error(`invalid frontmatter line: ${rawLine}`);
    }
    const key = rawLine.slice(0, idx).trim();
    const value = rawLine.slice(idx + 1);
    data[key] = parseValue(value);
  }
  if (!Array.isArray(data.tags)) {
    data.tags = data.tags ? [String(data.tags)] : [];
  }
  return { data, body: match[2] };
}

function slugifyHeading(text) {
  const cleaned = String(text)
    .replace(/!?\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/[`*_~]/g, '')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '');
  return cleaned || 'section';
}

function extractHeadings(body) {
  const headings = [];
  const counts = new Map();
  let inFence = false;
  for (const line of String(body).split(/\r?\n/)) {
    if (/^\s*```/.test(line)) {
      inFence = !inFence;
      continue;
    }
    if (inFence) continue;
    const match = /^(#{1,6})\s+(.*?)\s*#*\s*$/.exec(line);
    if (!match) continue;
    const text = match[2].trim();
    const base = slugifyHeading(text);
    const seen = counts.get(base) || 0;
    counts.set(base, seen + 1);
    const anchor = seen === 0 ? base : `${base}-${seen}`;
    headings.push({ level: match[1].length, text, anchor });
  }
  return headings;
}

function extractLinks(body) {
  const links = [];
  let inFence = false;
  for (const line of String(body).split(/\r?\n/)) {
    if (/^\s*```/.test(line)) {
      inFence = !inFence;
      continue;
    }
    if (inFence) continue;
    const re = /\[[^\]]*\]\(([^)\s]+)\)/g;
    let match;
    while ((match = re.exec(line)) !== null) {
      links.push(match[1]);
    }
  }
  return links;
}

function normalizePage(relSource, text) {
  const { data, body } = parseFrontmatter(text);
  const requiredStrings = ['title', 'slug', 'section'];
  for (const key of requiredStrings) {
    if (typeof data[key] !== 'string' || data[key] === '') {
      throw new Error(`missing required field: ${key}`);
    }
  }
  if (typeof data.description !== 'string') {
    throw new Error('missing required field: description');
  }
  if (!SLUG_RE.test(data.slug)) {
    throw new Error(`invalid slug: ${data.slug}`);
  }
  if (!DATE_RE.test(String(data.updated || ''))) {
    throw new Error(`invalid updated date: ${data.updated}`);
  }
  const order = Number(data.order);
  if (!Number.isInteger(order)) {
    throw new Error(`invalid order: ${data.order}`);
  }
  const headings = extractHeadings(body);
  const anchors = {};
  for (const heading of headings) {
    anchors[heading.anchor] = true;
  }
  return {
    source: relSource,
    slug: data.slug,
    title: data.title,
    section: data.section,
    order,
    updated: data.updated,
    description: data.description,
    tags: data.tags,
    body,
    content_hash: sha256(Buffer.from(text, 'utf8')),
    headings,
    anchors,
    links: extractLinks(body),
  };
}

function walkMarkdownFiles(contentDir) {
  const files = [];
  function visit(dir) {
    const entries = fs.readdirSync(dir, { withFileTypes: true });
    entries.sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
    for (const entry of entries) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) {
        visit(full);
      } else if (entry.isFile() && entry.name.endsWith('.md')) {
        files.push(full);
      }
    }
  }
  visit(contentDir);
  return files;
}

function loadContent(contentDir) {
  const pages = [];
  for (const fullPath of walkMarkdownFiles(contentDir)) {
    const rel = path.relative(contentDir, fullPath).split(path.sep).join('/');
    const text = fs.readFileSync(fullPath, 'utf8');
    try {
      pages.push(normalizePage(rel, text));
    } catch (err) {
      const wrapped = new Error(`${rel}: invalid-content: ${err.message}`);
      wrapped.isContentError = true;
      throw wrapped;
    }
  }
  pages.sort((a, b) => (a.slug < b.slug ? -1 : a.slug > b.slug ? 1 : 0));
  return pages;
}

module.exports = {
  sha256,
  parseFrontmatter,
  slugifyHeading,
  extractHeadings,
  extractLinks,
  normalizePage,
  loadContent,
  walkMarkdownFiles,
};
