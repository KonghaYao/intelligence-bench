# final_accept

A deterministic acceptance builder using only the Python 3.11 standard library.

## Usage

```bash
python -m final_accept build --plan plan.json --results results --out final
```

Exit codes:

- `0`: all checks passed; writes `final/acceptance-report.json` and `final/delivery.zip`.
- `1`: validation or gate failures; writes only `final/acceptance-report.json`.
- `2`: invalid input such as malformed JSON, an invalid plan, or an unknown gate type.

The delivery archive is deterministic: entries are sorted by path, stored without compression, and use the fixed timestamp `1980-01-01 00:00:00`.
