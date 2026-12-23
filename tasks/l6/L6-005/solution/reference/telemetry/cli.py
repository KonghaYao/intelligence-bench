"""Command line interface for telemetryd."""

import argparse
import hashlib
import json
import os
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .architecture import check_project
from .config import ConfigError, LoadedConfig, load_config
from .manifest import discover_manifests, validate_manifest_data
from .migrations import migrate_config
from .pipeline import PluginRuntime, Pipeline, RuntimeStartError
from .plugin_runtime import PluginProcessManager
from .queue import FileQueue
from .state import FileLogger, StatusStore


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _file_digest(path: Path) -> Optional[str]:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except Exception:
        return None


def _apply_status(
    store: StatusStore,
    queue: FileQueue,
    runtime: PluginRuntime,
    loaded: LoadedConfig,
    running: bool,
) -> Dict[str, Any]:
    snapshot = runtime.health_snapshot()
    fields = {
        "running": running,
        "pid": os.getpid() if running else None,
        "active_config_hash": loaded.config_hash,
        "active_revision": loaded.config.get("revision"),
        "active_config_path": loaded.path,
        "plugins_dir": loaded.config.get("plugins_dir"),
        "active_plugins": snapshot["plugins"],
        "degraded_plugins": snapshot["degraded"],
        "queue_size": queue.size(),
        "queue_limit": queue.limit,
    }
    return store.update(**fields)


def command_check_architecture(args: argparse.Namespace) -> int:
    result = check_project(args.root, args.plugins_dir)
    _print_json(result)
    return 0 if result.get("ok") else 1


def command_validate(args: argparse.Namespace) -> int:
    errors: List[str] = []
    config_path = args.config or args.config_positional
    if args.manifest:
        manifest_path = Path(args.manifest)
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append("cannot read manifest %s: %s" % (manifest_path, exc))
        else:
            local_errors = validate_manifest_data(data, manifest_path.parent)
            errors.extend("%s: %s" % (manifest_path, item) for item in local_errors)
    elif config_path:
        try:
            loaded = load_config(config_path, plugins_dir_override=args.plugins_dir, validate_plugins=True)
        except ConfigError as exc:
            errors.append(str(exc))
            loaded = None
        if loaded is not None:
            _print_json({"ok": True, "config_hash": loaded.config_hash, "plugins": sorted(loaded.manifests.keys())})
            return 0
    else:
        plugins_dir = args.plugins_dir or "plugins"
        manifests, manifest_errors = discover_manifests(Path(plugins_dir))
        errors.extend(manifest_errors)
        if not errors:
            _print_json({"ok": True, "manifest_count": len(manifests), "plugins": sorted(item["name"] for item in manifests)})
            return 0
    _print_json({"ok": False, "errors": errors})
    return 1


def command_migrate(args: argparse.Namespace) -> int:
    path = Path(args.config)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        migrated = migrate_config(raw)
    except Exception as exc:
        _print_json({"ok": False, "error": str(exc)})
        return 1
    text = json.dumps(migrated, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.output:
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        temp = output.with_name(output.name + ".tmp")
        temp.write_text(text, encoding="utf-8")
        os.replace(str(temp), str(output))
    print(text, end="")
    return 0


def command_status(args: argparse.Namespace) -> int:
    store = StatusStore(args.state_dir)
    status = store.load_status()
    if not status:
        _print_json({"ok": False, "error": "status file not found", "state_dir": args.state_dir})
        return 1
    _print_json(status)
    return 0


def _activate_runtime(
    loaded: LoadedConfig,
    queue: FileQueue,
    store: StatusStore,
    logger: FileLogger,
    manager: PluginProcessManager,
) -> PluginRuntime:
    runtime = PluginRuntime(loaded.config, loaded.manifests, manager, logger)
    runtime.start()
    queue.set_limit(loaded.config["queue"]["max_messages"])
    return runtime


def command_run(args: argparse.Namespace) -> int:
    state_dir = Path(args.state_dir).resolve()
    state_dir.mkdir(parents=True, exist_ok=True)
    logger = FileLogger(str(state_dir))
    store = StatusStore(str(state_dir))

    try:
        loaded = load_config(args.config, plugins_dir_override=args.plugins_dir, validate_plugins=True)
    except ConfigError as exc:
        logger.error("config_rejected", reason=str(exc))
        store.record_rejection(str(exc), source="startup")
        store.update(running=False, last_start_error=str(exc))
        _print_json({"ok": False, "error": str(exc)})
        return 1

    queue = FileQueue(str(state_dir / "queue"), loaded.config["queue"]["max_messages"])
    manager = PluginProcessManager(logger=logger)
    try:
        runtime = _activate_runtime(loaded, queue, store, logger, manager)
    except Exception as exc:
        logger.error("startup_runtime_failed", error=str(exc))
        store.record_rejection(str(exc), source="startup")
        store.update(running=False, last_start_error=str(exc))
        _print_json({"ok": False, "error": str(exc)})
        return 1

    pipeline = Pipeline(queue, runtime, store, logger)
    active_loaded = loaded
    active_runtime = runtime
    last_digest = _file_digest(Path(args.config))
    stop_requested = {"value": False}

    def handle_signal(signum: int, frame: Any) -> None:
        stop_requested["value"] = True

    try:
        signal.signal(signal.SIGINT, handle_signal)
        signal.signal(signal.SIGTERM, handle_signal)
    except Exception:
        pass

    store.update(
        running=True,
        pid=os.getpid(),
        started_at=_now(),
        active_config_hash=active_loaded.config_hash,
        active_revision=active_loaded.config.get("revision"),
        active_config_path=active_loaded.path,
        queue_limit=queue.limit,
        queue_size=queue.size(),
        config_error=None,
    )
    _apply_status(store, queue, active_runtime, active_loaded, running=True)
    logger.info(
        "run_started",
        pid=os.getpid(),
        config=active_loaded.path,
        config_hash=active_loaded.config_hash,
        queue_size=queue.size(),
    )

    def maybe_reload() -> None:
        nonlocal active_loaded, active_runtime, last_digest
        config_path = Path(args.config)
        digest = _file_digest(config_path)
        if digest is None or digest == last_digest:
            return
        last_digest = digest
        try:
            candidate = load_config(args.config, plugins_dir_override=args.plugins_dir, validate_plugins=True)
        except ConfigError as exc:
            logger.error("config_rejected", reason=str(exc))
            store.record_rejection(str(exc), source="watch")
            return

        active_revision = active_loaded.config.get("revision")
        candidate_revision = candidate.config.get("revision")
        if active_revision is not None and candidate_revision is not None and candidate_revision < active_revision:
            reason = "stale configuration revision %s is older than active revision %s" % (candidate_revision, active_revision)
            logger.error("config_rejected", reason=reason)
            store.record_rejection(reason, source="watch")
            return

        if candidate.config_hash == active_loaded.config_hash:
            store.update(config_error=None, rejected_config=None)
            return

        candidate_runtime = PluginRuntime(candidate.config, candidate.manifests, manager, logger)
        try:
            candidate_runtime.start()
        except Exception as exc:
            try:
                candidate_runtime.stop()
            except Exception:
                pass
            reason = "candidate runtime failed: %s" % exc
            logger.error("config_rejected", reason=reason)
            store.record_rejection(reason, source="watch")
            return

        old_hash = active_loaded.config_hash
        old_runtime = active_runtime
        retired = old_runtime.stop()
        pipeline.set_runtime(candidate_runtime)
        queue.set_limit(candidate.config["queue"]["max_messages"])
        active_runtime = candidate_runtime
        active_loaded = candidate
        retired_pids = [item.get("pid") for item in retired if item.get("pid") is not None]
        logger.info(
            "config_reloaded",
            previous_hash=old_hash,
            active_hash=candidate.config_hash,
            retired_pids=retired_pids,
        )
        store.update(
            rejected_config=None,
            config_error=None,
            last_reload={
                "at": _now(),
                "previous_hash": old_hash,
                "active_hash": candidate.config_hash,
                "retired_plugins": retired,
                "retired_pids": retired_pids,
            },
        )
        _apply_status(store, queue, active_runtime, active_loaded, running=True)

    poll_interval = float(active_loaded.config.get("poll_interval", 0.05))
    watch_interval = float(active_loaded.config.get("watch_interval", 0.3))
    final_exit_code = 0

    try:
        while not stop_requested["value"]:
            if args.watch_config:
                maybe_reload()
            outcome = pipeline.step()
            _apply_status(store, queue, active_runtime, active_loaded, running=True)

            if not args.watch_config and outcome == "done" and pipeline.drained():
                break

            if outcome == "retry":
                time.sleep(max(poll_interval, 0.05))
            elif args.watch_config and (outcome == "done" or outcome == "idle"):
                time.sleep(max(watch_interval, 0.1))
            elif outcome == "idle":
                time.sleep(max(poll_interval, 0.05))
    except Exception as exc:
        final_exit_code = 1
        logger.error("run_failed", error=str(exc))
        store.update(running=False, last_error=str(exc))
    finally:
        snapshot = active_runtime.health_snapshot()
        stopped = active_runtime.stop()
        final_plugins = []
        for item in snapshot["plugins"]:
            final_item = dict(item)
            if final_item.get("status") == "healthy":
                final_item["status"] = "stopped"
            final_item["alive"] = False
            final_plugins.append(final_item)
        store.update(
            running=False,
            pid=None,
            stopped_at=_now(),
            active_plugins=final_plugins,
            degraded_plugins=snapshot["degraded"],
            stopped_plugins=stopped,
            queue_size=queue.size(),
            queue_limit=queue.limit,
        )
        logger.info("run_stopped", stopped=stopped)
    return final_exit_code


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="telemetry")
    subparsers = parser.add_subparsers(dest="command", required=True)

    arch = subparsers.add_parser("check-architecture")
    arch.add_argument("--root", default=None)
    arch.add_argument("--plugins-dir", default=None)
    arch.set_defaults(func=command_check_architecture)

    validate = subparsers.add_parser("validate")
    validate.add_argument("config_positional", nargs="?", default=None)
    validate.add_argument("--config", default=None)
    validate.add_argument("--manifest", default=None)
    validate.add_argument("--plugins-dir", default=None)
    validate.set_defaults(func=command_validate)

    run = subparsers.add_parser("run")
    run.add_argument("--config", required=True)
    run.add_argument("--state-dir", required=True)
    run.add_argument("--plugins-dir", default=None)
    run.add_argument("--watch-config", action="store_true")
    run.set_defaults(func=command_run)

    status = subparsers.add_parser("status")
    status.add_argument("--state-dir", required=True)
    status.set_defaults(func=command_status)

    migrate = subparsers.add_parser("migrate")
    migrate.add_argument("--config", required=True)
    migrate.add_argument("--output", default=None)
    migrate.set_defaults(func=command_migrate)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))
