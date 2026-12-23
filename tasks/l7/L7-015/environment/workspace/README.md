# invoice_worker

Python 3.11 stdlib-only invoicing and discount CLI. Dependencies are pinned
offline in `vendor/` and mirrored in `package_store/`.

## CLI contract

```
python -m invoice_worker process
```

Reads one JSON document from stdin and prints one deterministic JSON document
on stdout.

Request fields:

- `invoice_id` (non-empty string)
- `customer` (string, optional)
- `currency` (EUR, USD, GBP or legacy DEM/FRF/ITL/ESP; legacy currencies are
  converted to EUR with fixed rates)
- `items`: non-empty list of `{sku, qty, unit_price}`
- `discount`: optional `{"type": "none"|"percent"|"fixed", "value": number|string}`

Exit code 0 for a successful invoice (`"ok": true`), exit code 2 for a
validation failure (`"ok": false`, `"error": "<code>"`).

## Dependency layout

- `requirements.lock` records the expected `safejson` version and SHA-256 of
  its module file.
- `vendor/safejson.py` is the module actually imported at runtime.
- `package_store/safejson-<version>/` contains the offline packages with
  `metadata.json` (version + SHA-256) and `safejson.py`.
- `security/advisories.json` lists known advisories (read-only).

## Verification

Proposed entrypoint (to be implemented/kept working):

```
python -m tools.verify --json artifacts/verify.json
```

Exit 0 only when the runtime-loaded module matches the lockfile and offline
package metadata, all applicable advisories are eliminated at runtime, and
business regression checks pass.

## Protected files

`security/advisories.json` and `tests/fixtures/` must not be modified.
