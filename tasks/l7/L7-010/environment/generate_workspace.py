#!/usr/bin/env python3
"""Deterministically generate the 480-page sample content tree for atlas-press."""

from __future__ import annotations

import sys
from pathlib import Path

SECTIONS = [
    ("guides", "Guides"),
    ("tutorials", "Tutorials"),
    ("reference", "Reference"),
    ("api", "API"),
    ("operations", "Operations"),
    ("release", "Release"),
    ("security", "Security"),
    ("faq", "FAQ"),
]

TOPICS = [
    "overview",
    "install",
    "configure",
    "routing",
    "cache",
    "deploy",
    "monitor",
    "backup",
    "restore",
    "migrate",
    "auth",
    "tokens",
    "limits",
    "errors",
    "logging",
    "search",
    "links",
    "anchors",
    "layout",
    "templates",
]

TAG_POOL = [
    "core",
    "guide",
    "reference",
    "ops",
    "release",
    "editorial",
    "security",
    "example",
]

PARAGRAPHS = [
    "This section describes how the workflow behaves in the offline documentation environment and records the checks an owner should perform before publishing.",
    "Every change should be verified on an isolated copy first, because the production release manifest is used by downstream audit jobs to compare staging and live output.",
    "The pipeline reads Markdown sources, normalizes heading anchors, renders templates, builds the search index and emits a deterministic release manifest for the current corpus.",
    "When a page is renamed or removed, incoming references must be updated in the same change so that validation does not reject the next release window.",
    "Operators should keep the navigation ordering stable by setting the numeric order field explicitly rather than relying on file creation order or directory traversal.",
    "Search tokens are derived from the title, tags and plain body text, so repeated boilerplate increases index size without improving discoverability for readers.",
    "Incremental builds are intended to be a pure shortcut: for any input state, the resulting output tree must match a clean build byte for byte.",
    "The template layer substitutes placeholders in a single pass, which means values that contain braces are rendered literally and never expanded a second time.",
    "Link validation covers both page destinations and heading fragments, including same-page references that start with a hash character.",
    "The release window is short, so the build should do each piece of parsing and validation work once and reuse the result while rendering.",
    "Sample fixtures in this repository intentionally resemble a realistic quarterly handbook corpus; do not trim them to make a benchmark look faster.",
    "If a build fails validation, no manifest should be written, so downstream publishing jobs cannot mistake an aborted run for a successful release.",
]

LIST_ITEMS = [
    "Confirm the source path and slug pair is unique across the whole content tree.",
    "Check that modified templates are picked up by incremental builds as well as clean builds.",
    "Validate that deleted pages no longer appear anywhere in the output directory.",
    "Record the commands and timing numbers used to compare before and after behavior.",
    "Ensure headings stay short so generated anchors remain readable in support links.",
]


def doc_body(section: str, index: int, title: str, hub_slug: str, related_slug: str,
             section_label: str) -> str:
    link_parts = []
    if index > 0:
        link_parts.append(
            f"Start with the [section hub](/pages/{hub_slug}/#overview) before working through {title}."
        )
    else:
        link_parts.append(
            f"Start with the [related guide](/pages/{related_slug}/#examples) after reading {title}."
        )
    link_parts.append(
        f"See the [worked examples](/pages/{related_slug}/#examples) for a complete walkthrough, "
        "or jump to the [details](#details) on this page."
    )

    chunks = [
        "## Overview",
        "",
        f"{title} is part of the {section_label} collection in the Atlas platform handbook. "
        + PARAGRAPHS[index % len(PARAGRAPHS)],
        "",
        " ".join(link_parts),
        "",
        "## Usage",
        "",
        PARAGRAPHS[(index + 3) % len(PARAGRAPHS)],
        "",
        "### Details",
        "",
        PARAGRAPHS[(index + 5) % len(PARAGRAPHS)],
        "",
        " ".join(f"- {item}" for item in LIST_ITEMS),
        "",
        "## Examples",
        "",
        PARAGRAPHS[(index + 7) % len(PARAGRAPHS)],
        "",
        "```bash",
        "atlas-press build --incremental --out dist --cache .atlas-cache",
        "```",
        "",
        PARAGRAPHS[(index + 9) % len(PARAGRAPHS)],
        "",
        "## Notes",
        "",
    ]
    # Add enough deterministic paragraphs to keep the sample corpus realistic.
    for extra in range(65):
        chunks.append(PARAGRAPHS[(index + extra * 2) % len(PARAGRAPHS)])
        chunks.append("")
        if extra % 5 == 0:
            chunks.append(" ".join(f"- {item}" for item in LIST_ITEMS))
            chunks.append("")
    chunks.append(
        f"Document reference: {section}/{index + 1:02d} in the {section_label} handbook. "
        "Keep this page consistent with the published contract."
    )
    return "\n".join(chunks) + "\n"


def main() -> int:
    workspace = Path(sys.argv[1]).resolve()
    content = workspace / "content"

    slugs: list[str] = []
    meta: list[tuple[str, str, int, str]] = []
    for s_idx, (section, label) in enumerate(SECTIONS):
        for i in range(60):
            topic = TOPICS[i % len(TOPICS)]
            slug = f"{section}-{i:02d}-{topic}"
            title = f"{label} {i + 1:02d}: {topic.title()}"
            meta.append((section, slug, i, title))
            slugs.append(slug)

    for idx, (section, slug, i, title) in enumerate(meta):
        s_idx = next(k for k, pair in enumerate(SECTIONS) if pair[0] == section)
        hub_slug = slugs[s_idx * 60]
        section_label = dict(SECTIONS)[section]
        # Targets with incoming links are restricted to indices 1..40 inside each
        # section so that pages 41..59 remain leaf pages with no inbound links.
        target_local = 1 + ((i + 7) % 40)
        related_slug = slugs[s_idx * 60 + target_local]
        month = (i % 9) + 1
        day = (i % 27) + 1
        updated = f"2025-{month:02d}-{day:02d}"
        tags = [TAG_POOL[(i + idx) % len(TAG_POOL)], TAG_POOL[(i * 3 + 1) % len(TAG_POOL)]]
        if tags[0] == tags[1]:
            tags[1] = "example"
        fm = [
            "---",
            f'title: "{title}"',
            f'slug: "{slug}"',
            f'section: "{section}"',
            f'order: {(i + 1) * 10}',
            f'updated: "{updated}"',
            f'description: "{section_label} handbook entry about {title.split(": ")[-1].lower()} for Atlas platform operators."',
            f'tags: [{", ".join(tags)}]',
            "---",
        ]
        body = doc_body(section, i, title, hub_slug, related_slug, section_label)
        target = content / section / f"{slug}.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("\n".join(fm) + "\n" + body, encoding="utf-8")

    print(f"generated {len(meta)} content pages under {content}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
