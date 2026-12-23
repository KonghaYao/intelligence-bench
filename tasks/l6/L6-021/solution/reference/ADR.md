# segstore Architecture Decision Record

## 1. Disk format

- Directory layout: `manifest.json`, derived `index.json`, `segments/`,
  `quarantine/`, and a private `.lock`.
- Segment header is 8 bytes: magic plus a big-endian version word.
  - v1: `SGS1` + version `1`. Frames contain key, value, length, and CRC32; the
    sequence is supplied from manifest range/order during migration and reads.
  - v2: `SGS2` + version `2`. Each frame is `u32 payload_length`, payload,
    `u32 crc32`. The payload contains `u64 sequence`, `u32 key_length`,
    `u32 value_length`, key bytes, and value bytes.
- CRC32 covers the complete frame payload. A torn final frame is recognized by
  a short length/payload/CRC; a complete frame with a mismatching CRC is a
  mid-segment corruption.
- Manifest records segment path, format version, sealed flag, count, minimum
  and maximum sequence, byte size, and SHA-256 digest. It also records
  `generation`, `next_sequence`, the active segment, schema version, and known
  quarantined loss intervals.

## 2. Commit order

1. Append the frame to the active segment and `fsync` the segment file.
2. Atomically replace and `fsync` `manifest.json` after the segment data is
   durable. The manifest update advances `next_sequence` and segment metadata.
3. Rebuild or atomically update `index.json`.

A write is acknowledged only after step 3. `index.json` is always derived and
may be deleted at any time; `manifest.json` plus CRC-valid segment frames are
the source of truth.

## 3. Crash consistency

- Manifest and index files are written to same-directory temporary files,
  flushed, `fsync`ed, atomically renamed, and the containing directory is
  `fsync`ed.
- Rollover creates and syncs the new segment before publishing the manifest.
  A crash before the manifest leaves an unreferenced orphan which `recover`
  removes.
- Compaction writes new-generation segment files and syncs them before the
  manifest switch. Old files are removed only after the new manifest is
  durable. Thus at every point at least one complete generation is reachable
  from the manifest.
- Recovery uses the manifest as the commit boundary for active-segment tails:
  bytes beyond the committed size are discarded. A CRC failure inside the
  committed region is treated as segment corruption, never silently skipped.
- `SEGSTORE_FAULT` supplies three deterministic crash points:
  `after_rollover_before_manifest`, `after_compact_segment_before_manifest`,
  and `after_manifest_before_index`. Each exits with a non-zero status.

## 4. Corruption, replica repair, and quarantine

- `verify` validates manifest structure, headers, frame lengths, CRCs,
  sequence uniqueness, segment metadata/digests, and index equality against
  the latest sequence per key. Failures report segment path, first bad byte
  offset, and affected sequence interval.
- `repair --replica` first loads the replica manifest, checks matching segment
  metadata, scans every replica frame and CRC, verifies size and SHA-256, and
  only then writes the bytes through an atomic temporary-file replace.
- Without a valid replica, a corrupt segment is moved to `quarantine/`, a JSON
  report is written, and the segment is removed from the healthy manifest.
  Its sequence interval remains recorded so `verify` reports the loss. A new
  active segment is created if needed. Healthy segments remain readable and
  new writes continue with a non-reused sequence number.

## 5. Compaction and v1 migration

- Compaction reads only CRC-valid committed segments, keeps the latest record
  per key by sequence, writes one or more sealed v2 segments plus a new empty
  active segment, syncs them, atomically switches the manifest, rebuilds the
  index, and only then deletes old-generation files.
- Migration scans all v1 frames, assigns sequence numbers from manifest ranges,
  rewrites all records losslessly into v2 segments, atomically switches the
  manifest to schema version 2, rebuilds the index, and removes old `.s1`
  files. A store already at schema version 2 returns immediately without
  touching the manifest, making migration idempotent.
