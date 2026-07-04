# Architecture

PRO is a small, layered system. Each layer has a single concern and a single
file under `src/pro/`. Tests mirror the layout under `tests/unit/`, with
end-to-end integration tests under `tests/integration/`.

## High-level diagram

```
                       CLI (pro init / run / stop / resume)
                                |
                                v
                       RefereeRecovery  <----- pidfile (.pro/referee.pid)
                                |
                                v
                  +-------------+--------------+
                  |             |              |
                  v             v              v
              Manifest     StateStore      CheckpointManager
              (md + yaml)  (SQLite+WAL)   (sha256 + .pro/checkpoints)
                  |             |              |
                  v             v              v
              RunnerManager  ExceptionProtocol  TokenClamp
                  |             |              |
                  v             v              v
              docker run     ErrorClassifier  tiktoken
              (subprocess)   CircuitBreaker
                  |
                  v
              sandbox (read-only, --cap-drop=ALL, --network=none, non-root)

                  +--- Telemetry (jsonl logs) ----+
                  |                                |
                  v                                v
          .pro/logs/session.jsonl             stdout (human-readable)
```

## Layer-by-layer

### CLI (`pro/cli.py`)

Thin argparse wrapper. Knows the four subcommands and the default paths;
delegates everything else to the layer below.

### RefereeRecovery (`pro/referee_recovery.py`)

Decides whether a new process can take over from a dead one. Reads the
pidfile, asks `psutil.pid_exists` whether the recorded pid is still alive,
and — if not — parses the manifest and returns a resume state pointing at
the next PENDING row. If anything is ambiguous (corrupt manifest, etc.) it
raises `HumanInterventionRequired` so a human can decide.

### Manifest (`pro/manifest.py`)

A markdown file with YAML frontmatter and a markdown table. The manifest is
the source of truth for what work to do and in what order. Updates are
written atomically (via `atomic_write`) and parsed defensively: cells that
contain newlines or `|` are base64-encoded with a `b64:` prefix on write and
decoded only when the prefix is present on read.

### StateStore (`pro/state_store.py`, `pro/database.py`)

`StateStore` is an ABC. `SQLiteStateStore` is the only implementation: a
single SQLite file with `PRAGMA journal_mode=WAL` and `PRAGMA synchronous=
NORMAL`. Two tables: `session` and `runner`. The store scrubs API keys /
secrets out of any dict-shaped value before it ever reaches a column.

### CheckpointManager (`pro/checkpoint.py`)

Copies a source tree into `.pro/checkpoints/{label}/` and writes a
`manifest.json` containing `{rel_path: sha256_hex}`. `verify()` re-hashes
every file and compares; `restore()` refuses to run if `verify()` is False,
so a half-written checkpoint is never applied.

### RunnerManager (`pro/runner.py`)

Async subprocess wrapper around the docker CLI. Every `docker run` argv
includes the hardened flag set (read-only, --cap-drop=ALL, --network=none,
non-root, resource limits, pids-limit). Calls `asyncio.create_subprocess_exec`
for every docker operation — no blocking subprocess.

### ExceptionProtocol (`pro/exceptions.py`)

Classifies failures (via `ErrorClassifier`), tracks retries (via
`CircuitBreaker`, default 2 retries per index), and on a non-retryable
failure takes a checkpoint and rewrites the affected manifest row to
`PENDING` with a `HUMAN_INTERVENTION_REQUIRED` verification message.

### TokenClamp (`pro/token_clamp.py`)

Three-tier budget guard. `estimate()` is pre-flight; `stream_chunk()` is the
incremental count during streaming (flushing `output/partial.log` every 512
chars); `audit()` is the post-call reconciliation. Crossing the hard
threshold (95% by default) raises `TokenBudgetExceeded`.

### ErrorClassifier (`pro/error_classifier.py`)

Regex-based. Returns one of `RETRYABLE`, `NON_RETRYABLE`, or `UNKNOWN`.
UNKNOWN is treated as NON_RETRYABLE by the protocol (fail-safe).

### Secrets (`pro/secrets.py`)

Whitelist of allowed env-var names; `load(key)` reads from `os.environ`;
`mask()` scrubs string output; `scrub_dict()` walks nested dicts/lists and
masks anything that looks like a secret. Nothing in this module writes to
disk.

### Telemetry (`pro/telemetry.py`)

Structured JSONL logs. One event per line, schema: `{level, event_type,
data}`. Mirrored to stdout as a compact human-readable summary. The file
is append-only and uses `atomic_write` for each append, so a torn line is
never observable.

### SecurityProfile (`pro/security.py`)

Owns the canonical list of mandatory docker flags. `build_flags(cfg)`
returns the argv; `validate(flags)` raises if any required flag is missing
or if any forbidden substring is present (e.g. `--privileged`, `-v /:/`).

### ProcessReaper (`pro/reaper.py`)

Walks `psutil.process_iter`, identifies orphans (ppid 1 / dead parent /
untracked), and SIGTERM-then-SIGKILLs them.

### Reaper module = `ProcessReaper`

No shell. All process control is via psutil. Logs every action through the
stdlib `logging` module under `pro.reaper`.

## On-disk state

```
.pro/
  referee.pid        # current process pid
  state.db           # SQLite state store (WAL-mode, scrubbed secrets)
  state.db-wal       # WAL file
  logs/
    session.jsonl    # structured event log (one JSON object per line)
  checkpoints/
    {label}/
      manifest.json  # {rel_path: sha256}
      files/         # the snapshotted tree
state/STOP           # graceful-shutdown flag (written by `pro stop`)
system_blueprint.md  # project-level rules + boundaries
manifest.md          # the work to do
```

## Crash & recovery invariants

1. Every state change is persisted via `atomic_write` (tmp file + filelock +
   `os.replace`). A crash mid-write leaves either the old or the new content,
   never a half-written file.
2. The SQLite state store uses WAL, so a crash never corrupts a transaction.
3. The pidfile is the freshness signal. A new referee detects a stale
   pidfile via `psutil.pid_exists` and decides to recover.
4. A checkpoint is *only* valid if `verify()` returns True. A corrupt
   checkpoint is reported, never applied.
5. Secret values are scrubbed at every storage boundary: state store, log
   file, dict-shaped payloads, telemetry. Secrets live in the environment
   only.

## Extension points

- **StateStore**: implement another backend (Postgres, Redis, …) by
  subclassing `StateStore`. The protocol layer doesn't care.
- **ErrorClassifier**: the regex set is a module-level list. Add a new tag
  by extending `_PATTERNS` and the `VALID_STATUSES` set in `exceptions.py`.
- **Runner**: replace `RunnerManager` with a non-docker backend (firecracker,
  gVisor) by re-implementing the same async surface area.
