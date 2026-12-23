# ADR 0001: Plugin isolation

## Decision

Every plugin instance executes in a separate Python subprocess. The core communicates
over newline-delimited JSON frames on stdin/stdout through the `PluginHost` port.
The core never imports concrete plugin modules.

A timeout, non-zero exit, protocol error, or malformed frame closes only the
affected host. Exporters are independent branches: a failed exporter is marked
`degraded`, remains recorded in status, and does not prevent other exporters from
receiving messages.

## Consequences

Plugin failures are observable and isolated at process boundaries. Startup and
shutdown are explicit, and hot reload can start candidate hosts before atomically
swapping the active runtime.
