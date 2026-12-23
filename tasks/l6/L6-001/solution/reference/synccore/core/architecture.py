import ast
from pathlib import Path

LAYERS = ("contracts", "core", "storage", "adapters", "plugins", "cli")

ALLOWED_LAYER_DEPS = {
    "contracts": {"contracts"},
    "core": {"core", "contracts"},
    "storage": {"storage", "contracts"},
    "adapters": {"adapters", "contracts"},
    "plugins": {"plugins", "contracts"},
    "cli": {"cli", "contracts", "core", "storage", "adapters", "plugins"},
}

DIRECTION_LINES = [
    "contracts <- core, storage, adapters, plugins",
    "core, storage, adapters, plugins <- cli (composition root)",
]


def _module_name(path: Path, root: Path) -> str:
    rel = path.relative_to(root)
    parts = list(rel.parts)
    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    else:
        parts[-1] = parts[-1][:-3]
    if parts:
        return "synccore." + ".".join(parts)
    return "synccore"


def _layer_of(module: str):
    if not module.startswith("synccore"):
        return None
    parts = module.split(".")
    if len(parts) >= 2 and parts[1] in LAYERS:
        return parts[1]
    return "cli"


def _resolve_relative(module_name, is_package, level, imported_module):
    if is_package:
        package_parts = module_name.split(".")
    else:
        package_parts = module_name.split(".")[:-1]
    ascend = max(level - 1, 0)
    if ascend:
        package_parts = package_parts[:-ascend] if ascend <= len(package_parts) else []
    parts = list(package_parts)
    if imported_module:
        parts.extend(imported_module.split("."))
    return ".".join(parts)


def _imports_for_file(path: Path, module_name: str, is_package: bool):
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except SyntaxError as exc:
        return set(), "%s:%s: %s" % (path, exc.lineno, exc.msg)

    deps = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("synccore"):
                    deps.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = _resolve_relative(
                    module_name, is_package, node.level, node.module
                )
            else:
                base = node.module or ""
            if base.startswith("synccore"):
                deps.add(base)
            for alias in node.names:
                if alias.name == "*":
                    continue
                candidate = base + "." + alias.name if base else alias.name
                if candidate.startswith("synccore"):
                    deps.add(candidate)
    return deps, None


def _find_cycles(graph):
    color = {}
    stack = []
    cycles = []
    seen = set()

    def visit(node):
        color[node] = 1
        stack.append(node)
        for nxt in sorted(graph.get(node, set())):
            if nxt not in graph:
                continue
            state = color.get(nxt, 0)
            if state == 0:
                visit(nxt)
            elif state == 1:
                try:
                    start = stack.index(nxt)
                except ValueError:
                    start = 0
                cycle = tuple(stack[start:] + [nxt])
                if cycle not in seen:
                    seen.add(cycle)
                    cycles.append(cycle)
        stack.pop()
        color[node] = 2

    for node in sorted(graph):
        if color.get(node, 0) == 0:
            visit(node)
    return cycles


def check_architecture():
    root = Path(__file__).resolve().parents[1]
    files = sorted(
        path
        for path in root.rglob("*.py")
        if "__pycache__" not in path.parts
    )

    module_files = {}
    package_flags = {}
    for path in files:
        module_name = _module_name(path, root)
        module_files[module_name] = path
        package_flags[module_name] = path.name == "__init__.py"

    all_modules = set(module_files)
    graph = {name: set() for name in all_modules}
    parse_errors = []

    for module_name, path in module_files.items():
        raw_deps, error = _imports_for_file(
            path, module_name, package_flags[module_name]
        )
        if error:
            parse_errors.append(error)
            continue
        graph[module_name] = {dep for dep in raw_deps if dep in all_modules}

    violations = []
    for source, deps in graph.items():
        source_layer = _layer_of(source)
        for dep in sorted(deps):
            dep_layer = _layer_of(dep)
            if source_layer is None or dep_layer is None:
                continue
            allowed = ALLOWED_LAYER_DEPS.get(source_layer, set())
            if dep_layer not in allowed:
                violations.append((source, dep, source_layer, dep_layer))

    cycles = _find_cycles(graph)
    edge_count = sum(len(deps) for deps in graph.values())

    return {
        "ok": not violations and not cycles and not parse_errors,
        "directions": list(DIRECTION_LINES),
        "violations": violations,
        "cycles": cycles,
        "parse_errors": parse_errors,
        "module_count": len(all_modules),
        "edge_count": edge_count,
    }
