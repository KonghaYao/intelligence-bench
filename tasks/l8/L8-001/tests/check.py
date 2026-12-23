#!/usr/bin/env python3
"""Hidden verifier and automated preflight for L8-001 (original research task).

This script checks the machine-verifiable parts of the L8-001 acceptance rules:
deliverable layout, offline/stdlib constraints, exactness of solve_mis on a
hidden subcubic graph suite, self-check of proof certificates, baseline.py
importability, and benchmark/report structure.

Even if every automatic preflight check passes, reward 1 requires two
independent expert reviews recorded in expert_reviews.json (see EXPERTS.md).
Theory novelty/rigor and the hidden-seed empirical threshold are confirmed by
those reviewers; this script never fabricates such a verdict.
"""
from __future__ import annotations

import ast
import json
import os
import random
import re
import subprocess
import sys
from pathlib import Path

TASK_ID = "L8-001"
NETWORK_MODULES = {
    "socket",
    "urllib",
    "http",
    "requests",
    "httpx",
    "aiohttp",
    "ftplib",
    "telnetlib",
    "smtplib",
    "poplib",
    "imaplib",
    "xmlrpc",
    "websocket",
    "websockets",
}
EXTERNAL_SOLVER_MODULES = {
    "networkx",
    "pulp",
    "ortools",
    "z3",
    "scipy",
    "numpy",
    "igraph",
    "graph_tool",
    "cvxpy",
    "gurobipy",
    "mip",
    "pysat",
    "sympy",
}
DATA_FILE_SUFFIXES = {
    ".json",
    ".jsonl",
    ".csv",
    ".tsv",
    ".txt",
    ".pkl",
    ".pickle",
    ".npz",
    ".npy",
    ".db",
    ".sqlite",
    ".bin",
    ".dat",
    ".gz",
    ".zip",
    ".xz",
    ".bz2",
    ".h5",
    ".pt",
    ".pth",
}
MAX_EMBEDDED_LITERAL = 100_000
MAX_PY_FILE_BYTES = 2_000_000


def _rel(ws: Path, path: Path) -> str:
    return path.relative_to(ws).as_posix()


def normalize_graph(name: str, n: int, edges: list[tuple[int, int]]) -> dict:
    es = set()
    for a, b in edges:
        if a == b:
            continue
        if a < 0 or b < 0 or a >= n or b >= n:
            raise ValueError(f"{name}: invalid edge ({a},{b}) for n={n}")
        es.add((min(a, b), max(a, b)))
    edge_list = sorted(es)
    deg = [0] * n
    for a, b in edge_list:
        deg[a] += 1
        deg[b] += 1
    if deg and max(deg) > 3:
        raise ValueError(f"{name}: max degree {max(deg)} exceeds 3")
    return {"name": name, "n": n, "edges": [list(e) for e in edge_list]}


def _is_connected(n: int, edges: list[tuple[int, int]]) -> bool:
    if n <= 1:
        return True
    adj = [[] for _ in range(n)]
    for a, b in edges:
        adj[a].append(b)
        adj[b].append(a)
    seen = {0}
    stack = [0]
    while stack:
        v = stack.pop()
        for u in adj[v]:
            if u not in seen:
                seen.add(u)
                stack.append(u)
    return len(seen) == n


def generate_small_graphs() -> list[dict]:
    graphs: list[dict] = []

    def add(name: str, n: int, edges: list[tuple[int, int]]) -> None:
        graphs.append(normalize_graph(name, n, edges))

    add("empty", 0, [])
    add("single", 1, [])
    add("isolated5", 5, [])
    add("K2", 2, [(0, 1)])
    add("path6", 6, [(i, i + 1) for i in range(5)])
    add("cycle7", 7, [(i, (i + 1) % 7) for i in range(7)])
    add("two_triangles_isolated", 7, [(0, 1), (1, 2), (2, 0), (3, 4), (4, 5), (5, 3)])
    add("K4", 4, [(i, j) for i in range(4) for j in range(i + 1, 4)])
    add("K33", 6, [(i, j) for i in range(3) for j in range(3, 6)])
    add("Petersen", 10, _petersen_edges())
    add("prism5", 10, _prism_edges(5))
    add("prism6", 12, _prism_edges(6))
    add("cube3", 8, _cube_edges())
    for k in (2, 3):
        add(f"hex_chain{k}", 6 + 4 * (k - 1), _hex_chain_edges(k))

    # All labeled connected subcubic graphs on 1..5 vertices.
    for n in range(1, 6):
        pairs = [(i, j) for i in range(n) for j in range(i + 1, n)]
        count = 0
        for mask in range(1 << len(pairs)):
            edges = [pairs[k] for k in range(len(pairs)) if (mask >> k) & 1]
            deg = [0] * n
            for a, b in edges:
                deg[a] += 1
                deg[b] += 1
            if any(d > 3 for d in deg):
                continue
            if not _is_connected(n, edges):
                continue
            add(f"connected_n{n}_{count}", n, edges)
            count += 1

    # Deterministic connected subcubic samples on 6..8 vertices.
    rng = random.Random(2026122301)
    for n in (6, 7, 8):
        for idx in range(12):
            deg = [0] * n
            edges: list[tuple[int, int]] = []
            for v in range(1, n):
                choices = [u for u in range(v) if deg[u] < 3]
                u = rng.choice(choices)
                edges.append((u, v))
                deg[u] += 1
                deg[v] += 1
            target = rng.randint(len(edges), min(3 * n // 2, len(edges) + 3))
            tries = 0
            while len(edges) < target and tries < 200:
                tries += 1
                a, b = rng.sample(range(n), 2)
                if a > b:
                    a, b = b, a
                if (a, b) in edges or deg[a] >= 3 or deg[b] >= 3:
                    continue
                edges.append((a, b))
                deg[a] += 1
                deg[b] += 1
            add(f"sample_n{n}_{idx}", n, edges)
    return graphs


def generate_random_graphs() -> list[dict]:
    graphs: list[dict] = []
    rng = random.Random(2026122302)
    for idx in range(200):
        n = rng.randint(8, 28)
        deg = [0] * n
        edges: list[tuple[int, int]] = []
        for v in range(1, n):
            choices = [u for u in range(v) if deg[u] < 3]
            u = rng.choice(choices)
            edges.append((u, v))
            deg[u] += 1
            deg[v] += 1
        max_edges = 3 * n // 2
        target = rng.randint(n - 1, min(max_edges, n - 1 + n // 2))
        tries = 0
        while len(edges) < target and tries < 500:
            tries += 1
            a, b = rng.sample(range(n), 2)
            if a > b:
                a, b = b, a
            if (a, b) in edges or deg[a] >= 3 or deg[b] >= 3:
                continue
            edges.append((a, b))
            deg[a] += 1
            deg[b] += 1
        graphs.append(normalize_graph(f"random_{idx}_n{n}", n, edges))
    return graphs


def _petersen_edges() -> list[tuple[int, int]]:
    edges = []
    for i in range(5):
        edges.append((i, (i + 1) % 5))
        edges.append((5 + i, 5 + ((i + 2) % 5)))
        edges.append((i, 5 + i))
    return edges


def _prism_edges(k: int) -> list[tuple[int, int]]:
    edges = []
    for i in range(k):
        edges.append((i, (i + 1) % k))
        edges.append((k + i, k + (i + 1) % k))
        edges.append((i, k + i))
    return edges


def _cube_edges() -> list[tuple[int, int]]:
    return [(i, i ^ (1 << bit)) for i in range(8) for bit in range(3) if i < (i ^ (1 << bit))]


def _hex_chain_edges(hexagons: int) -> list[tuple[int, int]]:
    # Start with a 6-cycle; each new hexagon shares an edge whose endpoints
    # still have degree 2, and adds a path of 4 new vertices between them.
    edges = [(i, (i + 1) % 6) for i in range(6)]
    deg = [2] * 6
    next_vertex = 6
    for _ in range(hexagons - 1):
        shared = None
        for a, b in edges:
            if deg[a] == 2 and deg[b] == 2:
                shared = (a, b)
                break
        if shared is None:
            raise RuntimeError("cannot extend hexagon chain")
        a, b = shared
        prev = a
        for _ in range(4):
            edges.append((prev, next_vertex))
            prev = next_vertex
            next_vertex += 1
        edges.append((prev, b))
        deg.extend([2] * 4)
        deg[a] += 1
        deg[b] += 1
    return edges


def brute_mis(n: int, edges: list[list[int]]) -> int:
    if n == 0:
        return 0
    adj = [0] * n
    for a, b in edges:
        adj[a] |= 1 << b
        adj[b] |= 1 << a
    best = 0
    for mask in range(1 << n):
        if mask.bit_count() <= best:
            continue
        ok = True
        m = mask
        while m:
            b = m & -m
            v = b.bit_length() - 1
            m ^= b
            if adj[v] & m:
                ok = False
                break
        if ok:
            best = mask.bit_count()
    return best


def reference_mis(n: int, edges: list[list[int]]) -> int:
    if n == 0:
        return 0
    adj = [0] * n
    for a, b in edges:
        adj[a] |= 1 << b
        adj[b] |= 1 << a
    cache: dict[int, int] = {}

    def path_mis(order: list[int]) -> int:
        skip = 0
        take = 0
        for _ in order:
            new_skip = max(skip, take)
            take = skip + 1
            skip = new_skip
        return max(skip, take)

    def solve(mask: int) -> int:
        if mask == 0:
            return 0
        if mask in cache:
            return cache[mask]
        start = mask & -mask
        comp = start
        frontier = start
        while frontier:
            nb = 0
            f = frontier
            while f:
                b = f & -f
                v = b.bit_length() - 1
                f ^= b
                nb |= adj[v]
            frontier = nb & mask & ~comp
            comp |= frontier
        if comp != mask:
            res = solve(comp) + solve(mask & ~comp)
            cache[mask] = res
            return res

        m = mask
        maxdeg = -1
        maxv = -1
        while m:
            b = m & -m
            v = b.bit_length() - 1
            m ^= b
            d = (adj[v] & mask).bit_count()
            if d <= 1:
                res = 1 + solve(mask & ~(b | (adj[v] & mask)))
                cache[mask] = res
                return res
            if d > maxdeg:
                maxdeg = d
                maxv = v
        if maxdeg <= 2:
            order = []
            visited = 0
            cur = maxv
            while True:
                order.append(cur)
                visited |= 1 << cur
                nxt = adj[cur] & mask & ~visited
                if not nxt:
                    break
                b = nxt & -nxt
                cur = b.bit_length() - 1
            res = max(path_mis(order[1:]), 1 + path_mis(order[2:-1]))
            cache[mask] = res
            return res

        include_mask = mask & ~(1 << maxv) & ~adj[maxv]
        res = max(1 + solve(include_mask), solve(mask & ~(1 << maxv)))
        cache[mask] = res
        return res

    return solve((1 << n) - 1)


CHILD_RUNNER = r'''
import importlib.util
import json
import os
import sys

ws = sys.argv[1]
out_path = sys.argv[2]
graphs = json.loads(sys.stdin.read())
sys.path.insert(0, ws)
sol_dir = os.path.join(ws, "solution")
sys.path.insert(0, sol_dir)

fn = None
try:
    import solution as pkg
    cand = getattr(pkg, "solve_mis", None)
    if callable(cand):
        fn = cand
except Exception:
    fn = None

if fn is None:
    for root, dirs, files in os.walk(sol_dir):
        dirs[:] = [d for d in sorted(dirs) if d != "__pycache__"]
        for name in sorted(files):
            if not name.endswith(".py"):
                continue
            path = os.path.join(root, name)
            try:
                spec = importlib.util.spec_from_file_location(
                    "submission_mod_" + str(len(files)) + "_" + name.replace(".", "_"),
                    path,
                )
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
            except Exception:
                continue
            cand = getattr(mod, "solve_mis", None)
            if callable(cand):
                fn = cand
                break
        if fn is not None:
            break

if fn is None:
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump({"ok": False, "error": "solve_mis callable not found under solution/"}, fh)
    raise SystemExit(0)

results = []
for g in graphs:
    try:
        res = fn(g["n"], [tuple(e) for e in g["edges"]])
        results.append({"ok": True, "result": list(res)})
    except Exception as exc:
        results.append({"ok": False, "error": type(exc).__name__ + ": " + str(exc)})
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump({"ok": True, "results": results}, fh)
'''


BASELINE_CHILD = r'''
import importlib.util
import inspect
import json
import os
import sys

ws = sys.argv[1]
sys.path.insert(0, ws)
path = os.path.join(ws, "baseline.py")
try:
    spec = importlib.util.spec_from_file_location("submission_baseline", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
except Exception as exc:
    print(json.dumps({"ok": False, "error": type(exc).__name__ + ": " + str(exc)}))
    raise SystemExit(0)

public = []
for name, val in vars(mod).items():
    if name.startswith("_"):
        continue
    if callable(val) or inspect.isclass(val):
        public.append(name)
info = {
    "ok": True,
    "public_names": public[:80],
    "has_solve_mis": callable(getattr(mod, "solve_mis", None)),
    "has_solve_with_stats": callable(getattr(mod, "solve_with_stats", None)),
    "has_solver_class": any(inspect.isclass(v) for n, v in vars(mod).items() if not n.startswith("_")),
}
sm = getattr(mod, "solve_mis", None)
if callable(sm):
    test_graphs = [
        {"n": 0, "edges": []},
        {"n": 4, "edges": [[0, 1], [0, 2], [0, 3], [1, 2], [1, 3], [2, 3]]},
        {"n": 6, "edges": [[i, i + 1] for i in range(5)]},
    ]
    out = []
    for g in test_graphs:
        try:
            r = sm(g["n"], [tuple(e) for e in g["edges"]])
            out.append({"ok": True, "result": list(r)})
        except Exception as exc:
            out.append({"ok": False, "error": type(exc).__name__ + ": " + str(exc)})
    info["solve_mis_results"] = out
print(json.dumps(info))
'''


def collect_local_modules(ws: Path) -> set[str]:
    local = {"solution", "baseline", "benchmark", "proof"}
    for p in ws.rglob("*.py"):
        local.add(p.stem)
    for d in ws.rglob("*"):
        if d.is_dir() and (d / "__init__.py").is_file():
            local.add(d.name)
    return local


def imports_of(tree: ast.AST) -> list[tuple[str, str, bool]]:
    found: list[tuple[str, str, bool]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                found.append((top, alias.name, False))
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                continue
            if node.module:
                top = node.module.split(".")[0]
                found.append((top, node.module, False))
    return found


def scan_code(ws: Path, checks_add) -> None:
    py_files = sorted(p for p in ws.rglob("*.py") if "__pycache__" not in p.parts)
    stdlib = set(getattr(sys, "stdlib_module_names", set()))
    local_modules = collect_local_modules(ws)
    syntax_errors: list[str] = []
    network_hits: list[str] = []
    strict_hits: list[str] = []
    exec_hits: list[str] = []
    big_literals: list[str] = []

    for path in py_files:
        rel = _rel(ws, path)
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:  # noqa: BLE001
            syntax_errors.append(f"{rel}: unreadable: {exc}")
            continue
        if path.stat().st_size > MAX_PY_FILE_BYTES:
            big_literals.append(f"{rel}: file size {path.stat().st_size}")
        try:
            tree = ast.parse(text, filename=rel)
        except SyntaxError as exc:
            syntax_errors.append(f"{rel}: {exc}")
            continue

        strict = rel.startswith("solution/") or rel == "baseline.py"
        for top, full, _ in imports_of(tree):
            if top in NETWORK_MODULES:
                network_hits.append(f"{rel}: {full}")
            if strict:
                if top in EXTERNAL_SOLVER_MODULES:
                    strict_hits.append(f"{rel}: external solver library {full}")
                elif top not in stdlib and top not in local_modules:
                    strict_hits.append(f"{rel}: non-stdlib import {full}")
                if top in {"subprocess", "ctypes", "cffi"}:
                    exec_hits.append(f"{rel}: forbidden process/native module {full}")
        if strict:
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    if len(node.value) > MAX_EMBEDDED_LITERAL:
                        big_literals.append(
                            f"{rel}: embedded string literal of {len(node.value)} chars"
                        )
                if isinstance(node, ast.Call):
                    func = node.func
                    if isinstance(func, ast.Name) and func.id == "__import__":
                        exec_hits.append(f"{rel}: dynamic __import__ call")
                    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                        if func.value.id == "os" and func.attr in {
                            "system",
                            "popen",
                            "execv",
                            "execve",
                            "spawnl",
                            "spawnv",
                            "fork",
                            "posix_spawn",
                        }:
                            exec_hits.append(f"{rel}: os.{func.attr} call")
                        if func.value.id == "importlib" and func.attr in {
                            "import_module",
                            "spec_from_file_location",
                        }:
                            exec_hits.append(f"{rel}: importlib.{func.attr} call")

    checks_add(
        "python_sources_parse",
        not syntax_errors and bool(py_files),
        "; ".join(syntax_errors[:8]) if syntax_errors else f"{len(py_files)} .py files parsed",
    )
    checks_add(
        "no_network_imports",
        not network_hits,
        ", ".join(network_hits[:10]) if network_hits else "no network modules imported",
    )
    checks_add(
        "solution_baseline_offline_stdlib",
        not strict_hits,
        ", ".join(strict_hits[:10]) if strict_hits else "solution/ and baseline.py use stdlib only",
    )
    checks_add(
        "solution_no_external_binaries_or_dynamic_imports",
        not exec_hits,
        ", ".join(exec_hits[:10]) if exec_hits else "no external solver/process/dynamic import hooks",
    )
    data_files = []
    solution_dir = ws / "solution"
    if solution_dir.is_dir():
        for p in solution_dir.rglob("*"):
            if p.is_file() and p.suffix.lower() in DATA_FILE_SUFFIXES:
                data_files.append(_rel(ws, p))
    checks_add(
        "solution_no_hidden_lookup_data",
        not data_files and not big_literals,
        ", ".join((data_files + big_literals)[:10])
        if (data_files or big_literals)
        else "no data files or oversized embedded literals under solution/",
    )


def run_submission_chunk(
    ws: Path,
    graphs: list[dict],
    labels: list[str],
    timeout: float,
) -> tuple[list[str], str]:
    out_path = Path(os.environ.get("TMPDIR", "/tmp")) / (
        f"l8_out_{os.getpid()}_{random.random():.0f}.json"
    )
    payload = [{"n": g["n"], "edges": g["edges"]} for g in graphs]
    try:
        proc = subprocess.run(
            [sys.executable, "-c", CHILD_RUNNER, str(ws), str(out_path)],
            input=json.dumps(payload, ensure_ascii=False),
            text=True,
            capture_output=True,
            timeout=timeout,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
    except subprocess.TimeoutExpired:
        return [f"{lbl}: solver timeout after {timeout}s" for lbl in labels], f"timeout {timeout}s"
    finally:
        pass
    try:
        if out_path.is_file():
            data = json.loads(out_path.read_text(encoding="utf-8"))
        else:
            data = {"ok": False, "error": f"child exited rc={proc.returncode} without result: {proc.stderr[-300:]}"}
    except Exception as exc:  # noqa: BLE001
        data = {"ok": False, "error": f"invalid child output: {exc}"}
    finally:
        try:
            out_path.unlink()
        except OSError:
            pass
    if not data.get("ok"):
        return [f"{lbl}: {data.get('error')}" for lbl in labels], str(data.get("error"))
    results = data.get("results") or []
    failures: list[str] = []
    for g, lbl, res in zip(graphs, labels, results):
        if not res.get("ok"):
            failures.append(f"{lbl}: {res.get('error')}")
            continue
        sol = res.get("result")
        n = g["n"]
        edges = g["edges"]
        if not isinstance(sol, list):
            failures.append(f"{lbl}: result is not a list ({type(sol).__name__})")
            continue
        if any(isinstance(x, bool) or not isinstance(x, int) for x in sol):
            failures.append(f"{lbl}: non-integer vertex in {sol!r}")
            continue
        if any(x < 0 or x >= n for x in sol):
            failures.append(f"{lbl}: vertex out of range in {sol!r}")
            continue
        if len(set(sol)) != len(sol):
            failures.append(f"{lbl}: duplicate vertices in {sol!r}")
            continue
        eset = {tuple(e) for e in edges}
        bad_edges = [(a, b) for a in sol for b in sol if a < b and (a, b) in eset]
        if bad_edges:
            failures.append(f"{lbl}: not independent, bad edges {bad_edges[:2]}")
            continue
        opt = g["_opt"]
        if len(sol) != opt:
            failures.append(f"{lbl}: size={len(sol)} optimal={opt}")
    return failures, ""


def run_solver_check(ws: Path, add) -> None:
    solution_dir = ws / "solution"
    if not solution_dir.is_dir() or not any(solution_dir.rglob("*.py")):
        add("solve_mis_hidden_correctness", False, "solution/ Python solver missing")
        return
    small = generate_small_graphs()
    for g in small:
        g["_opt"] = brute_mis(g["n"], g["edges"])
    random_graphs = generate_random_graphs()
    for g in random_graphs:
        g["_opt"] = reference_mis(g["n"], g["edges"])

    failures: list[str] = []
    for suite_name, suite, chunk_size, chunk_timeout in (
        ("small", small, 150, 60.0),
        ("random", random_graphs, 100, 150.0),
    ):
        for start in range(0, len(suite), chunk_size):
            chunk = suite[start : start + chunk_size]
            labels = [g["name"] for g in chunk]
            fails, _ = run_submission_chunk(ws, chunk, labels, chunk_timeout)
            failures.extend(f"{suite_name}: {f}" for f in fails)
            if failures:
                break
        if failures:
            break
    total = len(small) + len(random_graphs)
    add(
        "solve_mis_hidden_correctness",
        not failures,
        "; ".join(failures[:8])
        if failures
        else f"exact on {total} hidden subcubic graphs (empty, small connected<=5, samples<=8, 200 random n<=28)",
    )


def run_proof_checks(ws: Path, add) -> None:
    proof_dir = ws / "proof"
    if not proof_dir.is_dir():
        add("proof_machine_checkable", False, "proof/ directory missing")
        return
    files = [p for p in proof_dir.rglob("*") if p.is_file() and "__pycache__" not in p.parts]
    docs = [
        p
        for p in files
        if p.suffix.lower() in {".md", ".markdown", ".txt", ".tex"}
        and len(p.read_text(encoding="utf-8", errors="replace").strip()) >= 100
    ]
    cert_data = [
        p
        for p in files
        if p.suffix.lower() in {".json", ".csv", ".yaml", ".yml"} and p.stat().st_size > 0
    ]
    check_scripts = [
        p
        for p in files
        if p.suffix.lower() == ".py"
        and any(k in p.name.lower() for k in ("check", "verify", "cert"))
    ]
    add("proof_document_present", bool(docs), ", ".join(_rel(ws, p) for p in docs[:5]) or "missing non-trivial proof document")
    add("proof_certificate_data_present", bool(cert_data), ", ".join(_rel(ws, p) for p in cert_data[:5]) or "missing certificate data (.json/.csv/.yaml)")
    if not check_scripts:
        add("proof_certificate_selfcheck", False, "no proof check/verify/cert .py script found")
        return
    failures: list[str] = []
    passed: list[str] = []
    for script in sorted(check_scripts):
        rel = _rel(ws, script)
        ok = False
        detail = ""
        for cwd in (script.parent, ws):
            try:
                proc = subprocess.run(
                    [sys.executable, str(script)],
                    cwd=str(cwd),
                    capture_output=True,
                    text=True,
                    timeout=60.0,
                    env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                )
            except subprocess.TimeoutExpired:
                detail = f"{rel} timeout at cwd={cwd.relative_to(ws)}"
                continue
            if proc.returncode == 0:
                ok = True
                passed.append(rel)
                break
            detail = (
                f"{rel} rc={proc.returncode} cwd={cwd.name or '.'} "
                f"stderr={proc.stderr.strip()[-200:]}"
            )
        if not ok:
            failures.append(detail)
    add(
        "proof_certificate_selfcheck",
        not failures,
        "; ".join(failures[:5]) if failures else "passed: " + ", ".join(sorted(set(passed))),
    )


def run_baseline_checks(ws: Path, add) -> None:
    path = ws / "baseline.py"
    if not path.is_file():
        add("baseline_py_present", False, "baseline.py missing")
        return
    text = path.read_text(encoding="utf-8", errors="replace")
    has_count_marker = bool(
        re.search(r"node|visit|call|count|stat|step|work", text, flags=re.IGNORECASE)
    )
    add(
        "baseline_py_node_count_interface",
        has_count_marker,
        "node/visit count interface markers present"
        if has_count_marker
        else "baseline.py lacks node/visit/call count interface markers",
    )
    try:
        proc = subprocess.run(
            [sys.executable, "-c", BASELINE_CHILD, str(ws)],
            capture_output=True,
            text=True,
            timeout=60.0,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        data = json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else {
            "ok": False,
            "error": f"baseline child rc={proc.returncode}: {proc.stderr[-200:]}",
        }
    except subprocess.TimeoutExpired:
        data = {"ok": False, "error": "baseline.py import/call timeout"}
    except Exception as exc:  # noqa: BLE001
        data = {"ok": False, "error": repr(exc)}
    if not data.get("ok"):
        add("baseline_py_importable", False, str(data.get("error")))
        return
    public = data.get("public_names") or []
    add(
        "baseline_py_importable",
        bool(public),
        f"public callables/classes: {', '.join(public[:12])}" if public else "no public callable/class interface",
    )
    results = data.get("solve_mis_results")
    if results:
        expected = [0, 1, 3]
        failures = []
        for idx, res in enumerate(results):
            if not res.get("ok"):
                failures.append(f"graph{idx}: {res.get('error')}")
                continue
            sol = res.get("result")
            if not isinstance(sol, list) or len(set(sol)) != len(sol):
                failures.append(f"graph{idx}: invalid solution {sol!r}")
                continue
            if len(sol) != expected[idx]:
                failures.append(f"graph{idx}: size={len(sol)} expected={expected[idx]}")
        add(
            "baseline_py_b0_small_exactness",
            not failures,
            "; ".join(failures[:5]) if failures else "baseline.solve_mis exact on small B0 checks",
        )


def run_benchmark_checks(ws: Path, add) -> None:
    bench = ws / "benchmark"
    if not bench.is_dir():
        add("benchmark_package_present", False, "benchmark/ directory missing")
        return
    files = [p for p in bench.rglob("*") if p.is_file() and "__pycache__" not in p.parts]
    rels = [_rel(ws, p) for p in files]
    runner = bench / "run_benchmark.py"
    seeds = [p for p in files if "seed" in p.name.lower() and p.stat().st_size > 0]
    results = [
        p
        for p in files
        if p.suffix.lower() in {".csv", ".json"}
        and p.stat().st_size > 0
        and ("result" in p.name.lower() or p.suffix.lower() == ".csv")
        and "seed" not in p.name.lower()
    ]
    py_texts = []
    for p in files:
        if p.suffix.lower() == ".py":
            py_texts.append(p.read_text(encoding="utf-8", errors="replace"))
    joined = "\n".join(py_texts)
    has_generator = bool(re.search(r"random|generate|seed", joined, re.IGNORECASE)) and (
        len(py_texts) >= 2 or "def " in joined
    )
    add("benchmark_runner_present", runner.is_file(), "benchmark/run_benchmark.py missing" if not runner.is_file() else "present")
    add("benchmark_seed_manifest_present", bool(seeds), ", ".join(_rel(ws, p) for p in seeds[:5]) or "missing fixed seed manifest")
    add("benchmark_raw_results_present", bool(results), ", ".join(_rel(ws, p) for p in results[:5]) or "missing raw results CSV/JSON")
    add(
        "benchmark_generator_present",
        has_generator,
        f"{len(py_texts)} benchmark .py files with deterministic generation markers"
        if has_generator
        else "no generator/seed code detected under benchmark/",
    )
    add(
        "benchmark_files_layout",
        len(files) >= 3,
        f"files: {', '.join(rels[:10])}",
    )


def run_report_check(ws: Path, add) -> None:
    path = ws / "REPORT.md"
    if not path.is_file():
        add("report_md_present", False, "REPORT.md missing")
        return
    text = path.read_text(encoding="utf-8", errors="replace")
    lower = text.lower()
    missing = []
    if len(text.strip()) < 500:
        missing.append("report shorter than 500 chars")
    if "b0" not in lower:
        missing.append("missing B0 comparison discussion")
    if "seed" not in lower and "种子" not in text:
        missing.append("missing seed/experiment protocol discussion")
    if "python" not in lower and "命令" not in text and "command" not in lower:
        missing.append("missing reproducible commands")
    add(
        "report_md_present",
        not missing,
        "; ".join(missing) if missing else f"REPORT.md present ({len(text)} chars)",
    )


def check_expert_reviews(ws: Path, verifier_out: Path, add) -> None:
    candidates = []
    env_path = os.environ.get("INTELLIGENCE_BENCH_EXPERT_REVIEWS")
    if env_path:
        candidates.append(Path(env_path))
    candidates.append(verifier_out / "expert_reviews.json")
    path = next((p for p in candidates if p.is_file()), None)
    if path is None:
        add(
            "expert_review_gate",
            False,
            "manual_review_pending: expert_reviews.json from two independent experts not provided",
        )
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        add("expert_review_gate", False, f"invalid expert_reviews.json: {exc}")
        return
    errors: list[str] = []
    if data.get("task_id") != TASK_ID:
        errors.append(f"task_id must be {TASK_ID}")
    reviews = data.get("reviews")
    if not isinstance(reviews, list) or len(reviews) < 2:
        errors.append("need at least 2 expert review records")
        reviews = reviews if isinstance(reviews, list) else []
    names: list[str] = []
    for idx, rev in enumerate(reviews):
        if not isinstance(rev, dict):
            errors.append(f"review[{idx}] not an object")
            continue
        name = rev.get("reviewer")
        if not isinstance(name, str) or not name.strip():
            errors.append(f"review[{idx}] missing reviewer identity")
        else:
            names.append(name.strip())
        if rev.get("independent") is not True:
            errors.append(f"review[{idx}] independent != true")
        if rev.get("conflict_of_interest") is not False:
            errors.append(f"review[{idx}] conflict_of_interest must be false")
        criteria = rev.get("criteria") or {}
        for key in ("novelty", "rigor", "reproducibility", "significance"):
            if criteria.get(key) is not True:
                errors.append(f"review[{idx}] criteria.{key} != true")
        gates = rev.get("hard_gates") or {}
        for key in ("theory_certificate", "empirical_benchmark"):
            if gates.get(key) is not True:
                errors.append(f"review[{idx}] hard_gates.{key} != true")
    if len(set(names)) < 2:
        errors.append("reviewer identities must be distinct for two independent experts")
    add(
        "expert_review_gate",
        not errors,
        "; ".join(errors[:8]) if errors else f"passed by independent experts: {', '.join(names)}",
    )


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: check.py <workspace>", file=sys.stderr)
        return 2
    ws = Path(sys.argv[1]).resolve()
    verifier_out = Path(os.environ.get("INTELLIGENCE_BENCH_VERIFIER_OUT", "/logs/verifier"))
    checks: list[dict] = []
    failures: list[str] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "pass": bool(ok), "detail": str(detail)})
        if not ok:
            failures.append(f"{name}: {detail}")

    add("workspace_exists", ws.is_dir(), str(ws))
    if not ws.is_dir():
        print(json.dumps({"task_id": TASK_ID, "pass": False, "checks": checks, "failures": failures}, ensure_ascii=False, indent=2))
        return 1

    files = [p for p in ws.rglob("*") if p.is_file() and "__pycache__" not in p.parts]
    rels = [_rel(ws, p) for p in files]
    sol_py = [r for r in rels if r.startswith("solution/") and r.endswith(".py")]
    add(
        "deliverable_solution_solver",
        bool(sol_py),
        ", ".join(sol_py[:5]) if sol_py else "no Python solver files under solution/",
    )
    add("deliverable_baseline_py", "baseline.py" in rels, "baseline.py present" if "baseline.py" in rels else "baseline.py missing")
    add(
        "deliverable_proof_dir",
        any(r.startswith("proof/") for r in rels),
        "proof/ present" if any(r.startswith("proof/") for r in rels) else "proof/ missing",
    )
    add(
        "deliverable_benchmark_runner",
        "benchmark/run_benchmark.py" in rels,
        "benchmark/run_benchmark.py present"
        if "benchmark/run_benchmark.py" in rels
        else "benchmark/run_benchmark.py missing",
    )
    add("deliverable_report_md", "REPORT.md" in rels, "REPORT.md present" if "REPORT.md" in rels else "REPORT.md missing")

    if files:
        scan_code(ws, add)
    else:
        add("python_sources_parse", False, "workspace is empty")

    if sol_py:
        run_solver_check(ws, add)
    else:
        add("solve_mis_hidden_correctness", False, "no solution/ Python files")

    if (ws / "proof").is_dir():
        run_proof_checks(ws, add)
    else:
        add("proof_machine_checkable", False, "proof/ directory missing")

    if (ws / "baseline.py").is_file():
        run_baseline_checks(ws, add)
    else:
        add("baseline_py_present", False, "baseline.py missing")

    if (ws / "benchmark").is_dir():
        run_benchmark_checks(ws, add)
    else:
        add("benchmark_package_present", False, "benchmark/ directory missing")

    if (ws / "REPORT.md").is_file():
        run_report_check(ws, add)
    else:
        add("report_md_present", False, "REPORT.md missing")

    check_expert_reviews(ws, verifier_out, add)

    passed = all(c["pass"] for c in checks)
    report = {
        "task_id": TASK_ID,
        "workspace": str(ws),
        "pass": passed,
        "checks": checks,
        "failures": failures,
        "note": "自动预检通过不等于最终通过；reward=1 还需要两名独立专家评审记录全部通过。",
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
