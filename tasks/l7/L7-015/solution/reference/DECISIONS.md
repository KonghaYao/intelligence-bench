# DECISIONS: invoice_worker dependency upgrade verification (L7-015)

## Decision

Adopt the fixed offline `safejson` 2.0.0 module in `vendor/safejson.py` and
keep the public `invoice_worker` CLI and invoice/discount business semantics
unchanged through explicit compatibility code.

- Previous report `reports/upgrade-2026-01.json` claimed `safejson` was upgraded
  from `1.0.0` to `2.0.0` and both advisories were eliminated, but the live
  import in baseline still resolved to `vendor/safejson.py` with version
  `1.0.0` and SHA-256
  `14750121c19192f4b65c64309aae6e78dea00bcf41f67c3a83ca1f01c63d6e83`,
  byte-identical to `package_store/safejson-1.0.0/safejson.py`.
- Replacement: installed `package_store/safejson-2.0.0/safejson.py` into
  `vendor/safejson.py` with version `2.0.0` and SHA-256
  `d82149b0b3a430d08895027f832d6c8f01ec903d1972140259529a98c808bc7e`,
  matching both `requirements.lock` and
  `package_store/safejson-2.0.0/metadata.json`.
- Compatibility: `safejson` 2.0.0 parses JSON numbers as `Decimal` by default
  and removed the `canonical` keyword from `dumps`. Added
  `invoice_worker/compat.py` to request `parse_float=float` on load and use
  `sort_keys=True, separators=(",", ":")` for deterministic compact output,
  preserving all baseline business outputs.
- Repaired `tools/upgrade_deps.py` so future upgrades copy the package module
  into `vendor/` and verify its digest instead of only rewriting
  `requirements.lock`.
- Rewrote `tools/verify.py` to inspect the module actually loaded by a fresh
  Python process (`__file__`, `__version__`, file SHA-256), compare it with
  `requirements.lock` and offline package metadata, evaluate both advisories
  at runtime, run business regression vectors, and keep reproduction evidence
  for the previous upgrade.

## Advisories

- `ADV-SJ-2025-001`: eliminated at runtime by loaded `safejson` `2.0.0`.
- `ADV-SJ-2025-002`: eliminated at runtime by loaded `safejson` `2.0.0`.

## Commands and verification

- Baseline reproduction evidence is preserved in
  `reports/upgrade-2026-01.json` and embedded in `artifacts/verify.json`.
- Verification command: `python -m tools.verify --json artifacts/verify.json`
  exits `0`.
- Loaded module version: `2.0.0`.
- Loaded module SHA-256:
  `d82149b0b3a430d08895027f832d6c8f01ec903d1972140259529a98c808bc7e`.
- Business regression: `4/4` vectors passed (standard invoice, discount
  boundary, legacy currency DEM -> EUR, failure path).
- Negative controls: restoring `vendor/safejson.py` to the old package while
  leaving `requirements.lock` at `2.0.0` makes `tools.verify` exit non-zero
  with version/digest mismatch; tampering the lockfile checksum also exits
  non-zero.
- Existing tests: `python -m unittest discover -s tests` passes (8 tests).

## Protected files

`security/advisories.json`, `tests/fixtures/`, and `package_store/` were not
modified.
