import argparse
import json
import os
import sys
import tempfile
from typing import Any, Dict, Optional, Sequence

from .errors import PlannerError
from .planner import build_plan


def _load_spec(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    target = os.path.abspath(path)
    directory = os.path.dirname(target) or "."

    file_descriptor, temporary_path = tempfile.mkstemp(
        prefix=".upgrade_train_planner-",
        suffix=".tmp",
        dir=directory,
    )

    try:
        with os.fdopen(
            file_descriptor, "w", encoding="utf-8", newline="\n"
        ) as handle:
            json.dump(
                payload,
                handle,
                ensure_ascii=False,
                sort_keys=True,
                indent=2,
            )
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())

        os.replace(temporary_path, target)
    except Exception:
        try:
            os.unlink(temporary_path)
        except OSError:
            pass
        raise


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m upgrade_train_planner"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    plan_parser = subparsers.add_parser("plan")
    plan_parser.add_argument("--spec", required=True)
    plan_parser.add_argument("--out", required=True)

    arguments = parser.parse_args(argv)

    try:
        if arguments.command != "plan":
            raise PlannerError(
                "INVALID_INPUT", f"unsupported command: {arguments.command}"
            )

        spec = _load_spec(arguments.spec)
        result = build_plan(spec)
        _atomic_write_json(arguments.out, result)
        return 0
    except PlannerError as error:
        print(str(error), file=sys.stderr)
        return 2
    except Exception as error:
        print(f"INVALID_INPUT: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
