# atlas-press build contract (v1)

This document is the authoritative contract for the static documentation build
pipeline. Implementations may change internals and cache layout, but must preserve
every externally observable rule below.

## 1. CLI

```text
node bin/atlas-press.js build [options]
```

Options and defaults:

| Option | Default | Meaning |
| --- | --- | --- |
| `--content <dir>` | `content` | Directory tree containing `.md` source pages |
| `--templates <dir>` | `templates` | Directory containing `layout.html`, `page.html`, `home.html` |
| `--config <file>` | `atlas.config.json` | Site configuration JSON |
| `--out <dir>` | `dist` | Output directory |
| `--cache <dir>` | `.atlas-cache` | Incremental build cache directory |
| `--incremental` | off | Reuse the cache when present; otherwise perform a full build |

Exit codes:

- `0` — build success
- `1` — validation/content error (the error lines describe the offending source file
  and target; see section 5)
- `2` — usage error (unknown option, missing required flag value)

The build must run fully offline, must not install packages, and must not depend on
anything outside the Node.js standard library and files in the repository.

## 2. Content and frontmatter

Each `.md` file under the content directory is one page. The relative path uses `/`
separators in messages and manifest entries (for example `guides/foo.md`). Files are
UTF-8. A page begins with a frontmatter block delimited by `---` lines:

```markdown
---
title: "Getting Started"
slug: "guides-getting-started"
section: "guides"
order: 10
updated: "2025-01-15"
description: "Short summary of the page"
tags: [install, basics]
---
# Body starts here
```

Required frontmatter fields:

- `title` — non-empty string
- `slug` — matching `^[a-z0-9][a-z0-9-]*$`; the page URL is `/pages/<slug>/`. Slugs must
  be unique across the entire content tree; two pages with the same slug are a
  duplicate permalink.
- `section` — non-empty string
- `order` — integer
- `updated` — `YYYY-MM-DD`
- `description` — string (may be empty)
- `tags` — inline list of strings (may be empty)

Values may be bare or wrapped in single/double quotes. Inline lists use `[...]` with
comma-separated items. A file without a frontmatter block or missing an invalid
required field fails the build with exit code `1`.

### Markdown subset

The renderer handles headings (`#` through `######`), paragraphs, unordered lists
(`- ` / `* `), fenced code blocks (```` ``` ````), inline code, inline links, bold
(`**text**`) and italics (`*text*`). All other text is treated as paragraph text.
HTML in source is escaped.

### Heading anchors

Headings outside fenced code blocks receive deterministic anchors:

1. Remove inline Markdown formatting from the heading text (`[label](url)` becomes
   `label`, `` `code` `` becomes `code`, `**`/`*`/`_` markers are removed).
2. Lowercase the text.
3. Replace every run of characters outside `[a-z0-9]` with a single `-`.
4. Trim leading and trailing `-`.
5. If the result is empty, use `section`.
6. The first occurrence uses the base anchor. Each later occurrence of the same base
   anchor on that page gets `-1`, `-2`, ... appended in order.

### Internal links

A Markdown link destination is an internal link when it starts with `/pages/` or `#`.
External destinations (`http://`, `https://`, `mailto:`) are ignored by validation.

Supported internal link forms:

- `/pages/<slug>/` — target page
- `/pages/<slug>/#<anchor>` — target page plus anchor
- `#<anchor>` — anchor on the same page

Trailing slashes are expected on `/pages/<slug>/`; a missing trailing slash is
normalized to the same page. A link to a page that does not exist is a broken link.
A link whose `#<anchor>` does not exist on the target page (or current page for
`#<anchor>`) is a broken anchor. Both are validation errors.

## 3. Output layout (`dist/`)

Given inputs and options, the output directory contains exactly these files:

- `index.html` — home page listing every section and page
- `pages/<slug>/index.html` — rendered page for each content page
- `nav.json` — navigation data
- `search-index.json` — search data
- `release-manifest.json` — release manifest v1

No stale files from previous builds may remain. All JSON is UTF-8 encoded and ends
with a trailing newline; formatting must be deterministic.

### 3.1 `nav.json`

```json
{
  "schema_version": 1,
  "sections": [
    {
      "name": "api",
      "pages": [
        {"slug": "api-00-overview", "title": "API 01: Overview", "url": "/pages/api-00-overview/", "order": 10}
      ]
    }
  ]
}
```

Sections are sorted ascending by `name` (code-point order). Pages inside a section
are sorted ascending by `order`, then ascending by `slug`.

### 3.2 `search-index.json`

```json
{
  "schema_version": 1,
  "documents": [
    {
      "slug": "api-00-overview",
      "url": "/pages/api-00-overview/",
      "title": "API 01: Overview",
      "section": "api",
      "tags": ["reference"],
      "tokens": ["api", "overview", "reference"]
    }
  ]
}
```

Documents are sorted ascending by `slug`. Tokens are lowercase ASCII alphanumeric
words (`[a-z0-9]+`, length at least `search_min_token_length` from config, default 2)
drawn from title, tags, and the plain-text body after stripping Markdown syntax and
link destinations. Tokens are unique and sorted ascending. `tags` keeps frontmatter
order.

### 3.3 `release-manifest.json` (v1)

The manifest must contain exactly these fields:

```json
{
  "schema_version": 1,
  "generated_at": "1970-01-01T00:00:00.000Z",
  "content_hash": "<64 hex chars>",
  "page_count": 480,
  "pages": [
    {
      "slug": "api-00-overview",
      "url": "/pages/api-00-overview/",
      "source": "api/api-00-overview.md",
      "title": "API 01: Overview",
      "content_hash": "<sha256 of source file bytes>",
      "output": "pages/api-00-overview/index.html",
      "output_hash": "<sha256 of output HTML bytes>"
    }
  ]
}
```

- `schema_version` is `1`.
- `generated_at` is deterministic. If the `SOURCE_DATE_EPOCH` environment variable is
  set to an integer number of seconds, use that instant formatted as ISO-8601 UTC
  (`toISOString()`); otherwise use the fixed epoch `1970-01-01T00:00:00.000Z`.
- `pages` is sorted ascending by `slug`.
- `content_hash` is `sha256` (lowercase hex) over the UTF-8 concatenation of
  `<source>\0<file-sha256>\n` for every content `.md` file, sorted ascending by
  `source`. `<source>` is the content-relative path using `/` separators.
- `page_count` equals `pages.length`.
- Per-page `content_hash` is the SHA-256 of the source file bytes.
- Per-page `output` is the output-relative path of the rendered page (`pages/<slug>/index.html`)
  and `output_hash` is the SHA-256 of those rendered HTML bytes.

### 3.4 Rendering templates

`templates/layout.html` placeholders: `{{title}}`, `{{description}}`, `{{site_title}}`,
`{{footer}}`, `{{content}}`.
`templates/page.html` placeholders: `{{slug}}`, `{{section}}`, `{{title}}`,
`{{updated}}`, `{{tags}}`, `{{body}}`.
`templates/home.html` placeholders: `{{site_title}}`, `{{description}}`, `{{sections}}`.

Placeholder substitution is single-pass; substituted values are not re-expanded.
Text values are HTML-escaped; rendered Markdown and composed section markup are not
escaped a second time.

## 4. Determinism

For a fixed set of inputs, two clean builds (fresh output and cache directories) must
produce exactly the same `dist/` file set and byte-identical file contents, regardless
of filesystem traversal order, concurrency, or wall-clock time.

## 5. Validation errors

A failed build must exit `1`, print one error line per problem to stderr, and must
not write or update `release-manifest.json` in the output directory. Each error line
must name the source file (content-relative path) and the target involved:

- Broken link: `<source>: broken-link: <target>`
- Broken anchor: `<source>: broken-anchor: <target>`
- Duplicate permalink: `<source>: duplicate-permalink: /pages/<slug>/ (already defined by <other-source>)`
- Invalid content/frontmatter: `<source>: invalid-content: <detail>`

`<target>` preserves the original link destination, including any `#anchor`.

## 6. Incremental builds

`--incremental` may reuse the cache directory to avoid re-parsing and re-rendering
unchanged pages. For the same inputs, an incremental build must produce a `dist/`
tree byte-identical to a clean build, including after:

- modifying a template file,
- modifying a config file,
- modifying frontmatter or body of a content page,
- adding a content page,
- deleting a content page (its old output file must be removed).

If the cache is missing, unreadable, or built for different input roots, the build
must fall back to a full build. A clean build must refresh the cache so a following
`--incremental` build can use it.
