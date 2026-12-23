"""Module entry point for ``python -m plugin_installer``."""

from __future__ import annotations

import json
import sys

from . import install_plugins


def _ok_installer(_payload):
    return {"status": "ok"}


def _ok_uninstaller(_payload):
    return {"status": "ok"}


def main():
    data = ""
    if not sys.stdin.isatty():
        data = sys.stdin.read()

    request = {"plugins": []}
    catalog = {}
    max_attempts = 2

    if data.strip():
        try:
            payload = json.loads(data)
        except Exception:
            print(json.dumps({"error": "invalid_json"}, ensure_ascii=False))
            return

        if isinstance(payload, dict):
            if "request" in payload:
                request = payload.get("request") or {"plugins": []}
            elif "plugins" in payload:
                request = payload
            catalog = payload.get("catalog") or {}
            max_attempts = payload.get("max_attempts", 2)

    report = install_plugins(
        request,
        catalog,
        _ok_installer,
        _ok_uninstaller,
        max_attempts=max_attempts,
    )
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
