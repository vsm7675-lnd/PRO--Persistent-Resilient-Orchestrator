# Usage

This document covers the CLI, the configuration files, and the on-disk
artifacts you can read and edit by hand.

## CLI

`pro` is the command-line entry point. Run `pro --help` for the canonical
list; here's a tour.

```
pro <command> [options]

Commands:
  init     Create .pro/ + template blueprint and manifest.
  run      Start the referee and execute from the manifest.
  stop     Write the STOP flag for graceful shutdown.
  resume   Load the last session and continue from a checkpoint.
```

Exit codes:

| code | meaning                            |
| ---- | ---------------------------------- |
| 0    | success                            |
| 1    | generic error                      |
| 2    | human stop required                |

### `pro init`

Creates the standard directory layout if it doesn't already exist:

```
.pro/                 # per-project PRO state
  logs/               # structured JSONL event log
  checkpoints/        # SHA256-verified snapshots
state/                # runtime state (STOP flag, etc.)
system_blueprint.md   # project rules (only if missing)
manifest.md           # the work queue (only if missing)
```

Existing files are never overwritten; `pro init` is safe to re-run.

### `pro run [--manifest PATH] [--dry-run]`

Starts the recovery check and then either prints a plan (`--dry-run`) or
emits a structured plan derived from `RefereeRecovery` and the manifest
rows.

```
pro run --dry-run
pro run --manifest examples/demo_project/manifest.md
```

If recovery finds a live referee (`pidfile` points at a running process),
`pro run` exits with code 1 and prints the recovery state. Run `pro stop`
first, or use `pro resume` to recover the prior session.

### `pro stop [--state-dir PATH]`

Writes the literal string `STOP` into `<state-dir>/STOP`. The referee polls
this file between tasks and exits cleanly when it sees it. The default
state directory is `./state/`.

```
pro stop
pro stop --state-dir /var/lib/pro/state
```

### `pro resume [--pidfile PATH] [--manifest PATH] [--db PATH] [--checkpoint LABEL]`

Loads the last session via `RefereeRecovery`, restores the most recent (or
a specific) checkpoint into `.pro/last_restore/`, and reports the next
index to run.

```
pro resume
pro resume --checkpoint after-row-2
```

If the manifest is corrupt, the pidfile is malformed, or the state is
otherwise ambiguous, `pro resume` exits with code 2 (human stop required)
and prints a structured error to stderr.

## Configuration files

### `manifest.md`

A markdown file with YAML frontmatter and a five-column table. The
required columns are `INDEX`, `DESCRIPTION`, `STATUS`, `RUNNER`, and
`VERIFICATION`. The first two are the work; the last three are the
runtime state.

```markdown
---
project: hello-world
version: 1
---

| INDEX | DESCRIPTION   | STATUS     | RUNNER  | VERIFICATION |
| ---   | ---           | ---        | ---     | ---          |
| 0     | first task    | PENDING    |         |              |
| 1     | second task   | COMPLETED  | agent-a | ok           |
| 2     | third task    | PENDING    |         |              |
```

`STATUS` is one of `PENDING`, `EXECUTING`, `COMPLETED`, or the
exception-protocol-generated `PENDING` with a
`HUMAN_INTERVENTION_REQUIRED` verification message.

Cells that contain newlines or `|` are base64-encoded with a `b64:` prefix
by `Manifest` on write and decoded only when the prefix is seen on read, so
multi-line verification output is safe and accidental base64 strings are not
misinterpreted.

### `system_blueprint.md`

YAML frontmatter describing the project's hard rules.

```markdown
---
version: 1
project: hello-world
objective: print two lines
boundaries:
  - no-network
  - no-host-fs
exception_protocol:
  on_error: halt
checkpoint_policy:
  mode: per-step
  autosave: true
---
```

The required fields are `version`, `project`, and `checkpoint_policy.mode`.
`boundaries` and `objective` are advisory; the runtime enforces the docker
flag set (read-only, --cap-drop=ALL, --network=none, non-root) regardless.

### `pro.config.yaml` (optional, runtime configuration)

Loaded by `pro.config.load_config`. The schema is:

```yaml
llm:
  provider: openai           # or anthropic, google, etc.
  model: gpt-4o-mini
  api_key_env: OPENAI_API_KEY  # the NAME of the env var, never the key
sandbox:
  image: alpine:3
  memory_limit: 256m
  cpu_limit: "0.5"
  timeout: 300
tokens:
  budget: 1000000
  estimate_threshold: 200000
  hard_threshold: 900000
```

API keys are read from the environment variable named in `api_key_env`.
The key value itself is never written to disk, the database, or the log
file.

## On-disk state

After a few runs you'll see:

```
.pro/
  referee.pid         # written on start, deleted on stop
  state.db            # SQLite state store (WAL mode)
  state.db-wal        # write-ahead log
  logs/
    session.jsonl     # structured event log
  checkpoints/
    pre-001/
      manifest.json
      files/
    after-002/
      manifest.json
      files/
state/STOP            # written by `pro stop`
```

`session.jsonl` is one JSON object per line. Each line has the shape
`{"level": "...", "event_type": "...", "data": {...}}`. It is safe to
`cat`, `grep`, and `jq`. The ErrorClassifier consumes the `data.stderr`
field of `ERROR` events to decide whether a failure is retryable, so
the log is also the input to the exception protocol.

## Environment variables

PRO uses the following environment variables:

| variable               | purpose                                          |
| ---------------------- | ------------------------------------------------ |
| `OPENAI_API_KEY`       | OpenAI API key (used when `api_key_env` says so) |
| `ANTHROPIC_API_KEY`    | Anthropic API key                                |
| `GOOGLE_API_KEY`       | Google API key                                   |
| `AZURE_OPENAI_API_KEY` | Azure OpenAI key                                 |
| `HUGGINGFACEHUB_API_TOKEN` | HuggingFace token                            |
| `GITHUB_TOKEN`         | GitHub token                                     |
| `AWS_ACCESS_KEY_ID`    | AWS access key id                                |
| `AWS_SECRET_ACCESS_KEY` | AWS secret access key                           |
| `SLACK_BOT_TOKEN`      | Slack bot token                                  |
| `PRO_API_KEY`          | Catch-all PRO API key                            |

Only variables on this whitelist can be loaded via `pro.secrets.load()`.
Any other name raises `SecretsError`.

## Exit codes, again

The CLI returns:

- **0** — success.
- **1** — generic error: bad arguments, missing file, docker failure.
- **2** — human stop required: the recovery layer could not safely
  auto-resume (corrupt manifest, ambiguous state, etc.). The human must
  read the structured error and decide what to do.

The `EXCEPTION_PROTOCOL` is the runtime analogue: when a task fails with
a non-retryable error, PRO rewrites the row to `PENDING` with a
`HUMAN_INTERVENTION_REQUIRED` verification message, takes a checkpoint
named `halt-{index}`, and the CLI exit code reflects the stop request.


