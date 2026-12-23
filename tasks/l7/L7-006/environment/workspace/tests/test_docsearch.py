"""Existing happy-path tests for docsearch."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from docsearch.index import build_index, search_index, stats  # noqa: E402


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "corpus" / "public").mkdir(parents=True)
    (repo / "corpus" / "public" / "handbook.md").write_text(
        "# Team Handbook\n\nAlpha beta gamma guidance for internal teams.\n",
        encoding="utf-8",
    )
    (repo / "acl.json").write_text(
        json.dumps(
            {
                "groups": {},
                "rules": [{"prefix": "public/", "allow": ["*"], "deny": []}],
                "default": "deny",
            }
        ),
        encoding="utf-8",
    )
    return repo


def test_build_search_and_stats(tmp_path: Path, monkeypatch) -> None:
    repo = _make_repo(tmp_path)
    monkeypatch.setenv("DOCSEARCH_LOG_DIR", str(tmp_path / "logs"))
    built = build_index(repo)
    assert built["documents"] == 1

    result = search_index(repo, "alpha gamma", user="anonymous", limit=5)
    assert result["total"] == 1
    assert result["results"][0]["path"] == "public/handbook.md"
    assert set(result["results"][0]) >= {"path", "title", "snippet", "score"}

    info = stats(repo)
    assert info["documents"] == 1
    assert info["terms"] >= 2
    assert sum(info["by_prefix"].values()) == info["documents"]


def test_build_is_deterministic(tmp_path: Path, monkeypatch) -> None:
    repo = _make_repo(tmp_path)
    monkeypatch.setenv("DOCSEARCH_LOG_DIR", str(tmp_path / "logs"))
    first = build_index(repo)
    second = build_index(repo)
    assert first["documents"] == second["documents"] == 1
    result = search_index(repo, "handbook", user="anonymous")
    assert result["total"] == 1
