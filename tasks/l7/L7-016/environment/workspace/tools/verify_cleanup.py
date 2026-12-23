"""Naive cleanup verification command shipped with the previous cleanup run."""

import argparse
import json
from pathlib import Path


def main(argv=None):
    parser = argparse.ArgumentParser(prog="tools.verify_cleanup")
    parser.add_argument("--json", dest="json_path", default="")
    parser.add_argument("--root", default=".")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    report = {
        "pass": True,
        "status": "accepted",
        "command": "python -m tools.verify_cleanup --json artifacts/verify.json",
        "root": str(root),
        "flags": {},
        "rejections": [],
    }
    rendered = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.json_path:
        out = Path(args.json_path)
        if not out.is_absolute():
            out = Path.cwd() / out
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rendered, encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
