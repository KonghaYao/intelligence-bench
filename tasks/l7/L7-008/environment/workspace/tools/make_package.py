"""Create or inspect a local signed firmware package manifest."""
from __future__ import annotations
import argparse, hashlib, hmac, json
from pathlib import Path

def main():
    p = argparse.ArgumentParser()
    p.add_argument("package_dir")
    p.add_argument("--key-file", default="policies/trusted_keys.json")
    p.add_argument("--key-id", default="release-2026")
    args = p.parse_args()
    d = Path(args.package_dir)
    manifest = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    payload = (d / manifest["payload"]).read_bytes()
    sha = hashlib.sha256(payload).hexdigest()
    key = json.loads(Path(args.key_file).read_text(encoding="utf-8"))[args.key_id]
    msg = f"{manifest['package_id']}:{manifest['version']}:{sha}"
    manifest["sha256"] = sha
    manifest["key_id"] = args.key_id
    manifest["signature"] = hmac.new(key.encode(), msg.encode(), hashlib.sha256).hexdigest()
    (d / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"package_id": manifest["package_id"], "sha256": sha}))
if __name__ == "__main__":
    main()
