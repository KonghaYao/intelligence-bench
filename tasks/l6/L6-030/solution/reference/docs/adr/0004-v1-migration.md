# ADR 0004: idempotent v1 migration

## Decision

Migration scans flat tar entries, validates the tar and every member, converts valid payloads to CAS objects and manifests, and records a compatibility mapping from the legacy key to the v2 logical key. Corrupt or truncated entries are copied to quarantine and recorded without blocking remaining entries. State is committed after each entry so an interrupted run resumes safely. Original tar files are copied to a read-only `v1_backup` directory which verification tools can inspect without modifying it. Running migration again after completion is a no-op.
