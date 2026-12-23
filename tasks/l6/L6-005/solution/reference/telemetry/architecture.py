"""Architecture guard: core import isolation, dependency cycles, and manifests."""

import ast
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from . import manifest as manifest_module


def _module_name(root: Path, path: Path) -> str:
    rel = path.relative_to(root)
    parts = list(rel.parts)
    if parts[-1] == "__init__.py":
        parts = parts[:-1]
        if not parts:
            return "telemetry"
        return "telemetry." + ".".join(parts)
    filename = parts[-1][:-3]
    parts = parts[:-1] + [filename]
    return "telemetry." + ".".join(parts)


def _resolve_imports(path: Path, module_name: str, known: Set[str]) -> Tuple[List[str], List[str]]:
    edges: List[str] = []
    forbidden: List[str] = []
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except Exception:
        return edges, ["cannot parse %s" % path]

    def add_candidate(candidate: str) -> None:
        if candidate in known and candidate != module_name and candidate not in edges:
            edges.append(candidate)

    is_package = path.name == "__init__.py"
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.name
                if name == "plugins" or name.startswith("plugins."):
                    forbidden.append("core module %s imports concrete plugin module %s" % (module_name, name))
                if name == "telemetry" or name.startswith("telemetry."):
                    add_candidate(name)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level == 0:
                base = module
            else:
                current_parts = module_name.split(".")
                package_parts = current_parts if is_package else current_parts[:-1]
                trim = node.level - 1
                if trim > 0:
                    package_parts = package_parts[:-trim] if trim <= len(package_parts) else []
                base_parts = list(package_parts)
                if module:
                    base_parts.extend(module.split("."))
                base = ".".join(base_parts)
            if base == "plugins" or base.startswith("plugins."):
                forbidden.append("core module %s imports concrete plugin module %s" % (module_name, base))
            if base:
                add_candidate(base)
            if base.startswith("telemetry") or (node.level > 0):
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    candidate = "%s.%s" % (base, alias.name) if base else alias.name
                    if candidate == "plugins" or candidate.startswith("plugins."):
                        forbidden.append("core module %s imports concrete plugin module %s" % (module_name, candidate))
                    add_candidate(candidate)
        elif isinstance(node, ast.Call):
            func = node.func
            is_import_module = False
            if isinstance(func, ast.Attribute) and func.attr == "import_module":
                is_import_module = True
            elif isinstance(func, ast.Name) and func.id == "__import__":
                is_import_module = True
            if is_import_module and node.args:
                first = node.args[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    if first.value == "plugins" or first.value.startswith("plugins."):
                        forbidden.append("core module %s dynamically imports concrete plugin %s" % (module_name, first.value))
    return edges, forbidden


def _find_cycles(graph: Dict[str, List[str]]) -> List[str]:
    colors: Dict[str, int] = {}
    stack: List[str] = []
    cycles: List[str] = []

    def visit(node: str) -> None:
        colors[node] = 1
        stack.append(node)
        for neighbor in graph.get(node, []):
            color = colors.get(neighbor, 0)
            if color == 0:
                visit(neighbor)
            elif color == 1:
                try:
                    index = stack.index(neighbor)
                    cycle = stack[index:] + [neighbor]
                    text = " -> ".join(cycle)
                    if text not in cycles:
                        cycles.append(text)
                except ValueError:
                    pass
        stack.pop()
        colors[node] = 2

    for node in sorted(graph.keys()):
        if colors.get(node, 0) == 0:
            visit(node)
    return cycles


def _find_root(explicit_root: Optional[str]) -> Path:
    if explicit_root:
        return Path(explicit_root).resolve()
    cwd = Path.cwd().resolve()
    if (cwd / "telemetry").is_dir():
        return cwd
    return Path(__file__).resolve().parent.parent


def check_project(root_path: Optional[str] = None, plugins_dir: Optional[str] = None) -> Dict[str, Any]:
    root = _find_root(root_path)
    core_dir = root / "telemetry"
    errors: List[str] = []
    if not core_dir.is_dir():
        return {"ok": False, "errors": ["core package telemetry/ not found under %s" % root], "import_graph": {}, "cycles": []}

    files = sorted(core_dir.rglob("*.py"))
    modules = {_module_name(core_dir, path): path for path in files}
    known = set(modules.keys())
    graph: Dict[str, List[str]] = {name: [] for name in modules}
    forbidden: List[str] = []
    for path in files:
        module_name = _module_name(core_dir, path)
        edges, bad = _resolve_imports(path, module_name, known)
        graph[module_name] = sorted(set(edges))
        forbidden.extend(bad)
    errors.extend(forbidden)
    cycles = _find_cycles(graph)
    for cycle in cycles:
        errors.append("dependency cycle: %s" % cycle)

    plugin_root = Path(plugins_dir).resolve() if plugins_dir else (root / "plugins")
    manifests, manifest_errors = manifest_module.discover_manifests(plugin_root)
    errors.extend(manifest_errors)

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "core_dir": str(core_dir),
        "plugins_dir": str(plugin_root),
        "manifest_count": len(manifests),
        "import_graph": graph,
        "cycles": cycles,
    }
