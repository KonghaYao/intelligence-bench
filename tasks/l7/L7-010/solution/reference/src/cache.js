'use strict';

const fs = require('node:fs');
const path = require('node:path');
const v8 = require('node:v8');
const { sha256, walkMarkdownFiles } = require('./content');

const CACHE_VERSION = 2;

function cachePath(cacheDir) {
  return path.join(cacheDir, 'build-cache.json');
}

function loadCache(cacheDir) {
  try {
    const data = v8.deserialize(fs.readFileSync(cachePath(cacheDir)));
    if (data && data.version === CACHE_VERSION && data.files && data.pages) {
      return data;
    }
  } catch (err) {
    // Missing or unreadable cache falls back to a full build.
  }
  return null;
}

function saveCache(cacheDir, data) {
  fs.mkdirSync(cacheDir, { recursive: true });
  fs.writeFileSync(cachePath(cacheDir), v8.serialize(data));
}

function hashTemplatesDir(templatesDir) {
  const entries = [];
  function visit(dir) {
    const items = fs.readdirSync(dir, { withFileTypes: true });
    items.sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
    for (const entry of items) {
      const full = path.join(dir, entry.name);
      const rel = path.relative(templatesDir, full).split(path.sep).join('/');
      if (entry.isDirectory()) visit(full);
      else if (entry.isFile()) entries.push({ rel, full });
    }
  }
  visit(templatesDir);
  entries.sort((a, b) => (a.rel < b.rel ? -1 : a.rel > b.rel ? 1 : 0));
  let buffer = '';
  for (const entry of entries) {
    buffer += `${entry.rel}\0${sha256(fs.readFileSync(entry.full))}\n`;
  }
  return sha256(Buffer.from(buffer, 'utf8'));
}

function hashFile(filePath) {
  return sha256(fs.readFileSync(filePath));
}

function scanContentFiles(contentDir) {
  const files = {};
  const order = [];
  for (const full of walkMarkdownFiles(contentDir)) {
    const rel = path.relative(contentDir, full).split(path.sep).join('/');
    const stat = fs.statSync(full);
    files[rel] = { mtimeMs: stat.mtimeMs, size: stat.size };
    order.push(rel);
  }
  return { files, order };
}

module.exports = {
  CACHE_VERSION,
  cachePath,
  loadCache,
  saveCache,
  hashTemplatesDir,
  hashFile,
  scanContentFiles,
};
