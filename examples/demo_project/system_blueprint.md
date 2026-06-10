---
version: 1
project: demo
objective: |
  Print a greeting, a farewell, and a short summary.
boundaries:
  - no-network
  - no-host-fs
  - no-secrets-on-disk
exception_protocol:
  on_error: halt
  notify: operator
checkpoint_policy:
  mode: per-step
  autosave: true
---
