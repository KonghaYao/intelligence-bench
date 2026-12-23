# ledgerloop contract

This contract is the authoritative specification for the monthly reconciliation
command. Implementations may change internals, but must preserve the CLI, input
parsing, output fields, ordering, exit codes and atomicity rules below.

## 1. CLI

```text
ledgerloop reconcile --month YYYY-MM \
  --settlement FILE [--settlement FILE ...] \
  --ledger FILE [--ledger FILE ...] \
  --output REPORT.json \
  [--state-dir DIR]
```

- `--month` is required and must be `YYYY-MM` (`0001-01` .. `9999-12`).
- `--settlement` and `--ledger` are repeatable and at least one of each is required.
  Input files are processed in the order given on the command line.
- `--output` is required. The report is written only after the whole run has
  validated every input row and computed the reconciliation.
- `--state-dir` is optional. When provided the tool may keep resumable progress
  checkpoints there. A rerun after an interruption must still produce a final result
  identical to a run that was never interrupted.
- The tool must never modify input files or anything under `archive/`.

Exit codes:

| Code | Meaning |
| --- | --- |
| `0` | reconciliation completed and there are no differences (`balanced: true`) |
| `1` | reconciliation completed with one or more differences; the report is written |
| `2` | usage or input error; no report is written and any existing output file is left untouched |

On exit code `2`, stderr must contain a diagnostic of the form:

```text
error: <file>:<line>: <detail>
```

where `<line>` is the 1-based physical line number where the offending record or
header starts. Header errors use line `1`. File-open errors must name the file.

## 2. CSV input

Files are UTF-8. A leading UTF-8 BOM (`EF BB BF`) must be ignored. Inputs may use
LF or CRLF line endings. Fields follow RFC 4180 style CSV quoting: fields may be
quoted with `"`, may contain commas, doubled quotes (`""`) and embedded newlines.
Blank lines are ignored. The first non-blank record is the header.

Settlement header must contain these columns (other columns may be present and are
ignored):

```text
batch_id,transaction_id,amount,fee,net_amount,currency,occurred_at,description
```

Ledger header must contain these columns:

```text
batch_id,transaction_id,amount,currency,occurred_at,description
```

Columns are located by header name (header order is not fixed). A missing required
column is an input error (`<file>:1: missing required column: <name>`). A data row
must have exactly the same number of fields as the header. Missing required values
(`batch_id`, `transaction_id`, `amount`, `currency`, `occurred_at`, and `fee` /
`net_amount` for settlement) are input errors. `description` may be empty or a
quoted empty field.

### Amounts

Amounts are exact decimal strings with an optional leading `-`, at least one integer
digit, and exactly two fractional digits (for example `12.00`, `-0.50`, `1234567.89`).
They must be parsed as exact minor units (integer cents); floating point rounding
must not be used for comparisons or formatting. Values such as `12.3`, `12.345`,
`abc` or empty strings are input errors.

### Timestamps and month attribution

`occurred_at` is RFC 3339 with an explicit UTC offset (`Z` or `±HH:MM`), for example
`2025-01-31T23:30:00-05:00`. A row belongs to the target month according to its
instant converted to UTC: `2025-01-31T23:30:00-05:00` is
`2025-02-01T04:30:00Z` and therefore belongs to `2025-02`, not `2025-01`.
Rows whose UTC month differs from `--month` are skipped and counted in
`summary.out_of_month_rows`. An unparseable timestamp is an input error.

## 3. Duplicates

All deduplication is scoped per side (settlement separately from ledger) and after
the UTC month filter.

- Rows with the same `transaction_id` are compared on all business fields:
  `batch_id`, `amount` (minor units), `fee` (settlement only, minor units),
  `net_amount` (settlement only, minor units), `currency`, `occurred_at` (UTC
  instant) and `description` (exact bytes).
- If an identical duplicate row is seen again (including a re-imported batch that
  repeats a batch's rows), it is ignored: it is not counted twice in reconciliation
  and increments `summary.duplicate_rows_ignored`.
- If a row with an already-seen `transaction_id` differs in any business field, it
  is a duplicate conflict: a difference record with kind `duplicate_conflict` is
  emitted (using the first-seen row's fields), `summary.duplicate_conflicts` is
  incremented, and the first-seen row remains canonical. The conflicting row itself
  is not merged into the canonical data.

## 4. Reconciliation

After deduplication, settlement transactions are matched with ledger transactions by
`transaction_id`:

- only in settlement → difference kind `only_in_settlement`
- only in ledger → difference kind `only_in_ledger`
- present on both sides, compare in this order:
  1. `currency` differs → `currency_mismatch`
  2. settlement `net_amount` differs from ledger `amount` → `amount_mismatch`
  3. UTC `occurred_at` instants differ → `time_mismatch`
  4. otherwise matched

All amounts are compared as exact integer minor units.

## 5. Report JSON

```json
{
  "schema_version": 1,
  "month": "2025-02",
  "summary": {
    "settlement_rows": 101000,
    "ledger_rows": 100000,
    "out_of_month_rows": 30,
    "settlement_transactions": 50000,
    "ledger_transactions": 50000,
    "matched": 49900,
    "only_in_settlement": 40,
    "only_in_ledger": 35,
    "amount_mismatch": 20,
    "currency_mismatch": 3,
    "time_mismatch": 2,
    "duplicate_rows_ignored": 51000,
    "duplicate_conflicts": 4,
    "differences_total": 104,
    "balanced": false
  },
  "differences": [
    {
      "kind": "amount_mismatch",
      "transaction_id": "tx-0001",
      "settlement_batch_id": "B0001",
      "ledger_batch_id": "B0001",
      "settlement_amount": "19.99",
      "ledger_amount": "19.98",
      "settlement_currency": "USD",
      "ledger_currency": "USD",
      "occurred_at": "2025-02-10T12:00:00Z",
      "source": "settlement.csv:42"
    }
  ]
}
```

Summary field semantics:

- `settlement_rows` / `ledger_rows`: number of data records parsed on each side,
  including out-of-month rows and duplicate rows.
- `out_of_month_rows`: total data rows (both sides) whose UTC month differs from
  `--month`.
- `settlement_transactions` / `ledger_transactions`: number of unique transactions
  remaining after month filtering and duplicate handling.
- `matched`: number of transactions present on both sides with no difference.
- `only_in_settlement`, `only_in_ledger`, `amount_mismatch`, `currency_mismatch`,
  `time_mismatch`: counts of those difference kinds.
- `duplicate_rows_ignored`: total identical duplicate rows ignored on both sides.
- `duplicate_conflicts`: number of `duplicate_conflict` differences.
- `differences_total`: `differences.length` (all kinds, including
  `duplicate_conflict`).
- `balanced`: `differences_total == 0`.

Difference record fields (all always present):

- `kind`, `transaction_id`, `settlement_batch_id`, `ledger_batch_id`,
  `settlement_amount`, `ledger_amount`, `settlement_currency`, `ledger_currency`,
  `occurred_at`, `source`.
- Missing side fields (e.g. ledger fields for `only_in_settlement`) are empty
  strings.
- `settlement_amount` is the settlement `net_amount` formatted with exactly two
  fractional digits; `ledger_amount` is the ledger `amount` likewise.
- `occurred_at` is the canonical UTC instant formatted `YYYY-MM-DDTHH:MM:SSZ`. For
  matched-pair differences it is the settlement row's UTC time; for
  `only_in_ledger` and ledger-side `duplicate_conflict` it is the ledger canonical
  row's UTC time.
- `source` is `<path>:<line>` using the exact input path string from the command
  line and the 1-based physical line where the record starts. For reconciled
  differences involving both sides it is the settlement canonical row's source; for
  `duplicate_conflict` it is the conflicting duplicate row's source.

Ordering and determinism:

- `differences` is sorted ascending (byte-wise) by
  `(kind, transaction_id, source, settlement_batch_id, ledger_batch_id)`.
- Two runs on the same inputs must produce byte-identical output files, independent
  of map iteration or concurrency.
- The output file must be written atomically (temporary file in the same directory
  followed by rename). If the process is interrupted or exits with an input error,
  an existing output file must remain unchanged and no partial report may appear at
  the output path.

## 6. `scripts/monthly.sh`

`scripts/monthly.sh` is the reproducible monthly entry point:

- It accepts the same flags as `ledgerloop reconcile` and forwards them unchanged.
- It must work regardless of the caller's current working directory and must not rely
  on fixed shared temporary paths.
- It builds or reuses a binary inside the repository if needed, then runs the
  reconciliation; its exit code is the reconciliation exit code.
- It must not modify input files or `archive/`.
