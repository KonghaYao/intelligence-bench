"""SQLite index, search and stats (baseline implementation)."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from pathlib import Path

from .acl import is_visible, load_acl

TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]+")


def tokenize(text: str) -> list[str]:
    return TOKEN_RE.findall(text.lower())


def default_db(repo: str | Path) -> Path:
    return Path(repo) / "data" / "docsearch.db"


def _connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def build_index(
    repo: str | Path,
    corpus: str | Path | None = None,
    db: str | Path | None = None,
    acl: str | Path | None = None,
) -> dict:
    repo = Path(repo)
    corpus_dir = Path(corpus) if corpus else repo / "corpus"
    db_path = Path(db) if db else default_db(repo)
    acl_path = Path(acl) if acl else repo / "acl.json"
    load_acl(acl_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    conn = _connect(db_path)
    conn.executescript(
        """
        CREATE TABLE docs (
            id INTEGER PRIMARY KEY,
            path TEXT UNIQUE NOT NULL,
            title TEXT NOT NULL,
            body TEXT NOT NULL
        );
        CREATE TABLE postings (
            term TEXT NOT NULL,
            doc_id INTEGER NOT NULL
        );
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
        """
    )
    files = sorted(corpus_dir.rglob("*.md")) if corpus_dir.is_dir() else []
    doc_rows = []
    posting_rows = []
    for doc_id, path in enumerate(files, start=1):
        rel = path.relative_to(corpus_dir).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        title = lines[0].lstrip("# ").strip() if lines else rel
        for term in sorted(set(tokenize(text))):
            posting_rows.append((term, doc_id))
        doc_rows.append((doc_id, rel, title, text))
    conn.executemany("INSERT INTO docs(id,path,title,body) VALUES (?,?,?,?)", doc_rows)
    conn.executemany("INSERT INTO postings(term,doc_id) VALUES (?,?)", posting_rows)
    conn.executemany(
        "INSERT INTO meta(key,value) VALUES (?,?)",
        [("documents", str(len(doc_rows))), ("built_at", str(int(time.time())))],
    )
    # Fault injection used by CI crash-recovery tests.
    if os.environ.get("DOCSEARCH_CRASH_AT_COMMIT") == "1":
        os._exit(137)
    conn.commit()
    conn.close()
    return {"documents": len(doc_rows), "postings": len(posting_rows), "db": str(db_path)}


def _log_query(repo: Path, query: str, user: str) -> None:
    log_dir = Path(os.environ.get("DOCSEARCH_LOG_DIR", repo / "logs"))
    log_dir.mkdir(parents=True, exist_ok=True)
    record = {"event": "search", "user": user, "query": query, "ts": int(time.time())}
    with (log_dir / "query.log").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def _snippet(body: str, terms: list[str]) -> str:
    lower = body.lower()
    pos = -1
    for term in terms:
        pos = lower.find(term)
        if pos >= 0:
            break
    if pos < 0:
        return body[:160]
    start = max(0, pos - 60)
    return body[start : start + 160]


def search_index(
    repo: str | Path,
    query: str,
    user: str = "anonymous",
    limit: int = 10,
    db: str | Path | None = None,
    acl: str | Path | None = None,
) -> dict:
    repo = Path(repo)
    _log_query(repo, query, user)
    db_path = Path(db) if db else default_db(repo)
    acl_path = Path(acl) if acl else repo / "acl.json"
    acl_data = load_acl(acl_path)
    terms = tokenize(query)
    if not terms:
        return {"query": query, "user": user, "total": 0, "results": []}
    conn = _connect(db_path)
    rows = conn.execute("SELECT id,path,title,body FROM docs ORDER BY id").fetchall()
    conn.close()
    matches = []
    for row in rows:
        tokens = set(tokenize(row["title"] + " " + row["body"]))
        score = sum(1 for term in terms if term in tokens)
        if score == len(terms) and terms:
            matches.append(
                {
                    "path": row["path"],
                    "title": row["title"],
                    "snippet": _snippet(row["body"], terms),
                    "score": score,
                }
            )
    # Baseline truncates before applying visibility rules.
    limited = matches[: max(0, int(limit))]
    visible = [m for m in limited if is_visible(acl_data, user, m["path"])]
    return {"query": query, "user": user, "total": len(visible), "results": visible}


def stats(repo: str | Path, db: str | Path | None = None) -> dict:
    repo = Path(repo)
    db_path = Path(db) if db else default_db(repo)
    conn = _connect(db_path)
    documents = conn.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
    terms = conn.execute("SELECT COUNT(DISTINCT term) FROM postings").fetchone()[0]
    by_prefix: dict[str, int] = {}
    for row in conn.execute("SELECT path FROM docs"):
        prefix = row["path"].split("/", 1)[0]
        by_prefix[prefix] = by_prefix.get(prefix, 0) + 1
    conn.close()
    return {
        "documents": documents,
        "terms": terms,
        "postings": 0,
        "by_prefix": dict(sorted(by_prefix.items())),
    }
