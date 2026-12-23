"""Automated dependency upgrade helper (repaired).

Unlike the previous helper, this version installs the offline package module
into ``vendor/`` and refuses to update the lockfile/report if the installed
module digest does not match the package metadata.
"""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parent.parent


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="tools.upgrade_deps")
    parser.add_argument("--package", default="safejson")
    parser.add_argument("--version", default="2.0.0")
    args = parser.parse_args(argv)

    source_dir = ROOT / "package_store" / ("%s-%s" % (args.package, args.version))
    meta = json.loads((source_dir / "metadata.json").read_text(encoding="utf-8"))
    module_name = meta.get("module", "%s.py" % (args.package,))
    source_module = source_dir / module_name
    actual_sha = sha256_file(source_module)
    if actual_sha != meta.get("sha256"):
        sys.stderr.write("package_store metadata digest mismatch for %s\n" % (args.package,))
        return 1

    vendor_dir = ROOT / "vendor"
    vendor_dir.mkdir(parents=True, exist_ok=True)
    target = vendor_dir / module_name
    shutil.copyfile(source_module, target)
    if sha256_file(target) != meta["sha256"]:
        sys.stderr.write("installed vendor module digest mismatch\n")
        return 1

    lock = {
        "lock_version": 1,
        "generated_by": "tools/upgrade_deps.py",
        "packages": {
            args.package: {
                "version": meta["version"],
                "source": "package_store/%s-%s" % (args.package, meta["version"]),
                "sha256": meta["sha256"],
            }
        },
    }
    (ROOT / "requirements.lock").write_text(
        json.dumps(lock, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(
        "installed %s %s into vendor/ with sha256 %s"
        % (args.package, meta["version"], meta["sha256"])
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
