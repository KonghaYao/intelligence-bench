# ADR 0001: v1 baseline and observed defects

## Context

v1 stores one tar file per key in one flat directory and hashes the absolute workspace path together with the raw command string. A lock file is held around the key for the entire build. There is no object digest verification, no quota policy and no sharding.

## Findings

1. Path-dependent keys prevent reuse across checkouts and branches, producing a measured 41 percent hit rate.
2. Long-held key locks cause high tail wait under 16-way builds.
3. A killed process can leave a truncated tar that is later accepted as a hit.
4. The single volume can reach 93 percent occupancy; one-shot large artifacts evict useful small entries by filling the volume.
5. Silent bit flips are not detected.

## Decision

The replay tool keeps a real v1 path-key implementation as the baseline. Correctness is defined against direct execution. All future storage changes must preserve the ability to inspect the v1 backup read-only and to find valid old entries for the same workspace through a compatibility index.
