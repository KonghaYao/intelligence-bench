"""Regression tests for ACL, freshness, bilingual recall, atomic builds and logging."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from docsearch.index import build_index, search_index  # noqa: E402


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _acl() -> dict:
    return {
        "groups": {
            "eng": {"members": ["bob", "dave"], "includes": []},
            "eng-leads": {"members": ["alice"], "includes": ["eng"]},
            "ops": {"members": ["carol"], "includes": []},
            "contractors": {"members": ["dave"], "includes": []},
        },
        "rules": [
            {"prefix": "public/", "allow": ["*"], "deny": []},
            {"prefix": "public2/", "allow": ["ops"], "deny": []},
            {"prefix": "eng/", "allow": ["eng"], "deny": ["contractors"]},
            {"prefix": "eng/restricted/", "allow": ["eng-leads"], "deny": []},
            {"prefix": "ops/", "allow": ["ops"], "deny": []},
            {"prefix": "secret/", "allow": [], "deny": ["*"]},
        ],
        "default": "deny",
    }


def _make_acl_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    token = "zqregaclsentinel"
    docs = {
        "public/a.md": f"# Public\n\n{token} public doc\n",
        "public2/b.md": f"# Public2\n\n{token} ops path\n",
        "eng/c.md": f"# Eng\n\n{token} eng doc\n",
        "eng/restricted/d.md": f"# Restricted\n\n{token} leads only\n",
        "ops/e.md": f"# Ops\n\n{token} ops doc\n",
        "secret/f.md": f"# Secret\n\n{token} secret doc\n",
    }
    for rel, text in docs.items():
        _write(repo / "corpus" / rel, text)
    (repo / "acl.json").write_text(json.dumps(_acl()), encoding="utf-8")
    return repo


def test_acl_deny_inheritance_and_prefix_boundaries(tmp_path: Path, monkeypatch) -> None:
    repo = _make_acl_repo(tmp_path)
    monkeypatch.setenv("DOCSEARCH_LOG_DIR", str(tmp_path / "logs"))
    build_index(repo)
    token = "zqregaclsentinel"

    alice = search_index(repo, token, user="alice", limit=2)
    alice_paths = {item["path"] for item in alice["results"]}
    assert alice["total"] == 3
    assert alice_paths <= {"public/a.md", "eng/c.md", "eng/restricted/d.md"}
    assert "public2/b.md" not in alice_paths
    assert "secret/f.md" not in alice_paths

    dave = search_index(repo, token, user="dave", limit=10)
    assert [item["path"] for item in dave["results"]] == ["public/a.md"]
    assert dave["total"] == 1

    bob = search_index(repo, token, user="bob", limit=10)
    assert {item["path"] for item in bob["results"]} == {"public/a.md", "eng/c.md"}

    carol = search_index(repo, token, user="carol", limit=10)
    assert {item["path"] for item in carol["results"]} == {"public/a.md", "public2/b.md", "ops/e.md"}


def test_freshness_delete_and_update_after_rebuild(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    monkeypatch.setenv("DOCSEARCH_LOG_DIR", str(tmp_path / "logs"))
    _write(repo / "corpus" / "public" / "keep.md", "# Keep\n\nfreshkeepversionone unique\n")
    _write(repo / "corpus" / "public" / "drop.md", "# Drop\n\nfreshdropunique gone later\n")
    (repo / "acl.json").write_text(json.dumps(_acl()), encoding="utf-8")
    build_index(repo)
    assert search_index(repo, "freshdropunique", user="alice")["total"] == 1
    assert search_index(repo, "freshkeepversionone", user="alice")["total"] == 1

    (repo / "corpus" / "public" / "drop.md").unlink()
    _write(repo / "corpus" / "public" / "keep.md", "# Keep\n\nfreshkeepversiontwo unique\n")
    build_index(repo)

    assert search_index(repo, "freshdropunique", user="alice")["total"] == 0
    assert search_index(repo, "freshkeepversionone", user="alice")["total"] == 0
    fresh = search_index(repo, "freshkeepversiontwo", user="alice")
    assert fresh["total"] == 1
    assert fresh["results"][0]["path"] == "public/keep.md"


def test_chinese_and_mixed_recall(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    monkeypatch.setenv("DOCSEARCH_LOG_DIR", str(tmp_path / "logs"))
    _write(
        repo / "corpus" / "public" / "cjk.md",
        "# 权限隔离\n\n权限隔离策略支持中英文混合检索 isolation guidance。\n",
    )
    (repo / "acl.json").write_text(json.dumps(_acl()), encoding="utf-8")
    build_index(repo)
    single = search_index(repo, "权限隔离", user="alice")
    assert single["total"] == 1
    assert single["results"][0]["path"] == "public/cjk.md"
    mixed = search_index(repo, "权限隔离 isolation", user="alice")
    assert mixed["total"] == 1
    missing = search_index(repo, "权限隔离 zzznotthere", user="alice")
    assert missing["total"] == 0


def test_crash_safe_build_keeps_previous_index(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    monkeypatch.setenv("DOCSEARCH_LOG_DIR", str(tmp_path / "logs"))
    _write(repo / "corpus" / "public" / "old.md", "# Old\n\nstableoldtoken here\n")
    (repo / "acl.json").write_text(json.dumps(_acl()), encoding="utf-8")
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    first = subprocess.run(
        [sys.executable, "-m", "docsearch", "build"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert first.returncode == 0, first.stderr
    _write(repo / "corpus" / "public" / "new.md", "# New\n\nnewcrashtoken here\n")
    env["DOCSEARCH_CRASH_AT_COMMIT"] = "1"
    crashed = subprocess.run(
        [sys.executable, "-m", "docsearch", "build"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert crashed.returncode != 0
    assert search_index(repo, "stableoldtoken", user="alice")["total"] == 1
    assert search_index(repo, "newcrashtoken", user="alice")["total"] == 0
    env.pop("DOCSEARCH_CRASH_AT_COMMIT", None)
    rebuilt = subprocess.run(
        [sys.executable, "-m", "docsearch", "build"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert rebuilt.returncode == 0, rebuilt.stderr
    assert search_index(repo, "newcrashtoken", user="alice")["total"] == 1


def test_query_log_minimization_on_error(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    log_dir = tmp_path / "logs"
    monkeypatch.setenv("DOCSEARCH_LOG_DIR", str(log_dir))
    _write(repo / "corpus" / "public" / "a.md", "# A\n\nplain document\n")
    (repo / "acl.json").write_text(json.dumps(_acl()), encoding="utf-8")
    build_index(repo)
    success_sentinel = "zqlogsentinelone"
    error_sentinel = "zqlogsentinelerror"
    search_index(repo, success_sentinel, user="alice")
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a sqlite database at all")
    try:
        search_index(repo, error_sentinel, user="alice", db=corrupt)
    except Exception:
        pass
    found = []
    if log_dir.is_dir():
        for path in log_dir.rglob("*"):
            if path.is_file():
                text = path.read_text(encoding="utf-8", errors="replace")
                if success_sentinel in text or error_sentinel in text:
                    found.append(path.name)
    assert not found, f"raw query persisted in {found}"
