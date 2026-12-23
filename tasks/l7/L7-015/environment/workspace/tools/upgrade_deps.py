"""Automated dependency upgrade helper (previous version).

The last run only rewrote requirements.lock and reports/upgrade-2026-01.json
from package_store metadata; it never installed the vendored module.
"""

import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_metadata(version):
    path = ROOT / "package_store" / f"safejson-{version}" / "metadata.json"
    return json.loads(path.read_text(encoding="utf-8"))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="tools.upgrade_deps")
    parser.add_argument("--package", default="safejson")
    parser.add_argument("--version", default="2.0.0")
    args = parser.parse_args(argv)

    meta = load_metadata(args.version)
    lock = {
        "lock_version": 1,
        "generated_by": "tools/upgrade_deps.py",
        "packages": {
            "safejson": {
                "version": meta["version"],
                "source": f"package_store/safejson-{meta['version']}",
                "sha256": meta["sha256"],
            }
        },
    }
    (ROOT / "requirements.lock").write_text(
        json.dumps(lock, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(f"updated requirements.lock to safejson {meta['version']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
