import argparse
import json
import sys
from pathlib import Path


def _read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _normalize_plugin_ref(ref, config_dir: Path):
    if not isinstance(ref, str):
        return ref
    if ":" not in ref:
        return ref
    left, right = ref.rsplit(":", 1)
    if left.endswith(".py") or "/" in left:
        path = Path(left).expanduser()
        if not path.is_absolute():
            path = (config_dir / path).resolve()
        return "%s:%s" % (path, right)
    return ref


def _prepare_section(section, config_dir: Path):
    if not isinstance(section, dict):
        raise ValueError("config source/target must be objects")
    section["plugin"] = _normalize_plugin_ref(
        section.get("plugin"), config_dir
    )
    options = section.get("options")
    if options is None:
        options = {}
    if not isinstance(options, dict):
        raise ValueError("plugin options must be an object")
    options = dict(options)
    if "path" in options and isinstance(options["path"], str):
        path = Path(options["path"]).expanduser()
        if not path.is_absolute():
            path = (config_dir / path).resolve()
        options["path"] = str(path)
    section["options"] = options
    return section


def _cmd_check(_args):
    from synccore.core.architecture import check_architecture

    result = check_architecture()
    print("Module dependency direction:")
    for line in result["directions"]:
        print("  " + line)

    for error in result.get("parse_errors", []):
        print("PARSE_ERROR: " + error)
    for source, dep, source_layer, dep_layer in result.get("violations", []):
        print(
            "VIOLATION: %s -> %s (%s -> %s not allowed)"
            % (source, dep, source_layer, dep_layer)
        )
    for cycle in result.get("cycles", []):
        print("CYCLE: " + " -> ".join(cycle))

    if result["ok"]:
        print(
            "OK: architecture check passed (%d modules, %d internal edges)"
            % (result["module_count"], result["edge_count"])
        )
        return 0
    return 1


def _cmd_migrate(args):
    from synccore.contracts.fsutil import atomic_write_text
    from synccore.core.config import migrate_config

    raw = _read_json(args.input)
    migrated = migrate_config(raw)
    text = json.dumps(
        migrated, ensure_ascii=False, sort_keys=True, indent=2
    ) + "\n"
    atomic_write_text(Path(args.output), text)
    print("wrote migrated config: %s" % args.output)
    return 0


def _cmd_run(args):
    from synccore.cli.composition import build_registry
    from synccore.contracts.errors import ConfigError
    from synccore.core.config import migrate_config
    from synccore.core.runner import run_once
    from synccore.storage.state_store import StateStore

    config_path = Path(args.config).expanduser().resolve()
    raw = _read_json(config_path)
    config = migrate_config(raw)

    if not isinstance(config, dict):
        raise ConfigError("migrated config must be an object")
    task_id = config.get("task_id")
    if task_id is None or str(task_id) == "":
        raise ConfigError("config requires task_id")
    task_id = str(task_id)

    config_dir = config_path.parent
    if "source" not in config or "target" not in config:
        raise ConfigError("v2 config requires source and target sections")
    _prepare_section(config["source"], config_dir)
    _prepare_section(config["target"], config_dir)

    store = StateStore(args.state)
    existing = store.get_task(task_id)
    if existing.get("status") == "done":
        print("task %s: already done (no-op)" % task_id)
        return 0

    try:
        registry = build_registry()
        source = registry.create_source(
            config["source"].get("plugin"),
            config["source"].get("options") or {},
        )
        target = registry.create_target(
            config["target"].get("plugin"),
            config["target"].get("options") or {},
        )
    except Exception as exc:
        message = "%s: %s" % (type(exc).__name__, exc)
        try:
            store.transition(task_id, "failed", error=message)
        except Exception:
            pass
        print("task %s: failed: %s" % (task_id, message), file=sys.stderr)
        return 1

    rc = run_once(config, source, target, store)
    state = store.get_task(task_id)
    if rc == 0:
        print("task %s: %s" % (task_id, state.get("status")))
    elif rc == 2:
        checkpoint = state.get("checkpoint") or {}
        print(
            "task %s: fault injected at checkpoint %s; rerun to resume"
            % (task_id, checkpoint.get("position")),
            file=sys.stderr,
        )
    else:
        print(
            "task %s: failed: %s" % (task_id, state.get("error")),
            file=sys.stderr,
        )
    return rc


def build_parser():
    parser = argparse.ArgumentParser(prog="synccore")
    subparsers = parser.add_subparsers(dest="command")

    check = subparsers.add_parser(
        "check-architecture", help="scan imports and validate module layering"
    )
    check.set_defaults(func=_cmd_check)

    run = subparsers.add_parser("run", help="run one synchronization task")
    run.add_argument("--config", required=True)
    run.add_argument("--state", required=True)
    run.add_argument("--once", action="store_true")
    run.set_defaults(func=_cmd_run)

    migrate = subparsers.add_parser(
        "migrate-config",
        aliases=["migrate"],
        help="migrate a config file to the current schema",
    )
    migrate.add_argument("--input", "--config", dest="input", required=True)
    migrate.add_argument("--output", required=True)
    migrate.set_defaults(func=_cmd_migrate)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "func"):
        parser.print_help()
        return 1
    try:
        return int(args.func(args))
    except Exception as exc:
        print("error: %s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        return 1
