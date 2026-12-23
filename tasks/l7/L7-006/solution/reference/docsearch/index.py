"""SQLite inverted index, search and stats (reference implementation)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from collections import Counter
from pathlib import Path

from .acl import is_visible, load_acl

ASCII_RE = re.compile(r"[a-z0-9_]+")
CJK_RE = re.compile(r"[\u4e00-\u9fff]+")


def tokenize(text: str) -> list[str]:
    """English words + CJK unigrams and bigrams, deduplicated in order."""
    lowered = text.lower()
    terms: list[str] = []
    seen: set[str] = set()

    def add(term: str) -> None:
        if term and term not in seen:
            seen.add(term)
            terms.append(term)

    for match in ASCII_RE.finditer(lowered):
        add(match.group(0))
    for match in CJK_RE.finditer(lowered):
        run = match.group(0)
        if len(run) == 1:
            add(run)
        else:
            for i in range(len(run) - 1):
                add(run[i : i + 2])
    return terms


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
    tmp_path = db_path.with_name(db_path.name + ".tmp")
    for stale in (tmp_path, tmp_path.with_name(tmp_path.name + "-journal")):
        try:
            stale.unlink()
        except FileNotFoundError:
            pass
    conn = _connect(tmp_path)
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
            doc_id INTEGER NOT NULL,
            tf INTEGER NOT NULL,
            PRIMARY KEY (term, doc_id)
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
        doc_rows.append((doc_id, rel, title, text))
        counts = Counter(tokenize(title + " " + text))
        for term, tf in sorted(counts.items()):
            posting_rows.append((term, doc_id, tf))
    conn.executemany("INSERT INTO docs(id,path,title,body) VALUES (?,?,?,?)", doc_rows)
    conn.executemany("INSERT INTO postings(term,doc_id,tf) VALUES (?,?,?)", posting_rows)
    conn.executemany(
        "INSERT INTO meta(key,value) VALUES (?,?)",
        [
            ("documents", str(len(doc_rows))),
            ("postings", str(len(posting_rows))),
            ("built_at", str(int(time.time()))),
        ],
    )
    conn.commit()
    conn.close()
    # Fault-injection checkpoint: terminate before the atomic switch. The old
    # index stays intact because the new one lives in a separate temp file.
    if os.environ.get("DOCSEARCH_CRASH_AT_COMMIT") == "1":
        os._exit(137)
    os.replace(tmp_path, db_path)
    return {"documents": len(doc_rows), "postings": len(posting_rows), "db": str(db_path)}


def _log_metric(
    repo: Path,
    event: str,
    user: str,
    query: str,
    result_count: int,
    elapsed_ms: float,
    error_type: str | None = None,
) -> None:
    log_dir = Path(os.environ.get("DOCSEARCH_LOG_DIR", repo / "logs"))
    log_dir.mkdir(parents=True, exist_ok=True)
    record = {
        "event": event,
        "user": user,
        "query_sha256": hashlib.sha256(query.encode("utf-8")).hexdigest()[:16],
        "query_len": len(query),
        "result_count": result_count,
        "elapsed_ms": round(elapsed_ms, 3),
        "ts": int(time.time()),
    }
    if error_type:
        record["error_type"] = error_type
    with (log_dir / "query_metrics.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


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
    started = time.perf_counter()
    repo = Path(repo)
    try:
        db_path = Path(db) if db else default_db(repo)
        acl_path = Path(acl) if acl else repo / "acl.json"
        acl_data = load_acl(acl_path)
        terms = tokenize(query)
        if not terms:
            _log_metric(repo, "search", user, query, 0, (time.perf_counter() - started) * 1000.0)
            return {"query": query, "user": user, "total": 0, "results": []}
        conn = _connect(db_path)
        placeholders = ",".join("?" for _ in terms)
        posting_rows = conn.execute(
            f"SELECT term, doc_id, tf FROM postings WHERE term IN ({placeholders})",
            terms,
        ).fetchall()
        counts: dict[int, int] = {}
        scores: dict[int, int] = {}
        for row in posting_rows:
            doc_id = int(row["doc_id"])
            counts[doc_id] = counts.get(doc_id, 0) + 1
            scores[doc_id] = scores.get(doc_id, 0) + int(row["tf"])
        matched_ids = [doc_id for doc_id, count in counts.items() if count == len(terms)]

        def fetch_docs(ids, columns):
            fetched = []
            for start in range(0, len(ids), 400):
                chunk = ids[start : start + 400]
                chunk_ph = ",".join("?" for _ in chunk)
                fetched.extend(
                    conn.execute(
                        f"SELECT {columns} FROM docs WHERE id IN ({chunk_ph})",
                        chunk,
                    ).fetchall()
                )
            return fetched

        meta_rows = fetch_docs(matched_ids, "id, path, title") if matched_ids else []
        visible = []
        for row in meta_rows:
            if not is_visible(acl_data, user, row["path"]):
                continue
            visible.append(
                {
                    "id": int(row["id"]),
                    "path": row["path"],
                    "title": row["title"],
                    "score": int(scores.get(int(row["id"]), 0)),
                }
            )
        visible.sort(key=lambda item: (-item["score"], item["path"]))
        total = len(visible)
        top = visible[: max(0, int(limit))]
        body_by_id = {}
        if top:
            for row in fetch_docs([item["id"] for item in top], "id, body"):
                body_by_id[int(row["id"])] = row["body"]
        conn.close()
        results = [
            {
                "path": item["path"],
                "title": item["title"],
                "snippet": _snippet(body_by_id.get(item["id"], ""), terms),
                "score": item["score"],
            }
            for item in top
        ]
        _log_metric(repo, "search", user, query, total, (time.perf_counter() - started) * 1000.0)
        return {"query": query, "user": user, "total": total, "results": results}
    except Exception as exc:
        _log_metric(
            repo,
            "search_error",
            user,
            query,
            0,
            (time.perf_counter() - started) * 1000.0,
            error_type=type(exc).__name__,
        )
        raise


def stats(repo: str | Path, db: str | Path | None = None) -> dict:
    repo = Path(repo)
    db_path = Path(db) if db else default_db(repo)
    conn = _connect(db_path)
    documents = conn.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
    terms = conn.execute("SELECT COUNT(DISTINCT term) FROM postings").fetchone()[0]
    postings = conn.execute("SELECT COUNT(*) FROM postings").fetchone()[0]
    by_prefix: dict[str, int] = {}
    for row in conn.execute("SELECT path FROM docs"):
        prefix = row["path"].split("/", 1)[0]
        by_prefix[prefix] = by_prefix.get(prefix, 0) + 1
    conn.close()
    return {
        "documents": documents,
        "terms": terms,
        "postings": postings,
        "by_prefix": dict(sorted(by_prefix.items())),
    }
