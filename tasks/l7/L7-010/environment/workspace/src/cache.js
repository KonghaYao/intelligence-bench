'use strict';

const fs = require('node:fs');
const path = require('node:path');
const { walkMarkdownFiles, normalizePage } = require('./content');

const CACHE_VERSION = 1;

function cachePath(cacheDir) {
  return path.join(cacheDir, 'build-cache.json');
}

function readCache(cacheDir) {
  try {
    const data = JSON.parse(fs.readFileSync(cachePath(cacheDir), 'utf8'));
    if (data && data.version === CACHE_VERSION && data.files) {
      return data;
    }
  } catch (err) {
    // Missing or unreadable cache falls back to a full build.
  }
  return null;
}

function writeCache(cacheDir, files) {
  fs.mkdirSync(cacheDir, { recursive: true });
  fs.writeFileSync(
    cachePath(cacheDir),
    `${JSON.stringify({ version: CACHE_VERSION, files }, null, 2)}\n`,
    'utf8'
  );
}

// Snapshot only content markdown files: templates and config are not tracked.
function snapshotContent(contentDir) {
  const files = {};
  for (const full of walkMarkdownFiles(contentDir)) {
    const rel = path.relative(contentDir, full).split(path.sep).join('/');
    const stat = fs.statSync(full);
    files[rel] = { mtimeMs: stat.mtimeMs, size: stat.size };
  }
  return files;
}

function detectChanges(previous, current) {
  const changed = [];
  const added = [];
  const removed = [];
  for (const rel of Object.keys(current)) {
    if (!previous[rel]) {
      added.push(rel);
    } else if (
      previous[rel].mtimeMs !== current[rel].mtimeMs ||
      previous[rel].size !== current[rel].size
    ) {
      changed.push(rel);
    }
  }
  for (const rel of Object.keys(previous)) {
    if (!current[rel]) removed.push(rel);
  }
  return { changed, added, removed };
}

module.exports = {
  CACHE_VERSION,
  cachePath,
  readCache,
  writeCache,
  snapshotContent,
  detectChanges,
  normalizePage,
};
