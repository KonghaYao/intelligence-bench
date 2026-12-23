# ADR 0003: runtime-driven sharding and eviction

## Decision

The runtime controller reads persistent lock-wait, read-latency, occupancy and disk events. A split is allowed only when p95 lock wait stays above the configured threshold with enough samples, the cooldown has elapsed and the shard cap is not reached. Route versions are monotonic. Old and new locations remain readable during migration; the route pointer is published atomically; duplicate old pointers are removed only after the target pointer exists.

Admission uses object size, observed access count and rebuild cost to estimate value density. Hot entries are protected. Eviction and admission decisions are written as events containing value, occupancy, rebuild cost, size and lease checks. Quota pressure enters a degraded read-only-for-writes mode with hysteresis recovery. Hits remain available while degraded and misses still succeed without writing.
