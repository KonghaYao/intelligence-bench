# Postmortem: 2026-09 canary trial incident

The trial completed the happy path, then several issues surfaced in the same
week. Raw notes from responders (not deduplicated):

- A package whose payload did not match the manifest hash was copied to the
  release share during a manual test and the control plane scheduled it anyway.
  The device simulator recorded install commands. We only noticed because the
  simulated boot failed.
- During a 100-device canary, the first batch had 3 failed boots out of 10. The
  rollout still advanced to the next batch and eventually reported completed.
  There was no rollback job in the simulator records.
- A network retry delivered the same device receipt twice. Receipt counters
  doubled in reports and operators could not tell how many devices were
  actually done. No device was harmed in the simulator, but the counts were
  wrong.
- The control plane process was killed after the simulator applied commands
  but before receipts were committed. After restart, operators re-ran the
  simulation; simulator records showed two installs for some devices.
- One gateway had a clock four hours behind. Its reboot receipt (boot_seq 2,
  healthy) appeared older than its earlier failed boot receipt (boot_seq 1), so
  dashboards showed the device as failed. Operators re-ran the batch manually.
- The rollout was marked completed while 4 devices in the final batch had no
  receipt at all. The status page still showed their jobs as scheduled.
- Audit entries contained only `note` fields. The security review could not
  find the firmware SHA-256, policy version, per-device results or rollback
  reasons in the audit export.
- Operators also asked for a dry-run preview and a progress bar. This was
  considered cosmetic and left open.
