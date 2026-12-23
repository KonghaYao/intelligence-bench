# ADR 0004: State and configuration model

## Decision

State is split into status, checkpoint, queue files, and a fault marker area.
Status is atomically replaced and always includes the active configuration hash,
active plugin processes, degraded plugins, queue occupancy, and rejection reason.
Checkpoint records completed message ids and the exporter batch that confirmed the
last message.

Configuration is fully parsed, migrated and validated before activation. Candidate
runtime hosts are started first. Only after successful startup are old hosts
gracefully stopped and the active runtime swapped. Invalid candidates never alter
the active hash. A monotonic `revision` can reject stale writes.
