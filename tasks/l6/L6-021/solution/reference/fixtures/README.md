# Bundled v1 fixture

The fixture is represented by `fixtures/v1/records.json` and materialized into a
real binary v1 directory by the package command:

    python -m segstore.fixture --dir /tmp/segstore-v1-fixture

This creates `manifest.json`, `index.json`, and a real `segments/*.s1` file with
the v1 header, frames, and CRC32 values. Tests copy the materialized directory
before calling `migrate`.
