"""Command-line entry point for ``python -m doc_merge``.

Reads a JSON object containing ``document`` and optional ``edits`` from
standard input. Conflicts are resolved with ``accept_current`` in this small
CLI wrapper; library callers should provide their own resolver.
"""

import json
import sys

from . import merge_edits


def _cli_resolver(conflict):
    return {"decision": "accept_current"}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if any(arg in ("-h", "--help") for arg in argv):
        print(
            "usage: python -m doc_merge < input.json\n"
            "Input JSON keys: document, edits (optional)."
        )
        return 0

    raw = sys.stdin.read()
    if not raw.strip():
        print(
            "doc_merge: no input; pass a JSON document on standard input",
            file=sys.stderr,
        )
        return 0

    try:
        payload = json.loads(raw)
        document = payload["document"]
        edits = payload.get("edits", [])
        report = merge_edits(document, edits, _cli_resolver)
    except Exception as exc:
        print("doc_merge: %s" % exc, file=sys.stderr)
        return 1

    json.dump(report, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
