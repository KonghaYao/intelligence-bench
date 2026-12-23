# ADR 0002: Retry and idempotency

## Decision

A queued message remains pending until every non-degraded exporter branch has
acknowledged it, or a failed branch has been isolated. Temporary exporter errors
return a retryable error and the same message is retried. The queue is not
silently truncated.

Checkpoint advancement happens after export confirmation. A crash between export
and checkpoint therefore permits replay. Exporters must deduplicate by message id;
the file exporter reloads existing ids from its output file at startup and skips
identical ids.

## Consequences

The delivery model is at-least-once between queue and checkpoint, with effective
exactly-once output through idempotent exporters.
