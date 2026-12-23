import ast
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple


KNOWN_CATEGORIES = {
    "domain", "ports", "ingestion", "rating", "ledger", "quota",
    "audit", "adapters", "infrastructure", "cli", "boundaries", "__main__",
}

ALLOWED = {
    "domain": {"domain"},
    "ports": {"ports", "domain"},
    "ingestion": {"ingestion", "domain", "ports"},
    "rating": {"rating", "domain", "ports"},
    "ledger": {"ledger", "domain", "ports"},
    "quota": {"quota", "domain", "ports"},
    "audit": {"audit", "domain", "ports"},
    "adapters": {"adapters", "infrastructure", "domain", "ports"},
    "infrastructure": {"infrastructure", "adapters", "domain", "ports"},
    "cli": KNOWN_CATEGORIES | {"boundaries"},
    "boundaries": {"boundaries"},
    "__main__": {"cli"},
}


def _module_info(root: Path, path: Path) -> Tuple[str, List[str]]:
    rel = path.relative_to(root)
    package_parts = ["billing"] + list(rel.parts[:-1])
    stem_parts = list(rel.parts[:-1])
    if path.name != "__init__.py":
        stem_parts.append(path.stem)
    module = ".".join(["billing"] + stem_parts) if stem_parts else "billing"
    return module, package_parts


def _module_category(root: Path, path: Path) -> str:
    rel = path.relative_to(root)
    parts = list(rel.parts)
    if len(parts) == 1:
        if path.name == "__init__.py":
            return "__root__"
        return path.stem
    return parts[0]


def _raw_targets(path: Path, root: Path) -> List[str]:
    module, package_parts = _module_info(root, path)
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (SyntaxError, UnicodeDecodeError):
        return []
    targets: List[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "billing" or alias.name.startswith("billing."):
                    targets.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            base_parts: List[str] = []
            if node.level and node.level > 0:
                base_parts = list(package_parts)
                pops = node.level - 1
                for _ in range(pops):
                    if len(base_parts) > 1:
                        base_parts.pop()
                if node.module:
                    base_parts.extend(node.module.split("."))
            elif node.module and (node.module == "billing" or node.module.startswith("billing.")):
                base_parts = node.module.split(".")
            if not base_parts:
                continue
            base_name = ".".join(base_parts)
            if base_name == "billing" or base_name.startswith("billing."):
                targets.append(base_name)
            for alias in node.names:
                if alias.name != "*":
                    candidate = base_name + "." + alias.name
                    if candidate == "billing" or candidate.startswith("billing."):
                        targets.append(candidate)
    return targets


def _nearest_module(target: str, modules: Set[str]) -> Optional[str]:
    current = target
    while current and current != "billing":
        if current in modules:
            return current
        if "." not in current:
            break
        current = current.rsplit(".", 1)[0]
    if current == "billing" and "billing" in modules:
        return "billing"
    return None


def _find_cycles(graph: Dict[str, Set[str]]) -> List[List[str]]:
    state: Dict[str, int] = {}
    stack: List[str] = []
    cycles: List[List[str]] = []
    seen: Set[Tuple[str, ...]] = set()

    def dfs(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for dep in sorted(graph.get(node, set())):
            dep_state = state.get(dep, 0)
            if dep_state == 0:
                dfs(dep)
            elif dep_state == 1:
                if dep in stack:
                    index = stack.index(dep)
                    cycle = stack[index:] + [dep]
                    key = tuple(sorted(set(cycle)))
                    if key not in seen:
                        seen.add(key)
                        cycles.append(cycle)
        stack.pop()
        state[node] = 2

    for node in sorted(set(graph.keys()) | {d for deps in graph.values() for d in deps}):
        if state.get(node, 0) == 0:
            dfs(node)
    return cycles


def run_check(root: Optional[Path] = None) -> int:
    package_root = root or Path(__file__).resolve().parent
    files = sorted(package_root.rglob("*.py"))
    module_names: Set[str] = set()
    file_info: Dict[Path, Tuple[str, str]] = {}
    for path in files:
        module_name, _ = _module_info(package_root, path)
        category = _module_category(package_root, path)
        module_names.add(module_name)
        file_info[path] = (module_name, category)
    full_edges: Dict[str, Set[str]] = {name: set() for name in module_names}
    top_edges: Dict[str, Set[str]] = {}
    violations: List[str] = []
    for path in files:
        current_module, current_category = file_info[path]
        if current_category == "__root__":
            continue
        top_edges.setdefault(current_category, set())
        raw_targets = _raw_targets(path, package_root)
        for raw in raw_targets:
            parts = raw.split(".")
            if len(parts) >= 2 and parts[0] == "billing":
                top_target = parts[1]
                if top_target and top_target != current_category:
                    top_edges[current_category].add(top_target)
            resolved = _nearest_module(raw, module_names)
            if resolved and resolved != current_module:
                full_edges.setdefault(current_module, set()).add(resolved)
    for category, deps in sorted(top_edges.items()):
        if category not in KNOWN_CATEGORIES:
            allowed = {category}
        else:
            allowed = ALLOWED.get(category, {category})
        for dep in sorted(deps):
            if dep not in allowed:
                if category == "domain" and dep in {"adapters", "infrastructure", "cli"}:
                    violations.append("domain reverse-imports infrastructure: domain -> %s" % dep)
                elif category == "ledger" and dep in {"rating", "ingestion"}:
                    violations.append("ledger depends on concrete %s implementation: ledger -> %s" % (dep, dep))
                else:
                    violations.append("disallowed dependency: %s -> %s" % (category, dep))
    cycles = _find_cycles(full_edges)
    print("Dependency graph (top-level):")
    nodes = sorted(set(top_edges.keys()) | {d for deps in top_edges.values() for d in deps} | KNOWN_CATEGORIES)
    for node in nodes:
        deps = sorted(top_edges.get(node, set()))
        print("  %s -> %s" % (node, ", ".join(deps) if deps else "(none)"))
    if violations:
        print("Boundary violations:")
        for violation in sorted(set(violations)):
            print("  - " + violation)
    if cycles:
        print("Dependency cycles:")
        for cycle in cycles:
            print("  - " + " -> ".join(cycle))
    if violations or cycles:
        print("Boundary check failed")
        return 1
    print("Boundary check passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(run_check())
