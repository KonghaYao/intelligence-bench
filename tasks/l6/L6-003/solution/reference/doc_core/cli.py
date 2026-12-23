import argparse
import json
import sys
from pathlib import Path

from doc_core.composition import build_runtime
from doc_core.layers import run_check
from doc_core.log.codec import read_valid_prefix, record_to_operation
from doc_core.migrations.v1_to_v2 import MigrationError, migrate_file, migrate_payload, migrate_storage
from doc_core.model.document import project_operations, state_hash
from doc_core.model.operations import dedupe_operations
from doc_core.plugins.loader import discover_plugins


def _print_json(obj):
    sys.stdout.write(json.dumps(obj, sort_keys=True, ensure_ascii=False, indent=2) + "\n")


def _add_common(parser):
    parser.add_argument("--config", "-c", default=None)
    parser.add_argument("--backend", choices=["json", "sqlite"], default=None)
    parser.add_argument("--data-dir", default=None)


def _get_doc_id(args):
    value = getattr(args, "doc_id", None) or getattr(args, "doc_id_pos", None)
    if not value:
        raise ValueError("doc id is required")
    return value


def _runtime(args):
    return build_runtime(
        config_path=getattr(args, "config", None),
        backend=getattr(args, "backend", None),
        data_dir=getattr(args, "data_dir", None),
    )


def _parse_json_arg(value, label):
    if value is None:
        return {}
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise ValueError("invalid %s JSON: %s" % (label, exc))
    if not isinstance(parsed, dict):
        raise ValueError("%s must be a JSON object" % label)
    return parsed


def _build_apply_spec(args):
    raw = None
    if args.op_file:
        with open(args.op_file, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    elif args.op:
        raw = _parse_json_arg(args.op, "operation")
    else:
        if not args.kind:
            raise ValueError("--kind is required when --op/--op-file is not supplied")
        payload = _parse_json_arg(args.payload, "payload")
        if args.kind == "set_title" and args.title is not None:
            payload["title"] = args.title
        if args.block_id is not None:
            payload["block_id"] = args.block_id
        if args.text is not None:
            payload["text"] = args.text
        raw = {"kind": args.kind, "payload": payload}
    if not isinstance(raw, dict):
        raise ValueError("operation must be a JSON object")
    spec = dict(raw)
    if args.op_id:
        spec["id"] = args.op_id
    if args.replica:
        spec.setdefault("replica", args.replica)
    if args.clock is not None:
        spec["clock"] = args.clock
    if not spec.get("doc_id"):
        spec["doc_id"] = args.resolved_doc_id
    return spec


def _open_file(path):
    with open(path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError("document file must contain a JSON object")
    version = int(payload.get("format_version", 1))
    if version == 1:
        migrated = migrate_payload(payload)
        operations = migrated["operations"]
        doc_id = migrated["doc_id"]
        source_format_version = 1
    elif version == 2:
        doc_id = payload.get("doc_id")
        if not doc_id:
            raise ValueError("v2 document requires doc_id")
        raw_ops = payload.get("operations", [])
        if not isinstance(raw_ops, list):
            raise ValueError("v2 document operations must be a list")
        migrated = migrate_payload({"format_version": 2, "doc_id": doc_id, "operations": raw_ops})
        operations = migrated["operations"]
        source_format_version = 2
    else:
        raise MigrationError("unsupported document format version: %s" % version)
    state = project_operations(doc_id, operations)
    return {
        "doc_id": doc_id,
        "source_format_version": source_format_version,
        "format_version": 2,
        "operation_count": len(operations),
        "state": state,
        "state_hash": state_hash(state),
    }


def _dispatch(args):
    command = args.command
    if command == "check-layers":
        code, report = run_check()
        sys.stdout.write(report + "\n")
        return code
    if command in ("open", "query", "status"):
        if getattr(args, "file", None):
            _print_json(_open_file(args.file))
            return 0
        doc_id = _get_doc_id(args)
        rt = _runtime(args)
        status = rt.engine.status(doc_id)
        _print_json(status)
        return 0
    if command == "init":
        doc_id = _get_doc_id(args)
        rt = _runtime(args)
        result = rt.engine.init_document(doc_id, args.format_version)
        _print_json(result)
        return 0
    if command == "apply":
        doc_id = _get_doc_id(args)
        args.resolved_doc_id = doc_id
        spec = _build_apply_spec(args)
        rt = _runtime(args)
        result = rt.engine.apply_operation(doc_id, spec)
        _print_json(result)
        return 0
    if command == "snapshot":
        doc_id = _get_doc_id(args)
        rt = _runtime(args)
        snapshot = rt.engine.snapshot(doc_id)
        _print_json({
            "doc_id": doc_id,
            "state_hash": snapshot["state_hash"],
            "through_count": snapshot["through_count"],
            "snapshot": snapshot,
        })
        return 0
    if command == "compact":
        doc_id = _get_doc_id(args)
        rt = _runtime(args)
        _print_json(rt.engine.compact(doc_id))
        return 0
    if command == "recover":
        doc_id = _get_doc_id(args)
        rt = _runtime(args)
        _print_json(rt.log.recover(rt.storage, doc_id))
        return 0
    if command in ("sync-export", "export-batch"):
        doc_id = _get_doc_id(args)
        rt = _runtime(args)
        from doc_core.adapters.file_inbox import FileInbox
        inbox = FileInbox(args.inbox)
        result = rt.batches.export_to_transport(inbox, doc_id, source=args.replica, filename=args.filename)
        _print_json(result)
        return 0
    if command in ("sync-import", "import-batch"):
        doc_id = _get_doc_id(args)
        rt = _runtime(args)
        from doc_core.adapters.file_inbox import FileInbox
        inbox = FileInbox(args.inbox)
        result = rt.batches.import_from_transport(inbox, doc_id, filename=args.batch)
        _print_json(result)
        return 0
    if command in ("migrate", "migrate-doc"):
        if args.input:
            migrated, data = migrate_file(args.input, args.output)
            if args.output:
                _print_json({
                    "input": args.input,
                    "output": args.output,
                    "format_version": migrated["format_version"],
                    "doc_id": migrated["doc_id"],
                    "operation_count": len(migrated["operations"]),
                    "state_hash": migrated["state_hash"],
                })
            else:
                sys.stdout.write(data.decode("utf-8"))
            return 0
        if args.doc_id:
            rt = _runtime(args)
            result = migrate_storage(rt.storage, rt.log, args.doc_id)
            _print_json(result)
            return 0
        raise ValueError("migrate requires an input file or --doc-id")
    if command == "replay":
        if not args.log_file:
            raise ValueError("replay requires --log-file")
        data = Path(args.log_file).read_bytes()
        records, _, discarded, error = read_valid_prefix(data)
        doc_id = args.doc_id or "legacy-document"
        operations = []
        for index, record in enumerate(records):
            operations.append(record_to_operation(record, default_doc_id=doc_id, default_clock=index + 1))
        operations = dedupe_operations(operations)
        state = project_operations(doc_id, operations)
        _print_json({
            "doc_id": doc_id,
            "operation_count": len(operations),
            "discarded_bytes": discarded,
            "error": error,
            "state": state,
            "state_hash": state_hash(state),
        })
        return 0
    if command == "export":
        doc_id = _get_doc_id(args)
        rt = _runtime(args)
        snapshot = rt.engine.snapshot(doc_id)
        plugin_paths = []
        for source in rt.config.get("plugin_sources", []):
            if source.get("enabled", True):
                plugin_paths.append(source["path"])
        for path in args.plugin_dir or []:
            plugin_paths.append(str(Path(path).expanduser().resolve()))
        registry = discover_plugins(plugin_paths)
        if not registry:
            raise ValueError("no exporter plugins discovered")
        selected_name = args.exporter
        if not selected_name:
            if len(registry) != 1:
                raise ValueError("multiple exporters found; use --exporter")
            selected_name = sorted(registry.keys())[0]
        if selected_name not in registry:
            raise ValueError("exporter plugin not found: %s" % selected_name)
        plugin_entry = registry[selected_name]
        plugin = plugin_entry["plugin"]
        if hasattr(plugin, "export"):
            output = plugin.export(snapshot)
        elif callable(plugin):
            output = plugin(snapshot)
        else:
            raise ValueError("exporter plugin has no export method")
        if isinstance(output, bytes):
            output = output.decode("utf-8")
        elif not isinstance(output, str):
            output = json.dumps(output, sort_keys=True, ensure_ascii=False, indent=2)
        if args.output:
            path = Path(args.output)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(output, encoding="utf-8")
            _print_json({"doc_id": doc_id, "exporter": selected_name, "output": str(path), "bytes": len(output.encode("utf-8"))})
        else:
            sys.stdout.write(output)
            if not output.endswith("\n"):
                sys.stdout.write("\n")
        return 0
    raise ValueError("unknown command: %s" % command)


def _build_parser():
    parser = argparse.ArgumentParser(prog="python -m doc_core")
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check-layers")
    check.set_defaults(command="check-layers")

    init = sub.add_parser("init")
    _add_common(init)
    init.add_argument("--doc-id", dest="doc_id")
    init.add_argument("doc_id_pos", nargs="?")
    init.add_argument("--format-version", type=int, default=2)

    open_p = sub.add_parser("open", aliases=["query", "status"])
    _add_common(open_p)
    open_p.add_argument("--doc-id", dest="doc_id")
    open_p.add_argument("doc_id_pos", nargs="?")
    open_p.add_argument("--file")

    apply_p = sub.add_parser("apply")
    _add_common(apply_p)
    apply_p.add_argument("--doc-id", required=True)
    apply_p.add_argument("--op-id")
    apply_p.add_argument("--replica", default="local")
    apply_p.add_argument("--clock", type=int)
    apply_p.add_argument("--kind")
    apply_p.add_argument("--payload")
    apply_p.add_argument("--title")
    apply_p.add_argument("--block-id")
    apply_p.add_argument("--text")
    apply_p.add_argument("--op")
    apply_p.add_argument("--op-file")

    snapshot = sub.add_parser("snapshot")
    _add_common(snapshot)
    snapshot.add_argument("--doc-id", dest="doc_id")
    snapshot.add_argument("doc_id_pos", nargs="?")

    compact = sub.add_parser("compact")
    _add_common(compact)
    compact.add_argument("--doc-id", dest="doc_id")
    compact.add_argument("doc_id_pos", nargs="?")

    recover = sub.add_parser("recover")
    _add_common(recover)
    recover.add_argument("--doc-id", dest="doc_id")
    recover.add_argument("doc_id_pos", nargs="?")

    sync_export = sub.add_parser("sync-export", aliases=["export-batch"])
    _add_common(sync_export)
    sync_export.add_argument("--doc-id", dest="doc_id")
    sync_export.add_argument("doc_id_pos", nargs="?")
    sync_export.add_argument("--inbox", required=True)
    sync_export.add_argument("--replica", default="local")
    sync_export.add_argument("--filename")

    sync_import = sub.add_parser("sync-import", aliases=["import-batch"])
    _add_common(sync_import)
    sync_import.add_argument("--doc-id", dest="doc_id")
    sync_import.add_argument("doc_id_pos", nargs="?")
    sync_import.add_argument("--inbox", required=True)
    sync_import.add_argument("--batch")

    migrate = sub.add_parser("migrate", aliases=["migrate-doc"])
    _add_common(migrate)
    migrate.add_argument("input", nargs="?")
    migrate.add_argument("--doc-id")
    migrate.add_argument("--output", "-o")

    replay = sub.add_parser("replay")
    replay.add_argument("--log-file", required=True)
    replay.add_argument("--doc-id", default=None)

    export_p = sub.add_parser("export")
    _add_common(export_p)
    export_p.add_argument("--doc-id", dest="doc_id")
    export_p.add_argument("doc_id_pos", nargs="?")
    export_p.add_argument("--exporter")
    export_p.add_argument("--plugin-dir", action="append")
    export_p.add_argument("--output", "-o")

    return parser


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return _dispatch(args)
    except (ValueError, MigrationError, FileNotFoundError) as exc:
        sys.stderr.write("error: %s\n" % exc)
        return 1
    except KeyboardInterrupt:
        sys.stderr.write("error: interrupted\n")
        return 1
