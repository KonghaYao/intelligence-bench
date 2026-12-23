# ADR 0003: Disk queue and backpressure

## Decision

The file-backed queue enforces `queue.max_messages`. When full, the source is not
polled for more records. A backpressure event is written to status; no message is
dropped. Processing drains pending messages and source polling resumes when space
is available.

Messages are stored as individual atomic JSON files so a restart can scan and
resume the pending set. Acknowledgements are appended to a durable idempotency log.

## Consequences

Storage growth is bounded by the configured limit. Temporary downstream failures
surface as queue occupancy and backpressure instead of loss.
