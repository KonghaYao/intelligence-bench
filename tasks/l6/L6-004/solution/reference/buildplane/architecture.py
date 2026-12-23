from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple


@dataclass
class ArchitectureReport:
    dependencies: Dict[str, List[str]]
    cycles: List[List[str]] = field(default_factory=list)
    violations: List[str] = field(default_factory=list)


def _module_name(path: Path, root: Path) -> Tuple[str, bool]:
    rel = path.relative_to(root)
    parts = list(rel.with_suffix("").parts)
    is_package = bool(parts and parts[-1] == "__init__")
    if is_package:
        parts = parts[:-1]
    return ".".join(["buildplane"] + parts), is_package


def _is_buildplane(name: str) -> bool:
    return name == "buildplane" or name.startswith("buildplane.")


def _import_targets(path: Path, module: str, is_package: bool, known: Set[str]) -> Set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    deps: Set[str] = set()

    def add(name: Optional[str]) -> None:
        if name and _is_buildplane(name) and name != module:
            deps.add(name)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            base_parts: Optional[List[str]] = None
            if node.level > 0:
                current_parts = module.split(".")
                package_parts = current_parts if is_package else current_parts[:-1]
                up = node.level - 1
                if up > len(package_parts):
                    continue
                base_parts = list(package_parts[: len(package_parts) - up]) if up else list(package_parts)
                if node.module:
                    base_parts.extend(node.module.split("."))
            elif node.module and _is_buildplane(node.module):
                base_parts = node.module.split(".")

            if not base_parts:
                continue
            base = ".".join(base_parts)
            if node.level == 0 or node.module:
                add(base)
            for alias in node.names:
                if alias.name == "*":
                    continue
                candidate = base + "." + alias.name
                if candidate in known:
                    add(candidate)

    return deps


def _find_cycles(graph: Dict[str, Set[str]]) -> List[List[str]]:
    index_counter = [0]
    stack: List[str] = []
    on_stack: Set[str] = set()
    indices: Dict[str, int] = {}
    lowlink: Dict[str, int] = {}
    result: List[List[str]] = []
    nodes = sorted(graph)

    def strongconnect(node: str) -> None:
        indices[node] = index_counter[0]
        lowlink[node] = index_counter[0]
        index_counter[0] += 1
        stack.append(node)
        on_stack.add(node)

        for dep in sorted(graph.get(node, set())):
            if dep not in graph:
                continue
            if dep not in indices:
                strongconnect(dep)
                lowlink[node] = min(lowlink[node], lowlink[dep])
            elif dep in on_stack:
                lowlink[node] = min(lowlink[node], indices[dep])

        if lowlink[node] == indices[node]:
            component: List[str] = []
            while True:
                item = stack.pop()
                on_stack.remove(item)
                component.append(item)
                if item == node:
                    break
            if len(component) > 1:
                result.append(sorted(component))

    for node in nodes:
        if node not in indices:
            strongconnect(node)
    return sorted(result)


def _layer(module: str) -> str:
    parts = module.split(".")
    if len(parts) < 2:
        return ""
    return parts[1]


def _layer_violations(graph: Dict[str, Set[str]], modules: Dict[str, Path]) -> List[str]:
    violations: List[str] = []
    for source in sorted(graph):
        src_layer = _layer(source)
        for target in sorted(graph[source]):
            if not _is_buildplane(target):
                continue
            tgt_layer = _layer(target)

            allowed: Optional[Set[str]] = None
            if src_layer == "domain":
                allowed = {"domain"}
            elif src_layer == "ports":
                allowed = {"domain", "ports"}
            elif src_layer in ("coordinator", "gc"):
                allowed = {"domain", "ports", "observability", src_layer}
            elif src_layer == "api":
                allowed = {"domain", "ports", "coordinator", "gc", "observability", "api"}
            elif src_layer == "scheduler":
                allowed = {"domain", "ports", "scheduler", "observability"}
            elif src_layer == "observability":
                allowed = {"observability"}
            elif src_layer in ("store", "queue", "adapters", "plugins"):
                forbidden = {"coordinator", "gc", "api", "cli", "__main__"}
                if tgt_layer in forbidden:
                    violations.append(f"{source} -> {target}: concrete adapter may not depend on {tgt_layer}")
                continue

            if allowed is not None and tgt_layer not in allowed:
                violations.append(f"{source} -> {target}: layer {src_layer} may not depend on {tgt_layer}")
    return violations


def check_architecture(package_dir: Optional[Path] = None) -> ArchitectureReport:
    root = package_dir or Path(__file__).resolve().parent
    files = sorted(p for p in root.rglob("*.py") if "__pycache__" not in p.parts)
    modules: Dict[str, Path] = {}
    package_flags: Dict[str, bool] = {}
    for path in files:
        name, is_package = _module_name(path, root)
        modules[name] = path
        package_flags[name] = is_package

    known = set(modules)
    graph: Dict[str, Set[str]] = {}
    for name, path in modules.items():
        try:
            graph[name] = _import_targets(path, name, package_flags[name], known)
        except SyntaxError as exc:
            graph[name] = set()
            target = f"{path}:{exc.lineno}"
            graph.setdefault(target, set())
    cycles = _find_cycles(graph)
    violations = _layer_violations(graph, modules)
    dependencies = {name: sorted(deps) for name, deps in sorted(graph.items())}
    return ArchitectureReport(dependencies=dependencies, cycles=cycles, violations=violations)


def format_report(report: ArchitectureReport) -> str:
    lines: List[str] = ["Dependency graph (module -> dependencies):"]
    for module, deps in sorted(report.dependencies.items()):
        if deps:
            lines.append(f"  {module} -> " + ", ".join(deps))
        else:
            lines.append(f"  {module} -> (none)")
    if report.cycles:
        lines.append("Cycles:")
        for cycle in report.cycles:
            lines.append("  " + " | ".join(cycle))
    else:
        lines.append("Cycles: none")
    if report.violations:
        lines.append("Violations:")
        for violation in report.violations:
            lines.append("  " + violation)
    else:
        lines.append("Violations: none")
    lines.append("Architecture check: " + ("FAILED" if report.cycles or report.violations else "OK"))
    return chr(10).join(lines)
