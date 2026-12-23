from __future__ import annotations

import ast
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import policy as policy_pkg

_FS_MODULES = {
    "os",
    "io",
    "pathlib",
    "shutil",
    "sqlite3",
    "dbm",
    "tempfile",
    "pickle",
    "glob",
    "socket",
    "http",
    "urllib",
    "subprocess",
    "importlib",
}

_COMPILER_FS_MODULES = {
    "os",
    "io",
    "pathlib",
    "shutil",
    "sqlite3",
    "tempfile",
    "subprocess",
}

_CORE_PREFIXES = ("policy.domain", "policy.compiler", "policy.evaluator", "policy.ports")


def _is_under(module: str, prefix: str) -> bool:
    return module == prefix or module.startswith(prefix + ".")


def _root(module: str) -> str:
    return module.split(".", 1)[0]


def _module_name(root: Path, file_path: Path) -> str:
    rel = file_path.relative_to(root)
    parts = list(rel.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(["policy"] + parts)


def _current_package(module: str, file_path: Path) -> str:
    if file_path.name == "__init__.py":
        return module
    return module.rpartition(".")[0]


def _resolve_relative(current_package: str, level: int, module: Optional[str]) -> str:
    if level == 0:
        return module or ""
    parts = current_package.split(".") if current_package else []
    up = level - 1
    if up > len(parts):
        parts = []
    elif up:
        parts = parts[: len(parts) - up]
    base = ".".join(parts)
    if module:
        return (base + "." + module) if base else module
    return base


def _is_ancestor(ancestor: str, module: str) -> bool:
    return module == ancestor or module.startswith(ancestor + ".")


def _collect_raw_deps(file_path: Path, module: str, known: Set[str]) -> Set[str]:
    try:
        source = file_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(file_path))
    except SyntaxError as exc:
        raise PolicyError("ARCHITECTURE_SYNTAX_ERROR", f"syntax error while scanning: {exc}", {"file": str(file_path)})

    current_package = _current_package(module, file_path)
    deps: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name:
                    deps.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            base = _resolve_relative(current_package, node.level, node.module)
            if base:
                deps.add(base)
            for alias in node.names:
                if alias.name == "*":
                    continue
                candidate = (base + "." + alias.name) if base else alias.name
                if candidate in known:
                    deps.add(candidate)
    return deps


def _add_internal_edge(source: str, dep: str, known: Set[str], graph: Dict[str, Set[str]]) -> None:
    if dep not in known or dep == source:
        return
    if _is_ancestor(dep, source):
        return
    graph[source].add(dep)
    parts = dep.split(".")
    for i in range(len(parts) - 1, 0, -1):
        parent = ".".join(parts[:i])
        if parent not in known:
            continue
        if _is_ancestor(parent, source):
            continue
        graph[source].add(parent)


def _find_cycles(graph: Dict[str, Set[str]]) -> List[List[str]]:
    color: Dict[str, int] = {}
    stack: List[str] = []
    cycles: List[List[str]] = []
    seen_cycles: Set[Tuple[str, ...]] = set()

    def visit(node: str) -> None:
        color[node] = 1
        stack.append(node)
        for nxt in sorted(graph.get(node, set())):
            state = color.get(nxt, 0)
            if state == 0:
                visit(nxt)
            elif state == 1:
                start = stack.index(nxt) if nxt in stack else 0
                cycle = stack[start:] + [nxt]
                key = tuple(cycle)
                if key not in seen_cycles:
                    seen_cycles.add(key)
                    cycles.append(cycle)
        stack.pop()
        color[node] = 2

    for node in sorted(graph.keys()):
        if color.get(node, 0) == 0:
            visit(node)
    return cycles


def check_architecture(package_root: Optional[str] = None) -> List[Dict[str, Any]]:
    if package_root is None:
        root = Path(policy_pkg.__file__).resolve().parent
    else:
        root = Path(package_root).resolve()
    files = sorted(p for p in root.rglob("*.py") if "__pycache__" not in p.parts)
    file_by_module: Dict[str, Path] = {}
    for file_path in files:
        file_by_module[_module_name(root, file_path)] = file_path
    known = set(file_by_module.keys())

    raw_deps: Dict[str, Set[str]] = {}
    violations: List[Dict[str, Any]] = []
    seen_violations: Set[Tuple[Any, ...]] = set()

    def add_violation(item: Dict[str, Any]) -> None:
        key = (item.get("type"), item.get("source"), item.get("target"), tuple(item.get("cycle", [])))
        if key in seen_violations:
            return
        seen_violations.add(key)
        violations.append(item)

    for module, file_path in sorted(file_by_module.items()):
        try:
            deps = _collect_raw_deps(file_path, module, known)
        except PolicyError as exc:
            add_violation(
                {
                    "type": "syntax_error",
                    "source": module,
                    "message": exc.message,
                    "file": str(file_path),
                }
            )
            deps = set()
        raw_deps[module] = deps

        is_evaluator = _is_under(module, "policy.evaluator")
        is_compiler = _is_under(module, "policy.compiler")
        is_core = any(_is_under(module, prefix) for prefix in _CORE_PREFIXES)
        is_adapters = _is_under(module, "policy.adapters")

        for dep in sorted(deps):
            if is_evaluator:
                forbidden_policy = any(
                    _is_under(dep, prefix)
                    for prefix in (
                        "policy.adapters",
                        "policy.cli",
                        "policy.extensions",
                        "policy.compiler",
                    )
                )
                if forbidden_policy or _root(dep) in _FS_MODULES:
                    add_violation(
                        {
                            "type": "forbidden_dependency",
                            "source": module,
                            "target": dep,
                            "message": "evaluator must remain pure and cannot import adapters, CLI, extensions, compiler, or filesystem/database modules",
                        }
                    )
            if is_compiler:
                if _is_under(dep, "policy.adapters") or _root(dep) in _COMPILER_FS_MODULES:
                    add_violation(
                        {
                            "type": "forbidden_dependency",
                            "source": module,
                            "target": dep,
                            "message": "compiler cannot import adapters or filesystem/database modules",
                        }
                    )
            if is_core and _is_under(dep, "policy.extensions"):
                add_violation(
                    {
                        "type": "forbidden_dependency",
                        "source": module,
                        "target": dep,
                        "message": "core modules cannot import extension loader implementation",
                    }
                )
            if is_adapters and _is_under(dep, "policy.cli"):
                add_violation(
                    {
                        "type": "forbidden_dependency",
                        "source": module,
                        "target": dep,
                        "message": "adapters cannot depend on CLI",
                    }
                )

    graph: Dict[str, Set[str]] = {module: set() for module in known}
    for source, deps in raw_deps.items():
        for dep in deps:
            _add_internal_edge(source, dep, known, graph)

    for cycle in _find_cycles(graph):
        add_violation(
            {
                "type": "dependency_cycle",
                "source": cycle[0] if cycle else "",
                "cycle": cycle,
                "message": "cyclic module dependency detected: " + " -> ".join(cycle),
            }
        )

    return violations


from ..domain.errors import PolicyError
