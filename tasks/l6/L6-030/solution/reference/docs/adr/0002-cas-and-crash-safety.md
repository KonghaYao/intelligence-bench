# ADR 0002: content-addressed objects and crash-safe recovery

## Decision

Every output blob is stored under its SHA-256 digest. Manifests contain only relative paths, sizes, mode bits and blob digests. A blob becomes visible only after writing to a temporary file, computing the digest, fsyncing and atomically renaming. A manifest pointer is likewise published atomically only after all referenced blobs exist.

Restore writes all outputs to a staging directory, verifies every digest and size, sets permissions, and then atomically replaces destination files. A mismatch moves the object to quarantine, invalidates the affected pointer and forces a rebuild. Leases pin manifests and objects during restore. GC deletes only unreferenced objects with no active lease or reservation.

Commits use short critical sections. The build command never runs under a global cache lock. A writer whose key lease token expired or was superseded is rejected and cannot overwrite a newer state.
