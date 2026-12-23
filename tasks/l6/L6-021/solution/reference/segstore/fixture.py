import os
import time

from . import codec, index, segment
from .manifest import initial_manifest, save_manifest
from .util import atomic_write_json


V1_RECORDS = [
    ["alpha", "one"],
    ["beta", "two"],
    ["gamma", "three"],
    ["alpha", "one-updated"],
    ["delta", "four"],
]


def materialize_v1(directory, records=None):
    if records is None:
        records = V1_RECORDS
    os.makedirs(directory, exist_ok=True)
    segment.ensure_segment_dirs(directory)
    rel = "segments/seg-v1-sample.s1"
    raw_records = [(k.encode("utf-8"), v.encode("utf-8")) for k, v in records]
    size, digest = segment.write_v1_segment(directory, rel, raw_records)

    entry = {
        "path": rel,
        "format_version": 1,
        "sealed": False,
        "min_seq": 1,
        "max_seq": len(raw_records),
        "count": len(raw_records),
        "size": size,
        "sha256": digest,
    }
    manifest = {
        "schema_version": 1,
        "generation": 1,
        "next_sequence": len(raw_records) + 1,
        "active_segment": rel,
        "segments": [entry],
        "quarantined": [],
    }
    save_manifest(directory, manifest)
    index.rebuild_index(directory, manifest)
    return manifest


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(prog="python -m segstore.fixture")
    parser.add_argument("--dir", required=True)
    args = parser.parse_args(argv)
    m = materialize_v1(args.dir)
    print("materialized v1 fixture at %s (%d records)" % (args.dir, m["segments"][0]["count"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
