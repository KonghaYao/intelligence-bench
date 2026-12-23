from __future__ import annotations

import hashlib
import html
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from typing import Any


class InvalidInput(Exception):
    """Raised when the source workspace has invalid input."""


LINK_RE = re.compile(r"\[([^\]]*)\]\(([^)]*)\)")
HEADING_RE = re.compile(r"^(#{1,3})[ \t]+(.*)$")
EXTERNAL_RE = re.compile(r"^https?://", re.IGNORECASE)
DISALLOWED_SLUG_RE = re.compile(r"[^\w-]")
DASH_RE = re.compile(r"-+")


@dataclass
class Document:
    module_name: str
    module_dir: str
    doc_id: str
    title: str
    order: int
    file: str
    content: str = ""
    blocks: list[Any] = field(default_factory=list)
    anchors: set[str] = field(default_factory=set)
    links: list[str] = field(default_factory=list)


@dataclass
class Example:
    module_name: str
    module_dir: str
    name: str
    file: str
    expect_exit: int


@dataclass
class Module:
    name: str
    dir_name: str
    directory: str
    docs: list[Document]
    examples: list[Example]


def _read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()
    except (OSError, UnicodeError) as exc:
        raise InvalidInput(f"cannot read {path}: {exc}") from None


def _read_json(path: str) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except json.JSONDecodeError as exc:
        raise InvalidInput(
            f"{path}: invalid JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}"
        ) from None
    except (OSError, UnicodeError) as exc:
        raise InvalidInput(f"cannot read {path}: {exc}") from None


def _require_nonempty_string(entry: dict[str, Any], key: str, context: str) -> str:
    value = entry.get(key)
    if not isinstance(value, str) or value == "":
        raise InvalidInput(f"{context}: {key} must be a non-empty string")
    return value


def _require_string(entry: dict[str, Any], key: str, context: str) -> str:
    value = entry.get(key)
    if not isinstance(value, str):
        raise InvalidInput(f"{context}: {key} must be a string")
    return value


def _require_int(entry: dict[str, Any], key: str, context: str) -> int:
    value = entry.get(key)
    if type(value) is not int:
        raise InvalidInput(f"{context}: {key} must be an integer")
    return value


def _load_modules(src: str) -> list[Module]:
    modules_root = os.path.join(src, "modules")
    if not os.path.isdir(modules_root):
        raise InvalidInput(f"modules directory not found: {modules_root}")

    try:
        directory_names = sorted(os.listdir(modules_root))
    except OSError as exc:
        raise InvalidInput(f"cannot list {modules_root}: {exc}") from None

    modules: list[Module] = []

    for dir_name in directory_names:
        module_dir = os.path.join(modules_root, dir_name)
        if not os.path.isdir(module_dir):
            continue

        manifest_path = os.path.join(module_dir, "module.json")
        if not os.path.isfile(manifest_path):
            continue

        data = _read_json(manifest_path)
        if not isinstance(data, dict):
            raise InvalidInput(f"{manifest_path}: root value must be an object")

        module_name = _require_nonempty_string(data, "module", manifest_path)
        docs_raw = data.get("docs")
        examples_raw = data.get("examples")

        if not isinstance(docs_raw, list):
            raise InvalidInput(f"{manifest_path}: docs must be an array")
        if not isinstance(examples_raw, list):
            raise InvalidInput(f"{manifest_path}: examples must be an array")

        docs: list[Document] = []
        for index, raw_doc in enumerate(docs_raw):
            context = f"{manifest_path}: docs[{index}]"
            if not isinstance(raw_doc, dict):
                raise InvalidInput(f"{context}: must be an object")

            doc_id = _require_nonempty_string(raw_doc, "id", context)
            title = _require_string(raw_doc, "title", context)
            order = _require_int(raw_doc, "order", context)
            file_name = _require_nonempty_string(raw_doc, "file", context)

            doc_path = os.path.join(module_dir, file_name)
            content = _read_text(doc_path)

            docs.append(
                Document(
                    module_name=module_name,
                    module_dir=module_dir,
                    doc_id=doc_id,
                    title=title,
                    order=order,
                    file=file_name,
                    content=content,
                )
            )

        examples: list[Example] = []
        for index, raw_example in enumerate(examples_raw):
            context = f"{manifest_path}: examples[{index}]"
            if not isinstance(raw_example, dict):
                raise InvalidInput(f"{context}: must be an object")

            name = _require_nonempty_string(raw_example, "name", context)
            file_name = _require_nonempty_string(raw_example, "file", context)
            expect_exit = _require_int(raw_example, "expect_exit", context)

            examples.append(
                Example(
                    module_name=module_name,
                    module_dir=module_dir,
                    name=name,
                    file=file_name,
                    expect_exit=expect_exit,
                )
            )

        modules.append(
            Module(
                name=module_name,
                dir_name=dir_name,
                directory=module_dir,
                docs=docs,
                examples=examples,
            )
        )

    return modules


def _plain_inline(text: str) -> str:
    return LINK_RE.sub(lambda match: match.group(1), text)


def _slugify(text: str) -> str:
    value = text.lower()
    value = DISALLOWED_SLUG_RE.sub("-", value)
    value = DASH_RE.sub("-", value)
    return value.strip("-")


def _unique_anchor(base: str, used: set[str]) -> str:
    if base not in used:
        used.add(base)
        return base

    suffix = 2
    while f"{base}-{suffix}" in used:
        suffix += 1

    candidate = f"{base}-{suffix}"
    used.add(candidate)
    return candidate


def _parse_markdown(content: str) -> list[Any]:
    blocks: list[Any] = []
    used_anchors: set[str] = set()
    paragraph_lines: list[str] = []
    list_items: list[str] = []
    code_lines: list[str] = []
    in_code = False

    def flush_paragraph() -> None:
        if paragraph_lines:
            blocks.append(("paragraph", "\n".join(paragraph_lines)))
            paragraph_lines.clear()

    def flush_list() -> None:
        if list_items:
            blocks.append(("list", list(list_items)))
            list_items.clear()

    for line in content.splitlines():
        if in_code:
            if line.startswith("```"):
                blocks.append(("code", "\n".join(code_lines)))
                code_lines.clear()
                in_code = False
            else:
                code_lines.append(line)
            continue

        if line.startswith("```"):
            flush_paragraph()
            flush_list()
            in_code = True
            code_lines.clear()
            continue

        heading_match = HEADING_RE.match(line)
        if heading_match is not None:
            flush_paragraph()
            flush_list()

            level = len(heading_match.group(1))
            inline_text = heading_match.group(2).strip()
            base_anchor = _slugify(_plain_inline(inline_text))
            anchor = _unique_anchor(base_anchor, used_anchors)
            blocks.append(("heading", level, anchor, inline_text))
            continue

        if line.startswith("- "):
            flush_paragraph()
            list_items.append(line[2:].strip())
            continue

        if line.strip() == "":
            flush_paragraph()
            flush_list()
            continue

        flush_list()
        paragraph_lines.append(line)

    if in_code:
        blocks.append(("code", "\n".join(code_lines)))
    else:
        flush_paragraph()
        flush_list()

    return blocks


def _extract_links(blocks: list[Any]) -> list[str]:
    links: list[str] = []

    for block in blocks:
        kind = block[0]
        texts: list[str]

        if kind == "heading":
            texts = [block[3]]
        elif kind == "paragraph":
            texts = [block[1]]
        elif kind == "list":
            texts = block[1]
        else:
            continue

        for text in texts:
            for match in LINK_RE.finditer(text):
                links.append(match.group(2).strip())

    return links


def _render_inline(text: str, example_paths: dict[str, str]) -> str:
    pieces: list[str] = []
    position = 0

    for match in LINK_RE.finditer(text):
        pieces.append(html.escape(text[position:match.start()], quote=True))

        label = match.group(1)
        target = match.group(2).strip()

        if EXTERNAL_RE.match(target):
            pieces.append(
                f'<a href="{html.escape(target, quote=True)}">'
                f'{html.escape(label, quote=True)}</a>'
            )
        elif target.startswith("example:"):
            example_name = target[len("example:"):]
            rendered_path = example_paths.get(example_name, target)
            pieces.append(html.escape(rendered_path, quote=True))
        else:
            doc_id, separator, anchor = target.partition("#")
            href = f"{doc_id}.html"
            if separator:
                href = f"{href}#{anchor}"
            pieces.append(
                f'<a href="{html.escape(href, quote=True)}">'
                f'{html.escape(label, quote=True)}</a>'
            )

        position = match.end()

    pieces.append(html.escape(text[position:], quote=True))
    return "".join(pieces)


def _render_blocks(blocks: list[Any], example_paths: dict[str, str]) -> str:
    rendered: list[str] = []

    for block in blocks:
        kind = block[0]

        if kind == "heading":
            level = block[1]
            anchor = block[2]
            inline_text = block[3]
            rendered.append(
                f'<h{level} id="{html.escape(anchor, quote=True)}">'
                f'{_render_inline(inline_text, example_paths)}</h{level}>'
            )
        elif kind == "paragraph":
            rendered.append(
                f"<p>{_render_inline(block[1], example_paths)}</p>"
            )
        elif kind == "list":
            item_lines = [
                f"<li>{_render_inline(item, example_paths)}</li>"
                for item in block[1]
            ]
            rendered.append("<ul>\n" + "\n".join(item_lines) + "\n</ul>")
        elif kind == "code":
            rendered.append(
                f"<pre><code>{html.escape(block[1], quote=True)}</code></pre>"
            )

    return "\n".join(rendered)


def _render_page(document: Document, example_paths: dict[str, str]) -> str:
    body = _render_blocks(document.blocks, example_paths)
    title = html.escape(document.title, quote=True)

    return (
        "<!DOCTYPE html>\n"
        "<html lang=\"zh-CN\">\n"
        "<head>\n"
        "<meta charset=\"utf-8\">\n"
        f"<title>{title}</title>\n"
        "</head>\n"
        "<body>\n"
        "<article>\n"
        f"{body}\n"
        "</article>\n"
        "</body>\n"
        "</html>\n"
    )


def _render_index(documents: list[Document]) -> str:
    items: list[str] = []

    for document in documents:
        href = f"{document.doc_id}.html"
        title = html.escape(document.title, quote=True)
        items.append(
            f'<li><a href="{html.escape(href, quote=True)}">{title}</a></li>'
        )

    if items:
        list_html = "<ul>\n" + "\n".join(items) + "\n</ul>"
    else:
        list_html = "<ul>\n</ul>"

    return (
        "<!DOCTYPE html>\n"
        "<html lang=\"zh-CN\">\n"
        "<head>\n"
        "<meta charset=\"utf-8\">\n"
        "<title>Documentation Index</title>\n"
        "</head>\n"
        "<body>\n"
        "<h1>Documentation Index</h1>\n"
        f"{list_html}\n"
        "</body>\n"
        "</html>\n"
    )


def _json_bytes(value: Any) -> bytes:
    encoded = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)
    return (encoded + "\n").encode("utf-8")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_bytes(path: str, data: bytes) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(data)


def build_project(src: str, out: str, report_path: str) -> int:
    modules = _load_modules(src)
    modules.sort(key=lambda module: (module.name, module.dir_name))

    documents: list[Document] = []
    examples: list[Example] = []

    for module in modules:
        module_documents = sorted(
            module.docs,
            key=lambda document: (document.order, document.doc_id),
        )
        documents.extend(module_documents)
        examples.extend(module.examples)

    for document in documents:
        blocks = _parse_markdown(document.content)
        document.blocks = blocks
        document.anchors = {
            block[2] for block in blocks if block[0] == "heading"
        }
        document.links = _extract_links(blocks)

    issues_set: set[tuple[str, str, str]] = set()

    def add_issue(code: str, subject: str, detail: str) -> None:
        issues_set.add((code, subject, detail))

    documents_by_id: dict[str, Document] = {}
    for document in documents:
        first = documents_by_id.get(document.doc_id)
        if first is not None:
            add_issue(
                "DUPLICATE_DOC",
                document.doc_id,
                (
                    f"duplicate declaration in module {document.module_name} "
                    f"file {document.file}; first declaration in module "
                    f"{first.module_name} file {first.file}"
                ),
            )
        else:
            documents_by_id[document.doc_id] = document

    declared_example_names = {example.name for example in examples}
    example_paths: dict[str, str] = {}
    for example in examples:
        if example.name not in example_paths:
            example_paths[example.name] = example.file

    links_checked = 0
    referenced_examples: set[str] = set()

    for document in documents:
        for target in document.links:
            if EXTERNAL_RE.match(target):
                continue

            links_checked += 1

            if target.startswith("example:"):
                example_name = target[len("example:"):]
                if example_name not in declared_example_names:
                    add_issue(
                        "UNKNOWN_EXAMPLE",
                        example_name,
                        f"referenced in document {document.doc_id} ({document.file})",
                    )
                else:
                    referenced_examples.add(example_name)
                continue

            target_doc_id, separator, anchor = target.partition("#")
            target_document = documents_by_id.get(target_doc_id)

            if target_document is None:
                add_issue(
                    "BROKEN_LINK",
                    target,
                    (
                        f"document {document.doc_id} ({document.file}): "
                        "target document does not exist"
                    ),
                )
            elif separator and anchor not in target_document.anchors:
                add_issue(
                    "BROKEN_LINK",
                    target,
                    (
                        f"document {document.doc_id} ({document.file}): "
                        "anchor does not exist"
                    ),
                )

    for example in examples:
        if example.name not in referenced_examples:
            add_issue(
                "UNREFERENCED_EXAMPLE",
                example.name,
                f"declared in module {example.module_name}: {example.file}",
            )

    examples_report: list[dict[str, Any]] = []

    for example in examples:
        example_path = os.path.join(example.module_dir, example.file)

        if not os.path.isfile(example_path):
            add_issue(
                "MISSING_EXAMPLE",
                example.name,
                f"file not found in module {example.module_name}: {example.file}",
            )
            examples_report.append(
                {
                    "name": example.name,
                    "status": "failed",
                    "exit_code": None,
                }
            )
            continue

        try:
            completed = subprocess.run(
                ["python3", example.file],
                cwd=example.module_dir,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            actual_exit = completed.returncode
        except OSError as exc:
            add_issue(
                "EXAMPLE_FAILED",
                example.name,
                f"could not execute {example.file}: {exc}",
            )
            examples_report.append(
                {
                    "name": example.name,
                    "status": "failed",
                    "exit_code": None,
                }
            )
            continue

        if actual_exit == example.expect_exit:
            status = "passed"
        else:
            status = "failed"
            add_issue(
                "EXAMPLE_FAILED",
                example.name,
                (
                    f"expected exit code {example.expect_exit}, "
                    f"got {actual_exit}"
                ),
            )

        examples_report.append(
            {
                "name": example.name,
                "status": status,
                "exit_code": actual_exit,
            }
        )

    sorted_issues = sorted(issues_set)
    issues_report = [
        {"code": code, "subject": subject, "detail": detail}
        for code, subject, detail in sorted_issues
    ]

    accepted = len(issues_report) == 0

    report_object = {
        "accepted": accepted,
        "pages": [document.doc_id for document in documents],
        "links_checked": links_checked,
        "examples": examples_report,
        "issues": issues_report,
        "summary": {
            "module_count": len(modules),
            "page_count": len(documents),
            "example_count": len(examples),
            "issue_count": len(issues_report),
        },
    }

    if not accepted:
        _write_bytes(report_path, _json_bytes(report_object))
        return 1

    os.makedirs(out, exist_ok=True)

    rendered_pages: list[tuple[Document, bytes]] = []
    for document in documents:
        page_bytes = _render_page(document, example_paths).encode("utf-8")
        rendered_pages.append((document, page_bytes))
        _write_bytes(os.path.join(out, f"{document.doc_id}.html"), page_bytes)

    index_bytes = _render_index(documents).encode("utf-8")
    _write_bytes(os.path.join(out, "index.html"), index_bytes)

    manifest_pages: list[dict[str, str]] = []
    for document, page_bytes in sorted(
        rendered_pages,
        key=lambda item: item[0].doc_id,
    ):
        manifest_pages.append(
            {
                "id": document.doc_id,
                "title": document.title,
                "path": f"{document.doc_id}.html",
                "sha256": _sha256(page_bytes),
            }
        )

    manifest_object = {
        "pages": manifest_pages,
        "index_sha256": _sha256(index_bytes),
    }

    _write_bytes(
        os.path.join(out, "manifest.json"),
        _json_bytes(manifest_object),
    )
    _write_bytes(report_path, _json_bytes(report_object))

    return 0
