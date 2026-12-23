'use strict';

const fs = require('node:fs');
const path = require('node:path');
const { extractHeadings, slugifyHeading } = require('./content');

function escapeHtml(value) {
  return String(value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function renderInline(text) {
  let out = escapeHtml(text);
  out = out.replace(/`([^`]+)`/g, (_, code) => `<code>${code}</code>`);
  out = out.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_, label, target) => {
    return `<a href="${target}">${label}</a>`;
  });
  out = out.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
  out = out.replace(/\*([^*]+)\*/g, '<em>$1</em>');
  return out;
}

function renderMarkdown(body, headings) {
  const headingList = headings || extractHeadings(body);
  const lines = String(body).split(/\r?\n/);
  const out = [];
  let paragraph = [];
  let listItems = [];
  let inFence = false;
  let fenceLines = [];
  let headingIndex = 0;

  function flushParagraph() {
    if (paragraph.length) {
      out.push(`<p>${renderInline(paragraph.join(' '))}</p>`);
      paragraph = [];
    }
  }

  function flushList() {
    if (listItems.length) {
      out.push(`<ul>${listItems.map((item) => `<li>${renderInline(item)}</li>`).join('')}</ul>`);
      listItems = [];
    }
  }

  for (const line of lines) {
    if (/^\s*```/.test(line)) {
      if (inFence) {
        out.push(`<pre><code>${escapeHtml(fenceLines.join('\n'))}</code></pre>`);
        fenceLines = [];
        inFence = false;
      } else {
        flushParagraph();
        flushList();
        inFence = true;
      }
      continue;
    }
    if (inFence) {
      fenceLines.push(line);
      continue;
    }
    const headingMatch = /^(#{1,6})\s+(.*?)\s*#*\s*$/.exec(line);
    if (headingMatch) {
      flushParagraph();
      flushList();
      const level = headingMatch[1].length;
      const heading = headingList[headingIndex] || { anchor: slugifyHeading(headingMatch[2]) };
      headingIndex += 1;
      const id = heading.anchor;
      out.push(`<h${level} id="${escapeHtml(id)}">${renderInline(headingMatch[2])}</h${level}>`);
      continue;
    }
    const listMatch = /^\s*[-*]\s+(.*)$/.exec(line);
    if (listMatch) {
      flushParagraph();
      listItems.push(listMatch[1]);
      continue;
    }
    if (!line.trim()) {
      flushParagraph();
      flushList();
      continue;
    }
    flushList();
    paragraph.push(line.trim());
  }
  if (inFence) {
    out.push(`<pre><code>${escapeHtml(fenceLines.join('\n'))}</code></pre>`);
  }
  flushParagraph();
  flushList();
  return out.join('\n');
}

function renderTemplate(template, values) {
  return template.replace(/\{\{(\w+)\}\}/g, (match, key) => {
    if (Object.prototype.hasOwnProperty.call(values, key)) {
      return String(values[key]);
    }
    return match;
  });
}

function loadTemplates(templatesDir) {
  const names = ['layout', 'page', 'home'];
  const templates = {};
  for (const name of names) {
    templates[name] = fs.readFileSync(path.join(templatesDir, `${name}.html`), 'utf8');
  }
  return templates;
}

function renderPage(page, config, templates) {
  const bodyHtml = renderMarkdown(page.body, page.headings);
  const tags = page.tags.map((tag) => escapeHtml(tag)).join(', ');
  const inner = renderTemplate(templates.page, {
    slug: escapeHtml(page.slug),
    section: escapeHtml(page.section),
    title: escapeHtml(page.title),
    updated: escapeHtml(page.updated),
    tags,
    body: bodyHtml,
  });
  return renderTemplate(templates.layout, {
    title: escapeHtml(page.title),
    description: escapeHtml(page.description),
    site_title: escapeHtml(config.site_title),
    footer: escapeHtml(config.footer || ''),
    content: inner,
  });
}

function renderHome(pages, config, templates) {
  const bySection = new Map();
  for (const page of pages) {
    if (!bySection.has(page.section)) bySection.set(page.section, []);
    bySection.get(page.section).push(page);
  }
  const sectionNames = Array.from(bySection.keys()).sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
  const sectionHtml = sectionNames
    .map((name) => {
      const items = bySection
        .get(name)
        .slice()
        .sort((a, b) => {
          if (a.order !== b.order) return a.order - b.order;
          return a.slug < b.slug ? -1 : a.slug > b.slug ? 1 : 0;
        })
        .map(
          (page) =>
            `<li><a href="/pages/${escapeHtml(page.slug)}/">${escapeHtml(page.title)}</a></li>`
        )
        .join('');
      return `<section data-section="${escapeHtml(name)}"><h2>${escapeHtml(name)}</h2><ul>${items}</ul></section>`;
    })
    .join('');
  const inner = renderTemplate(templates.home, {
    site_title: escapeHtml(config.site_title),
    description: escapeHtml(config.description || ''),
    sections: sectionHtml,
  });
  return renderTemplate(templates.layout, {
    title: 'Home',
    description: escapeHtml(config.description || ''),
    site_title: escapeHtml(config.site_title),
    footer: escapeHtml(config.footer || ''),
    content: inner,
  });
}

module.exports = {
  escapeHtml,
  renderInline,
  renderMarkdown,
  renderTemplate,
  loadTemplates,
  renderPage,
  renderHome,
};
