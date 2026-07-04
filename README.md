# PRO — Persistent Resilient Orchestrator

[![CI](https://github.com/vsm7675-lnd/PRO--Persistent-Resilient-Orchestrator/actions/workflows/ci.yml/badge.svg)](https://github.com/vsm7675-lnd/PRO--Persistent-Resilient-Orchestrator/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue)](https://www.python.org/)

> A crash-proof, manifest-driven orchestrator that runs sandboxed tasks inside hardened Docker containers and always knows where to resume.

**PRO** turns a markdown table into a durable execution plan. Each row is a task. PRO creates a session, spawns an isolated container, waits for it to finish, records the result, takes a SHA256-verified checkpoint, and moves to the next row. If the orchestrator process is killed, the next instance recovers from the WAL-backed SQLite store + pidfile + checkpoint and continues exactly where the previous one left off.

---

## Table of contents

- [About](#about)
- [What PRO does](#what-pro-does)
- [What PRO does not do](#what-pro-does-not-do)
- [Is this a demo or a product?](#is-this-a-demo-or-a-product)
- [Upcoming path](#upcoming-path)
- [How it works](#how-it-works)
- [Quickstart](#quickstart)
- [Installation](#installation)
- [Usage](#usage)
- [Configuration](#configuration)
- [Testing](#testing)
- [Repository layout](#repository-layout)
- [License](#license)

---

## About

Modern agents and automation pipelines spend most of their time **not** inside a protected runtime. They read secrets, call APIs, write to the host filesystem, and keep critical state only in memory. When the process crashes, you lose progress, money, and sometimes data.

PRO is an experiment in the opposite design: every decision is durable from the start. The manifest is the source of truth. The state store is WAL-backed. Every runner is a short-lived, read-only, networkless container. Checkpoints are cryptographic. The orchestrator can die at any moment and the next instance will pick up the work safely.

If you have ever wondered *“what happens if this long-running agent gets restarted?”* — PRO is one possible answer.

---

## What PRO does

| Capability | How PRO handles it |
|---|---|
| **Manifest-driven execution** | Work is declared in a markdown table with YAML frontmatter. PRO runs rows in order. |
| **Hardened sandboxing** | Every task runs in a Docker container with `--read-only`, `--cap-drop=ALL`, `--network=none`, no-new-privileges, uid/gid `65532`, and a `tmpfs`-backed `/tmp`. |
| **Crash recovery** | A pidfile + SQLite WAL state store + checkpoints let a new referee instance resume after the old one dies. |
| **Container re-attachment** | If a referee crashes while a container is still running, the next instance can re-attach to that container instead of spawning a duplicate. |
| **Checkpointing** | SHA256-verified directory snapshots are created automatically when `checkpoint_policy.mode = per-step`. |
| **Exception protocol** | Non-retryable failures halt execution, take a checkpoint, and rewrite the manifest row to `PENDING` with a human-intervention note. |
| **Circuit breaker** | Per-row retry budget prevents infinite loops on flaky but retryable errors. |
| **Token budget guard** | Three-tier clamp (estimate, stream, hard audit) to avoid runaway LLM spend when LLM integration is wired in. |
| **Secret scrubbing** | API keys and other secret-shaped values are masked before they reach logs, telemetry, or the database. |
| **Signal handling** | `SIGINT`/`SIGTERM` triggers graceful shutdown: kill running containers and clean the pidfile. |
| **Cross-platform** | Runs on Linux, macOS, and Windows (with Windows-specific host-path deny-list). |

---

## What PRO does not do

Be honest about scope before you adopt it:

- **No DAG or branching.** Rows run sequentially. There is no conditional logic, loops, or dependencies between rows.
- **No cluster scheduling.** PRO executes on a single host. It will not distribute work across machines.
- **No built-in LLM yet.** The token clamp is wired, but there is no LLM streaming integration in the runner today.
- **No UI.** Everything is CLI-driven and file-driven.
- **Not a production orchestrator yet.** See the next section.

---

## Is this a demo or a product?

**Demo-ready. Production-curious. Not production-hardened.**

You can absolutely demo PRO today:

- `pro init` bootstraps a project in seconds.
- `pro run --dry-run` shows the execution plan.
- `pro run` executes real containers if Docker is installed.
- The test suite (166 tests, 3 Windows-only skips) proves the architecture end-to-end, including mocked docker, crash recovery, checkpoint restore, and signal handling.

For production, the foundation is solid, but a few things are still missing:

1. **Real task model.** Right now each row’s `DESCRIPTION` is executed as `sh -c "<description>"`. Production needs per-row images, commands, environment, and result verification.
2. **Real LLM integration.** Token clamping is wired, but no LLM calls happen inside the runner yet.
3. **Operational surface.** No metrics endpoint, dashboard, or alerting. Only JSONL telemetry.
4. **Load testing.** Large manifests and long-running containers have not been exercised under realistic load.
5. **Security audit.** Hardened flags are in place, but a third-party security review is recommended before running untrusted workloads.

If your use case is **“I want a small, auditable, crash-resilient runner for trusted local tasks”**, PRO is close. If your use case is **“I want to run arbitrary agent workloads from the internet”**, wait for the upcoming hardening phase.

---

## Upcoming path

| Milestone | Goal |
|---|---|
| **v0.2 — Runner task model** | Per-row image, command, env, and volumes; exit-code-based verification; optional custom verifier scripts. |
| **v0.3 — LLM wiring** | Integrate the token clamp with an LLM provider; stream responses through the runner; capture real token usage. |
| **v0.4 — Operational tooling** | Health endpoint, Prometheus-style metrics, structured logging improvements. |
| **v0.5 — Security hardening** | Podman support, seccomp profiles, optional rootless execution, third-party security review. |
| **v0.6 — Distribution** | Publish to PyPI, provide installable wheels, multi-arch Docker images. |

PRO is intentionally being built in public so each layer can be reviewed before the next is added.

---

## How it works

```text
┌─────────────┐     ┌──────────────┐     ┌─────────────────┐
│  manifest   │────▶│   Referee    │────▶│   State Store   │
│   (.md)     │     │   (cli.py)   │     │  (SQLite WAL)   │
└─────────────┘     └──────┬───────┘     └─────────────────┘
                           │
           ┌───────────────┼───────────────┐
           ▼               ▼               ▼
    ┌────────────┐  ┌──────────────┐  ┌─────────────┐
    │   Docker   │  │ Checkpoint   │  │  Telemetry  │
    │  runner    │  │   manager    │  │   (JSONL)   │
    └────────────┘  └──────────────┘  └─────────────┘
```

A typical run looks like this:

1. `pro run` starts the **referee**.
2. The referee checks for a stale pidfile and recovers the session from the WAL store.
3. It loads the manifest and finds the first `PENDING` row.
4. It marks the row `EXECUTING`, writes a runner row to SQLite, and spawns a container.
5. It polls the container until it exits, then captures logs and exit code.
6. On success: mark `COMPLETED`, reset the circuit breaker, take a checkpoint if configured.
7. On failure: classify the error, open the circuit breaker if needed, take a halt checkpoint, and rewrite the row to `PENDING` with `HUMAN_INTERVENTION_REQUIRED`.
8. If `SIGINT`/`SIGTERM` arrives, the loop stops, kills the running container, and cleans the pidfile.

The on-disk artifacts after a run:

```text
my-project/
├── manifest.md                 # source of truth, updated per row
├── system_blueprint.md         # policy: checkpoints, boundaries, exception handling
├── pro.config.yaml             # sandbox image, limits, token budget
├── .pro/
│   ├── state.db                # SQLite WAL session + runner state
│   ├── referee.pid             # live referee marker
│   ├── checkpoints/            # SHA256-verified snapshots
│   └── logs/session.jsonl      # structured telemetry
├── workspace/                  # shared with containers (rw)
├── state/                      # shared with containers (ro)
├── input/                      # shared with containers (ro)
└── output/                     # shared with containers (rw)
```

---

## Quickstart

```bash
# 1. Clone the repository
git clone https://github.com/vsm7675-lnd/PRO--Persistent-Resilient-Orchestrator.git
cd PRO--Persistent-Resilient-Orchestrator

# 2. Install
pip install -e ".[dev]"

# 3. Create a demo project
mkdir demo && cd demo
pro init

# 4. See what would run
pro run --dry-run

# 5. Run it for real (requires Docker)
docker build -f ../Dockerfile -t pro-runner:latest ..
pro run

# 6. Inspect the updated manifest
cat manifest.md
```

If Docker is not installed, `pro run` will print a friendly error and exit.

---

## Installation

### Requirements

- Python 3.11+
- Docker Desktop / Docker Engine (only for real container execution)

### Install from source

```bash
pip install -e ".[dev]"
```

### Build the runner image

PRO ships with a `Dockerfile` that produces the `pro-runner:latest` image referenced by `pro.config.yaml`:

```bash
docker build -f Dockerfile -t pro-runner:latest .
# or
docker compose build runner
```

---

## Usage

### CLI commands

```bash
pro init              # create .pro/, manifest.md, system_blueprint.md, pro.config.yaml
pro run               # start/referee and execute pending rows
pro run --dry-run     # plan only, no containers spawned
pro stop              # write STOP flag for graceful shutdown
pro resume            # restore last checkpoint and report resume index
```

Exit codes: `0` success, `1` generic error, `2` human stop required.

### A minimal manifest

```markdown
---
project: hello-world
version: 1
---

| INDEX | DESCRIPTION   | STATUS  | RUNNER | VERIFICATION |
| ---   | ---           | ---     | ---    | ---          |
| 0     | echo hello    | PENDING |        |              |
| 1     | echo goodbye  | PENDING |        |              |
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

### Configuration

`pro init` creates `pro.config.yaml`:

```yaml
llm:
  provider: openai
  model: gpt-4o-mini
  api_key_env: OPENAI_API_KEY
sandbox:
  image: pro-runner:latest
  memory_limit: 256m
  cpu_limit: '1.0'
  timeout: 30
tokens:
  budget: 10000
  estimate_threshold: 8000
  hard_threshold: 9500
```

See [`docs/usage.md`](docs/usage.md) for the full reference.

---

## Testing

```bash
# Full suite (no Docker required)
python -m pytest tests/

# Unit tests only
python -m pytest tests/unit/

# Integration tests only
python -m pytest tests/integration/

# With coverage
pytest --cov=pro --cov-report=term-missing
```

CI runs the same suite on Ubuntu, macOS, and Windows, plus a real Docker end-to-end test on Ubuntu.

---

## Repository layout

```text
src/pro/           # the package (one module per concern)
tests/unit/        # fast, mocked unit tests
tests/integration/ # end-to-end tests with mocked/real docker
docs/              # architecture + usage docs
Dockerfile         # runner image used by PRO
Dockerfile.pro     # optional image packaging the PRO CLI
docker-compose.yml # convenience compose setup
```

See [`docs/architecture.md`](docs/architecture.md) for how the modules fit together.

---

## License

PRO is licensed under the [Apache License 2.0](LICENSE).

---

## Acknowledgements

Built as a public exploration in durable, sandboxed orchestration. Contributions, issues, and security feedback are welcome.
