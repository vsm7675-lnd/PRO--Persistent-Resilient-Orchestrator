# PRO

**PRO** is a crash-proof, manifest-driven orchestration system for running
sandboxed tasks. Each task is a row in a markdown manifest; PRO spins up an
isolated container, executes the task, records the outcome, and writes a
SHA256-verified checkpoint. If the orchestrator (the "referee") dies at any
point, the next instance can recover the in-flight session from the WAL-backed
SQLite store + a pidfile + the most recent intact checkpoint.

PRO is designed to be small, auditable, and dependency-light: it uses the
Python standard library for everything except a handful of well-known packages
(`pyyaml`, `pydantic`, `tiktoken`, `psutil`, `filelock`).

## What PRO is

- A **manifest executor**: a markdown file describes the work; PRO executes the
  rows, in order, one at a time.
- A **sandbox runner**: every task runs in a Docker container with the host
  filesystem, network, and capabilities all denied. The only writable area is
  the workspace, and even that is a bind mount.
- A **checkpoint engine**: every completed milestone is recorded as a SHA256
  manifest, so a mid-flight crash can roll back to a known-good state.
- A **session recoverer**: pidfile + WAL state store + checkpoint = resumable.
- A **budget guard**: token accounting with three tiers (estimate, stream,
  hard kill) so a runaway plan can't burn the entire budget.
- A **secret-safe orchestrator**: API keys live in environment variables only
  and are scrubbed from any dict-shaped payload before it touches the database
  or logs.

## What PRO is *not*

- A general workflow engine. Rows are static; there is no DAG, no branching.
- A cluster scheduler. PRO runs on a single host.
- A UI. Everything is the CLI and the on-disk artifacts (manifest, checkpoint
  tree, state db, log files).

## Quickstart

```bash
# 1. Install (editable)
pip install -e .

# 2. Initialise a project (creates .pro/, manifest.md, system_blueprint.md)
cd my-project
pro init

# 3. Edit the manifest
$EDITOR manifest.md

# 4. Dry-run to see what would happen
pro run --dry-run

# 5. Run for real
pro run

# 6. If a task blows up, stop and resume
pro stop
pro resume
```

## Install

PRO requires Python 3.11+ and Docker (for actual runner execution; everything
else works without Docker).

```bash
# Clone and install
git clone <repo-url> pro
cd pro
pip install -e .

# Or install the runtime deps only
pip install pyyaml pydantic tiktoken psutil filelock
```

### Optional: pre-pull the runner image

```bash
docker pull alpine:3
```

## Example usage

### A minimal manifest

```markdown
---
project: hello-world
version: 1
---

| INDEX | DESCRIPTION           | STATUS | RUNNER | VERIFICATION |
| ---   | ---                   | ---    | ---    | ---          |
| 0     | print hello           | PENDING |       |              |
| 1     | print goodbye         | PENDING |       |              |
```

### A minimal blueprint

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

### CLI

```bash
$ pro init
$ pro run --dry-run
{
  "dry_run": true,
  "manifest_path": "manifest.md",
  "rows": 2,
  "next_pending": [0, "print hello"]
}
$ pro run
$ pro resume
$ pro stop
```

Exit codes: `0` success, `1` generic error, `2` human stop required.

## Repository layout

```
src/pro/           # the package (one module per concern)
tests/unit/        # fast, mocked unit tests
tests/integration/ # end-to-end tests with mocked docker / LLM
docs/              # architecture + usage docs
examples/          # runnable example projects
```

See [`docs/architecture.md`](docs/architecture.md) for how the modules fit
together, and [`docs/usage.md`](docs/usage.md) for the full command reference
and configuration guide.

## License

TBD.
