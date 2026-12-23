import json

from .errors import GraphSpecError


def _fail(code, message):
    raise GraphSpecError(code, message)


def _is_module_name(value):
    if not isinstance(value, str) or not value or value != value.strip():
        return False
    parts = value.split(".")
    return all(part and part.isidentifier() for part in parts)


def _is_positive_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def load_graph_file(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        _fail("INVALID_GRAPH", "cannot read graph JSON: {}".format(exc))
    return parse_graph(data)


def parse_graph(data):
    if not isinstance(data, dict):
        _fail("INVALID_GRAPH", "graph root must be an object")

    project = data.get("project")
    if not isinstance(project, str) or not project.strip():
        _fail("INVALID_GRAPH", "project must be a non-empty string")

    modules_raw = data.get("modules")
    if not isinstance(modules_raw, list) or not modules_raw:
        _fail("INVALID_GRAPH", "modules must be a non-empty array")

    modules = {}
    for index, item in enumerate(modules_raw):
        if not isinstance(item, dict):
            _fail("INVALID_GRAPH", "modules[{}] must be an object".format(index))

        module_id = item.get("id")
        if not _is_module_name(module_id):
            _fail("INVALID_GRAPH", "modules[{}].id is not a valid dotted module name".format(index))
        if module_id in modules:
            _fail("INVALID_GRAPH", "duplicate module id: {}".format(module_id))

        imports = item.get("imports")
        if not isinstance(imports, list) or any(not isinstance(value, str) for value in imports):
            _fail("INVALID_GRAPH", "module {} imports must be an array of strings".format(module_id))

        owner = item.get("owner")
        if not isinstance(owner, str) or not owner.strip():
            _fail("INVALID_GRAPH", "module {} owner must be a non-empty string".format(module_id))

        loc = item.get("loc")
        if not _is_positive_int(loc):
            _fail("INVALID_GRAPH", "module {} loc must be a positive integer".format(module_id))

        has_move_to = "move_to" in item
        move_to = item.get("move_to") if has_move_to else None
        if has_move_to and not isinstance(move_to, str):
            _fail("INVALID_GRAPH", "module {} move_to must be a string".format(module_id))

        modules[module_id] = {
            "id": module_id,
            "imports": list(imports),
            "owner": owner,
            "loc": loc,
            "move_to": move_to,
            "has_move_to": has_move_to,
        }

    known_ids = set(modules)
    unknown_imports = set()
    for module_id in sorted(modules):
        for imported in modules[module_id]["imports"]:
            if imported not in known_ids:
                unknown_imports.add(imported)
    if unknown_imports:
        _fail(
            "UNKNOWN_MODULE",
            "imports reference unknown modules: {}".format(", ".join(sorted(unknown_imports))),
        )

    declared_movers = sorted(
        module_id for module_id in modules if modules[module_id]["has_move_to"]
    )
    if not declared_movers:
        _fail("NO_MOVE_TARGETS", "no module declares move_to")

    destination_owner = {}
    for module_id in declared_movers:
        destination = modules[module_id]["move_to"]
        if not destination.strip():
            _fail("DESTINATION_CONFLICT", "module {} has an empty move_to".format(module_id))
        if destination == module_id:
            _fail(
                "DESTINATION_CONFLICT",
                "module {} moves to its existing id".format(module_id),
            )
        if destination in known_ids:
            _fail(
                "DESTINATION_CONFLICT",
                "destination {} conflicts with an existing module id".format(destination),
            )
        if destination in destination_owner:
            _fail(
                "DESTINATION_CONFLICT",
                "modules {} and {} share destination {}".format(
                    destination_owner[destination], module_id, destination
                ),
            )
        if not _is_module_name(destination):
            _fail(
                "INVALID_GRAPH",
                "module {} has invalid destination {}".format(module_id, destination),
            )
        destination_owner[destination] = module_id

    return {
        "project": project,
        "modules": modules,
        "movable": declared_movers,
    }
