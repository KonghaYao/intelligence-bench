# Model Gateway

A small standard-library-only model inference routing gateway.

## Components

- `gateway/router.py`: `Router` implements hard constraint filtering, policy sorting, tenant/model RPM windows, budget accounting, upstream fallback, and circuit breaking.
- `gateway/server.py`: threading HTTP server with `GET /health` and `POST /v1/route`, plus the `create_server(...)` factory.
- `gateway/__init__.py`: exports `Router` and `create_server`.
- `tests/test_router.py`: routing, quota, fallback, circuit, validation, and HTTP tests.

## Run

```bash
python -m gateway.server --models data/models.json --quotas data/quotas.json --port 8080
```

`python -m gateway` is also supported.

## HTTP API

- `GET /health` -> `200 {"status":"ok"}`
- `POST /v1/route` accepts one request JSON object.
  - `200` for a successful route
  - `429` for `quota_exceeded` or `tenant_budget_exhausted`
  - `503` for `no_eligible_model` or `all_upstreams_failed`
  - `400` for malformed JSON or invalid request data

## Tests

```bash
pytest -q tests
```

All runtime code uses only the Python 3.11 standard library and performs no network access except the locally exposed HTTP test server.
