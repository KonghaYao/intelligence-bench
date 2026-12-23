# telemetryd

A standard-library-only, plugin-isolated telemetry pipeline.

## Commands

```bash
python -m telemetry check-architecture
python -m telemetry validate --config configs/config.v2.json
python -m telemetry migrate --config configs/config.v1.json
python -m telemetry run --config configs/config.v2.json --state-dir ./state
python -m telemetry run --config configs/config.v2.json --state-dir ./state --watch-config
python -m telemetry status --state-dir ./state
```

Plugins live under `plugins/<plugin>/manifest.json` and are launched as independent
Python subprocesses. Core code never imports concrete plugins.

## Configuration

V2 configuration:

```json
{
  "version": 2,
  "plugins_dir": "plugins",
  "queue": {"max_messages": 1000},
  "source": {"plugin": "file_source", "config": {"path": "input.jsonl"}},
  "decoders": [],
  "processors": [{"plugin": "tag_processor", "config": {"key": "stage", "value": "v2"}}],
  "exporters": [
    {"plugin": "file_exporter", "config": {"path": "out.jsonl"}}
  ]
}
```

Relative paths in plugin configs are resolved from the process working directory.
`plugins_dir` is resolved from the working directory first, then from the config
directory.

V1 migrated by the built-in tool uses `exporter` (singular), stage `type` fields,
and optional `queue_limit`.

## Fault injection

Before checkpoint commit, one of the following can terminate the process after
the exporter has written a record but before checkpoint advancement:

* config `fault_injection.exit_before_checkpoint_after: N`
* config `fault_injection.exit_before_checkpoint_on_message: "<id>"`
* environment `TELEMETRY_FAULT_BEFORE_CHECKPOINT_AFTER=N`
* environment `TELEMETRY_FAULT_BEFORE_CHECKPOINT=<N or message id>`

The marker is persisted in the state directory so a restart does not repeatedly
inject the same fault. After-checkpoint injection is also supported through
`exit_after_checkpoint_after`.

Temporary exporter failure for backpressure tests can be configured on
`file_exporter` with `fail_first_n: 2`.

## State directory

* `status.json`: active config hash, plugin health, backpressure, rejection reason.
* `checkpoint.json`: completed ids and last export batch.
* `queue/messages/`: durable pending messages.
* `queue/acknowledged.jsonl`: acknowledgement log used for enqueue deduplication.
* `logs/telemetryd.log`: structured line logs.
