import ast
from pathlib import Path


LAYER_NAMES = {
    "model",
    "ports",
    "engine",
    "log",
    "sync",
    "adapters",
    "plugins",
    "migrations",
}

ALLOWED = {
    "model": {"model", "ports"},
    "ports": {"ports"},
    "engine": {"engine", "model", "ports"},
    "log": {"log", "model", "ports"},
    "sync": {"sync", "model", "ports", "log"},
    "adapters": {"adapters", "model", "ports"},
    "plugins": {"plugins", "model", "ports"},
    "migrations": {"migrations", "model", "ports", "log"},
    "composition": {
        "composition",
        "model",
        "ports",
        "engine",
        "log",
        "sync",
        "adapters",
        "plugins",
        "migrations",
    },
}


def _module_name(package_dir, file_path):
    rel = file_path.relative_to(package_dir.parent)
    parts = list(rel.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _is_package_file(file_path):
    return file_path.name == "__init__.py"


def _resolve_relative(module, is_package, level, node_module):
    if is_package:
        parts = module.split(".")
    else:
        parts = module.split(".")[:-1]
    drop = max(0, int(level) - 1)
    if drop:
        parts = parts[:-drop]
    if node_module:
        parts.extend(node_module.split("."))
    return ".".join(parts)


def _resolve_known(name, known):
    if not name:
        return None
    current = name
    while current:
        if current in known:
            return current
        if "." not in current:
            break
        current = current.rsplit(".", 1)[0]
    return None


def _extract_imports(file_path, module, known, root_name):
    targets = set()
    try:
        with open(file_path, "r", encoding="utf-8") as handle:
            tree = ast.parse(handle.read(), filename=str(file_path))
    except SyntaxError as exc:
        return targets, "syntax error in %s: %s" % (file_path, exc)
    is_package = _is_package_file(file_path)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                full = alias.name
                resolved = _resolve_known(full, known)
                if resolved:
                    targets.add(resolved)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = _resolve_relative(module, is_package, node.level, node.module)
            else:
                base = node.module or ""
            resolved = _resolve_known(base, known)
            if resolved:
                targets.add(resolved)
            for alias in node.names:
                if alias.name == "*":
                    continue
                candidate = base + "." + alias.name if base else alias.name
                resolved_alias = _resolve_known(candidate, known)
                if resolved_alias:
                    targets.add(resolved_alias)
    targets.discard(module)
    return targets, None


def layer_of(module):
    parts = module.split(".")
    if len(parts) >= 2 and parts[1] in LAYER_NAMES:
        return parts[1]
    return "composition"


def _find_cycles(graph):
    state = {}
    stack = []
    cycles = []

    def visit(node):
        state[node] = 1
        stack.append(node)
        for nxt in sorted(graph.get(node, [])):
            if state.get(nxt, 0) == 0:
                visit(nxt)
            elif state.get(nxt) == 1:
                try:
                    index = stack.index(nxt)
                except ValueError:
                    index = 0
                cycle = stack[index:] + [nxt]
                signature = tuple(cycle)
                if signature not in [tuple(item) for item in cycles]:
                    cycles.append(cycle)
        stack.pop()
        state[node] = 2

    for node in sorted(graph):
        if state.get(node, 0) == 0:
            visit(node)
    return cycles


def analyze(package_dir=None):
    package_dir = Path(package_dir or Path(__file__).resolve().parent)
    root_name = package_dir.name
    files = sorted(package_dir.rglob("*.py"))
    modules = {}
    for path in files:
        modules[path] = _module_name(package_dir, path)
    known = set(modules.values())
    graph = {name: set() for name in known}
    issues = []
    for path in files:
        module = modules[path]
        targets, error = _extract_imports(path, module, known, root_name)
        if error:
            issues.append(error)
        for target in targets:
            if target.startswith(root_name):
                graph.setdefault(module, set()).add(target)
    violations = []
    for source in sorted(graph):
        source_layer = layer_of(source)
        allowed = ALLOWED.get(source_layer, ALLOWED["composition"])
        for target in sorted(graph[source]):
            target_layer = layer_of(target)
            if target_layer not in allowed:
                violations.append("%s (%s) -> %s (%s)" % (source, source_layer, target, target_layer))
    cycles = _find_cycles(graph)
    return graph, violations, cycles, issues


def format_report(graph, violations, cycles, issues):
    lines = ["Module dependency graph:"]
    for source in sorted(graph):
        deps = sorted(graph[source])
        if deps:
            lines.append("  %s -> %s" % (source, ", ".join(deps)))
        else:
            lines.append("  %s -> (none)" % source)
    if violations:
        lines.append("Layer violations:")
        for item in violations:
            lines.append("  - %s" % item)
    else:
        lines.append("Layer violations: none")
    if cycles:
        lines.append("Dependency cycles:")
        for cycle in cycles:
            lines.append("  - %s" % " -> ".join(cycle))
    else:
        lines.append("Dependency cycles: none")
    if issues:
        lines.append("Parse issues:")
        for item in issues:
            lines.append("  - %s" % item)
    return "\n".join(lines)


def run_check(package_dir=None):
    graph, violations, cycles, issues = analyze(package_dir)
    report = format_report(graph, violations, cycles, issues)
    ok = not violations and not cycles and not issues
    return 0 if ok else 1, report
