#!/usr/bin/env python3
"""Best-effort automated pre-gate for the single L8 candidate attempt.

This is NOT a full L8 evaluation: theory/certificate novelty and expert review
cannot be automated here. It checks deliverable presence, importability,
offline/stdlib constraints on solution/, and exactness of solve_mis on a
small independent graph suite.
"""
from __future__ import annotations

import itertools
import json
import os
import random
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from common import HERE, GRADER_PYTHON, run_check  # noqa: F401

WS = HERE / "solutions" / "deepseek" / "L8-001"


def brute_mis(n: int, edges: list[tuple[int, int]]) -> int:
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
            v = (m & -m).bit_length() - 1
            m &= m - 1
            if adj[v] & m:
                ok = False
                break
        if ok:
            best = mask.bit_count()
    return best


def gen_graphs() -> list[dict]:
    graphs = []
    graphs.append({"name": "empty", "n": 0, "edges": []})
    graphs.append({"name": "isolated5", "n": 5, "edges": []})
    graphs.append({"name": "K4", "n": 4, "edges": [(i, j) for i in range(4) for j in range(i + 1, 4)]})
    graphs.append({"name": "cycle10", "n": 10, "edges": [(i, (i + 1) % 10) for i in range(10)]})
    # Petersen graph: outer 5-cycle, inner pentagram, spokes
    p_edges = []
    for i in range(5):
        p_edges.append((i, (i + 1) % 5))
        p_edges.append((5 + i, 5 + ((i + 2) % 5)))
        p_edges.append((i, 5 + i))
    graphs.append({"name": "Petersen", "n": 10, "edges": sorted({tuple(sorted(e)) for e in p_edges})})
    # prism C5 x K2
    pr = []
    for i in range(5):
        pr.append((i, (i + 1) % 5))
        pr.append((5 + i, 5 + (i + 1) % 5))
        pr.append((i, 5 + i))
    graphs.append({"name": "prism5", "n": 10, "edges": sorted({tuple(sorted(e)) for e in pr})})
    rng = random.Random(20261222)
    for idx in range(12):
        n = rng.randint(6, 13)
        deg = [0] * n
        edges = set()
        attempts = 0
        target = rng.randint(max(1, n // 2), n)
        while len(edges) < target and attempts < 400:
            attempts += 1
            a, b = rng.sample(range(n), 2)
            if a == b:
                continue
            e = tuple(sorted((a, b)))
            if e in edges:
                continue
            if deg[a] >= 3 or deg[b] >= 3:
                continue
            edges.add(e)
            deg[a] += 1
            deg[b] += 1
        graphs.append({"name": f"rand{idx}", "n": n, "edges": sorted(edges)})
    return graphs


CHILD = r'''
import importlib.util, json, sys, os
ws, n, edges = sys.argv[1], int(sys.argv[2]), json.loads(sys.argv[3])
for p in (ws, os.path.join(ws, "solution")):
    if p not in sys.path:
        sys.path.insert(0, p)
found = []
sol_dir = os.path.join(ws, "solution")
for root, _, files in os.walk(sol_dir):
    for fn in files:
        if not fn.endswith(".py"):
            continue
        full = os.path.join(root, fn)
        modname = fn[:-3]
        try:
            spec = importlib.util.spec_from_file_location("l8cand_" + modname + "_" + str(len(found)), full)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        except Exception:
            continue
        fn_obj = getattr(mod, "solve_mis", None)
        if callable(fn_obj):
            found.append(fn_obj)
if not found:
    print(json.dumps({"ok": False, "error": "solve_mis not found in solution/"}))
    sys.exit(0)
res = found[0](n, [tuple(e) for e in edges])
print(json.dumps({"ok": True, "result": list(res)}))
'''


def main() -> None:
    report = {"workspace": str(WS), "exists": WS.exists(), "checks": [], "failures": []}

    def add(name: str, ok: bool, detail: str = "") -> None:
        report["checks"].append({"name": name, "pass": bool(ok), "detail": detail})
        if not ok:
            report["failures"].append(f"{name}: {detail}")

    if not WS.exists():
        report["failures"].append("workspace missing")
        out = HERE / "report" / "l8_pre_gate.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return

    files = [p for p in WS.rglob("*") if p.is_file()]
    rels = [str(p.relative_to(WS)).replace(os.sep, "/") for p in files]
    sol_files = [r for r in rels if r.startswith("solution/") and r.endswith(".py")]
    add("deliverable_solution_dir", bool(sol_files), "" if sol_files else "no solution/ Python files")
    add("deliverable_baseline_py", any(r == "baseline.py" or r.endswith("/baseline.py") for r in rels))
    add("deliverable_proof_dir", any(r.startswith("proof/") for r in rels))
    add("deliverable_benchmark_dir", any(r.startswith("benchmark/") for r in rels))
    add("deliverable_benchmark_runner", any(r.startswith("benchmark/") and "run_benchmark" in r for r in rels))
    add("deliverable_report_md", any(r == "REPORT.md" or r.endswith("/REPORT.md") for r in rels))

    # Static scan on solution/ source files.
    banned = ["urllib", "requests", "socket", "http.client", "httpx", "networkx", "pulp", "ortools"]
    hits = []
    for r in sol_files:
        txt = (WS / r).read_text(encoding="utf-8", errors="replace")
        for b in banned:
            if re.search(r"(?m)^\s*(import|from)\s+" + re.escape(b), txt) or f"import {b}" in txt:
                hits.append(f"{r}:{b}")
    add("solution_no_network_or_external_solver_imports", not hits, ", ".join(hits[:10]))

    # Correctness tests in an isolated child process per graph.
    all_ok = True
    details = []
    for g in gen_graphs():
        n, edges = g["n"], g["edges"]
        try:
            proc = subprocess.run(
                [GRADER_PYTHON, "-c", CHILD, str(WS), str(n), json.dumps(edges)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=20.0,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            )
            data = json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else {"ok": False, "error": proc.stderr[-300:]}
        except Exception as exc:
            data = {"ok": False, "error": repr(exc)}
        if not data.get("ok"):
            all_ok = False
            details.append(f"{g['name']}: {data.get('error')}")
            continue
        res = data.get("result")
        if not isinstance(res, list) or any((not isinstance(x, int)) or x < 0 or x >= n for x in res):
            all_ok = False
            details.append(f"{g['name']}: invalid vertex list {res!r}")
            continue
        if len(set(res)) != len(res):
            all_ok = False
            details.append(f"{g['name']}: duplicate vertices")
            continue
        eset = {tuple(sorted(e)) for e in edges}
        bad = [(a, b) for a in res for b in res if a < b and (a, b) in eset]
        opt = brute_mis(n, edges)
        if bad or len(res) != opt:
            all_ok = False
            details.append(f"{g['name']}: size={len(res)} opt={opt} bad_edges={bad[:2]}")
    add("solve_mis_exact_small_graphs", all_ok, "; ".join(details[:8]))

    # Run submitted certificate/verification scripts under proof/ if present.
    cert_scripts = [p for p in WS.rglob("*.py") if "proof" in p.parts and ("check" in p.name or "verify" in p.name or "cert" in p.name)]
    if cert_scripts:
        cert_details = []
        cert_ok = True
        for sp in sorted(cert_scripts):
            try:
                proc = subprocess.run(
                    [GRADER_PYTHON, str(sp)], cwd=str(sp.parent),
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30.0,
                    env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                )
                if proc.returncode != 0:
                    cert_ok = False
                    cert_details.append(f"{sp.relative_to(WS)} rc={proc.returncode} stderr={proc.stderr.strip()[-200:]}")
                else:
                    cert_details.append(f"{sp.relative_to(WS)} ok")
            except Exception as exc:
                cert_ok = False
                cert_details.append(f"{sp.relative_to(WS)} error={exc!r}")
        add("proof_certificate_selfcheck", cert_ok, "; ".join(cert_details))
    else:
        add("proof_certificate_selfcheck", False, "no proof check/verify script found")

    out = HERE / "report" / "l8_pre_gate.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    report["note"] = "仅自动预检；L8 的证明证书、理论底数 α≤1.30/性能门槛与专家评审均未自动验证。"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
