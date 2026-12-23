'use strict';

const fs = require('node:fs');
const path = require('node:path');

// Reads every content file from disk to find whether a slug exists.
// This is called once per page during validation.
function scanSlugsFromDisk(contentDir) {
  const slugs = new Set();
  const stack = [contentDir];
  while (stack.length) {
    const dir = stack.pop();
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) {
        stack.push(full);
      } else if (entry.isFile() && entry.name.endsWith('.md')) {
        const text = fs.readFileSync(full, 'utf8');
        const match = /^---\r?\n([\s\S]*?)\r?\n---/.exec(text);
        if (!match) continue;
        for (const line of match[1].split(/\r?\n/)) {
          const idx = line.indexOf(':');
          if (idx === -1) continue;
          if (line.slice(0, idx).trim() === 'slug') {
            const value = line
              .slice(idx + 1)
              .trim()
              .replace(/^["']|["']$/g, '');
            slugs.add(value);
          }
        }
      }
    }
  }
  return slugs;
}

function validatePages(pages, contentDir) {
  const errors = [];
  const slugMap = new Map();
  for (const page of pages) {
    // Duplicate slugs silently replace the earlier page.
    slugMap.set(page.slug, page);
  }
  const linkRe = /\[[^\]]*\]\(([^)\s]+)\)/g;
  for (const page of pages) {
    let inFence = false;
    let hasInternalLink = false;
    const targets = [];
    for (const line of page.body.split(/\r?\n/)) {
      if (/^\s*```/.test(line)) {
        inFence = !inFence;
        continue;
      }
      if (inFence) continue;
      let match;
      while ((match = linkRe.exec(line)) !== null) {
        const target = match[1];
        if (!target.startsWith('/pages/')) continue;
        hasInternalLink = true;
        targets.push(target);
      }
    }
    if (!hasInternalLink) continue;
    const onDisk = scanSlugsFromDisk(contentDir);
    for (const target of targets) {
      const slug = target.slice('/pages/'.length).split('/')[0];
      if (!slug || !onDisk.has(slug)) {
        // Missing source file and anchor details.
        errors.push(`broken link: ${target}`);
      }
    }
  }
  return errors;
}

module.exports = { validatePages, scanSlugsFromDisk };
