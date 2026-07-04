"""Command-line interface for the pro system.

Subcommands:
    init    — create .pro/, system_blueprint.md template, manifest.md template
    run     — start referee, begin execution from manifest state
    stop    — write /state/STOP, graceful shutdown
    resume  — load last session, continue from checkpoint

Exit codes:
    0  success
    1  generic error
    2  human stop required

Stdlib argparse only (no click, no typer).
"""

import argparse
import asyncio
import json
import os
import shutil
import signal
import sys
import time
from typing import List, Optional

from pro.atomic_fs import atomic_write
from pro.referee_recovery import HumanInterventionRequired


# Exit codes
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_HUMAN_STOP = 2


# Default relative paths the CLI writes to
DEFAULT_PRO_DIR = ".pro"
DEFAULT_BLUEPRINT = "system_blueprint.md"
DEFAULT_MANIFEST = "manifest.md"
DEFAULT_STATE_DIR = "state"
DEFAULT_STOP_FLAG = "STOP"
DEFAULT_DB = ".pro/state.db"
DEFAULT_PIDFILE = ".pro/referee.pid"
DEFAULT_CHECKPOINTS_DIR = ".pro/checkpoints"
DEFAULT_CONFIG = "pro.config.yaml"


BLUEPRINT_TEMPLATE = (
    "---\n"
    "version: 1\n"
    "project: my-project\n"
    "objective: |\n"
    "  Describe the project's objective here.\n"
    "boundaries:\n"
    "  - no-network\n"
    "  - no-host-fs\n"
    "exception_protocol:\n"
    "  on_error: halt\n"
    "checkpoint_policy:\n"
    "  mode: per-step\n"
    "  autosave: true\n"
    "---\n"
)

MANIFEST_TEMPLATE = (
    "---\n"
    "project: my-project\n"
    "version: 1\n"
    "---\n"
    "\n"
    "| INDEX | DESCRIPTION | STATUS | RUNNER | VERIFICATION |\n"
    "| --- | --- | --- | --- | --- |\n"
    "| 0 | first task | PENDING |  |  |\n"
    "| 1 | second task | PENDING |  |  |\n"
)

CONFIG_TEMPLATE = (
    "---\n"
    "llm:\n"
    "  provider: openai\n"
    "  model: gpt-4o-mini\n"
    "  api_key_env: OPENAI_API_KEY\n"
    "sandbox:\n"
    "  image: pro-runner:latest\n"
    "  memory_limit: 256m\n"
    "  cpu_limit: '1.0'\n"
    "  timeout: 30\n"
    "tokens:\n"
    "  budget: 10000\n"
    "  estimate_threshold: 8000\n"
    "  hard_threshold: 9500\n"
)


# ---------------------------------------------------------------- globals

# Set to True by the SIGINT/SIGTERM handler. The async loop polls this
# between manifest rows and between is_alive() polls.
_shutdown_requested = False


def _handle_signal(signum: int, _frame) -> None:
    global _shutdown_requested
    _shutdown_requested = True


# ---------------------------------------------------------------- helpers


def _stop_flag_exists(state_dir: str = DEFAULT_STATE_DIR) -> bool:
    return os.path.isfile(os.path.join(state_dir, DEFAULT_STOP_FLAG))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pro",
        description="Orchestrate sandboxed runner sessions with manifest + checkpoints.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="Create .pro/ + template blueprint and manifest.")

    p_run = sub.add_parser("run", help="Start the referee and execute from the manifest.")
    p_run.add_argument("--manifest", default=DEFAULT_MANIFEST, help="Path to manifest.md.")
    p_run.add_argument(
        "--dry-run",
        action="store_true",
        help="Plan the work but don't actually spawn runners.",
    )

    p_stop = sub.add_parser("stop", help="Write the STOP flag for graceful shutdown.")
    p_stop.add_argument(
        "--state-dir", default=DEFAULT_STATE_DIR, help="Directory the STOP flag lives in."
    )

    p_resume = sub.add_parser("resume", help="Load the last session and continue from a checkpoint.")
    p_resume.add_argument(
        "--pidfile", default=DEFAULT_PIDFILE, help="Path to the referee pidfile."
    )
    p_resume.add_argument(
        "--manifest", default=DEFAULT_MANIFEST, help="Path to manifest.md."
    )
    p_resume.add_argument(
        "--db", default=DEFAULT_DB, help="Path to the SQLite state store."
    )
    p_resume.add_argument(
        "--checkpoint",
        default=None,
        help="Optional checkpoint label to restore. If omitted, the last one is used.",
    )

    return parser


# ---------------------------------------------------------------- commands


def cmd_init(args: argparse.Namespace) -> int:
    """Create .pro/, system_blueprint.md, and manifest.md if missing."""
    os.makedirs(DEFAULT_PRO_DIR, exist_ok=True)
    os.makedirs(DEFAULT_STATE_DIR, exist_ok=True)
    # Checkpoint + log subdirectories (used by later phases)
    os.makedirs(DEFAULT_CHECKPOINTS_DIR, exist_ok=True)
    os.makedirs(os.path.join(DEFAULT_PRO_DIR, "logs"), exist_ok=True)

    bp_path = DEFAULT_BLUEPRINT
    mf_path = DEFAULT_MANIFEST
    cfg_path = DEFAULT_CONFIG

    if not os.path.exists(bp_path):
        atomic_write(bp_path, BLUEPRINT_TEMPLATE)
    if not os.path.exists(mf_path):
        atomic_write(mf_path, MANIFEST_TEMPLATE)
    if not os.path.exists(cfg_path):
        atomic_write(cfg_path, CONFIG_TEMPLATE)

    print(
        json.dumps(
            {
                "created": [
                    DEFAULT_PRO_DIR,
                    DEFAULT_STATE_DIR,
                    DEFAULT_CHECKPOINTS_DIR,
                    os.path.join(DEFAULT_PRO_DIR, "logs"),
                ],
                "blueprint": bp_path if os.path.exists(bp_path) else None,
                "manifest": mf_path if os.path.exists(mf_path) else None,
                "config": cfg_path if os.path.exists(cfg_path) else None,
            },
            indent=2,
        )
    )
    return EXIT_OK


async def _run_dry(manifest_path: str) -> int:
    """Plan-only path: load the manifest, list the next pending row, exit."""
    from pro.manifest import Manifest

    if not os.path.isfile(manifest_path):
        print(f"manifest not found: {manifest_path}", file=sys.stderr)
        return EXIT_ERROR
    m = Manifest(manifest_path)
    nxt = m.get_next_pending()
    plan = {
        "dry_run": True,
        "manifest_path": manifest_path,
        "rows": len(m.rows),
        "next_pending": nxt,
    }
    print(json.dumps(plan, indent=2))
    return EXIT_OK


async def _run_real(manifest_path: str) -> int:
    """Real-run path: instantiate a referee, iterate manifest rows."""
    from pro.manifest import Manifest
    from pro.referee_recovery import RefereeRecovery
    from pro.database import SQLiteStateStore
    from pro.runner import RunnerManager, RunnerError
    from pro.checkpoint import CheckpointManager
    from pro.exceptions import ExceptionProtocol
    from pro.telemetry import Telemetry
    from pro.reaper import ProcessReaper
    from pro.blueprint import Blueprint
    from pro.config import load_config
    from pro.token_clamp import TokenClamp, TokenBudgetExceeded

    if not os.path.isfile(manifest_path):
        print(f"manifest not found: {manifest_path}", file=sys.stderr)
        return EXIT_ERROR

    # Fail fast if docker is not installed. Running the loop only to hit a
    # raw FileNotFoundError is a poor user experience.
    if shutil.which("docker") is None:
        print(
            "error: Docker is not installed or not on your PATH.\n"
            "       PRO requires Docker to spawn sandboxed runner containers.\n"
            "       Install Docker Desktop (https://www.docker.com/products/docker-desktop/) "
            "and make sure `docker --version` works in this terminal.",
            file=sys.stderr,
        )
        return EXIT_ERROR

    # Recovery step first — bail out cleanly if a stale pidfile or corrupt
    # manifest requires a human.
    rec = RefereeRecovery()
    state = rec.recover(
        pidfile=DEFAULT_PIDFILE,
        db_path=DEFAULT_DB,
        manifest_path=manifest_path,
    )
    print(json.dumps(state, indent=2))
    if state.get("action") == "no_action":
        # A live referee is already running.
        return EXIT_ERROR

    # Write our pidfile so subsequent runs can detect us.
    os.makedirs(os.path.dirname(DEFAULT_PIDFILE) or ".", exist_ok=True)
    atomic_write(DEFAULT_PIDFILE, str(os.getpid()) + "\n")

    # Open the state store and create a session row.
    store = SQLiteStateStore(DEFAULT_DB)
    sid = store.create_session(manifest_path)
    store.commit()

    # Derive project root from the manifest path so that paths are correct
    # even when the manifest lives in a subdirectory.
    project_root = os.path.dirname(os.path.abspath(manifest_path)) or "."

    # Load blueprint if present (used for checkpoint policy & exception protocol).
    blueprint = None
    bp_path = os.path.join(project_root, DEFAULT_BLUEPRINT)
    if os.path.isfile(bp_path):
        try:
            blueprint = Blueprint(bp_path)
        except Exception as e:
            print(f"warning: could not load blueprint: {e}", file=sys.stderr)

    # Load config if present (used for sandbox image, limits, token budget).
    config = None
    config_path = os.path.join(project_root, "pro.config.yaml")
    if os.path.isfile(config_path):
        try:
            config = load_config(config_path)
        except Exception as e:
            print(f"warning: could not load config: {e}", file=sys.stderr)

    # Wire token clamp if the config provides a budget.
    clamp = None
    if config and getattr(config, "tokens", None):
        try:
            clamp = TokenClamp(
                budget=config.tokens.budget,
                thresholds={
                    "estimate_warn": config.tokens.estimate_threshold / config.tokens.budget,
                    "hard": config.tokens.hard_threshold / config.tokens.budget,
                },
                output_dir=os.path.join(project_root, "output"),
            )
        except Exception as e:
            telemetry.log_event("WARNING", "referee.token_clamp_init", {"error": str(e)})

    # Initialize subsystems.
    mgr = RunnerManager(
        workspace_dir=os.path.join(project_root, "workspace"),
        state_dir=os.path.join(project_root, "state"),
        input_dir=os.path.join(project_root, "input"),
        output_dir=os.path.join(project_root, "output"),
        blueprint_path=bp_path if blueprint else None,
    )
    ck_mgr = CheckpointManager(project_root)
    protocol = ExceptionProtocol(
        checkpoint_manager=ck_mgr,
        workspace_dir=os.path.join(project_root, "workspace"),
    )
    telemetry = Telemetry()
    reaper = ProcessReaper()

    try:
        # Clean up any orphan docker processes from prior crashed sessions.
        try:
            reaper.reap_all()
        except Exception:
            pass

        manifest = Manifest(manifest_path)
        start_index = state.get("next_index") or 0
        if isinstance(start_index, str):
            start_index = int(start_index)

        telemetry.log_event(
            "INFO",
            "referee.start",
            {"session": sid, "manifest": manifest_path, "start_index": start_index},
        )

        # Default sandbox image falls back to alpine:latest.
        image = "alpine:latest"
        if config and getattr(config, "sandbox", None) and config.sandbox.image:
            image = config.sandbox.image

        # Build resource limits from config.
        limits: dict = {}
        if config and getattr(config, "sandbox", None):
            limits = {
                "memory": config.sandbox.memory_limit,
                "cpus": config.sandbox.cpu_limit,
                "timeout": str(config.sandbox.timeout),
            }

        for i in range(start_index, len(manifest.rows)):
            # Graceful shutdown checks.
            if _shutdown_requested:
                telemetry.log_event(
                    "INFO", "referee.shutdown", {"index": i, "reason": "signal"}
                )
                return EXIT_ERROR

            if _stop_flag_exists():
                telemetry.log_event("INFO", "referee.stop_flag", {"index": i})
                return EXIT_OK

            row = manifest.rows[i]
            status = (row.get("STATUS") or "").upper()
            if status not in ("PENDING", "EXECUTING"):
                continue

            # Circuit-breaker guard.
            if protocol.breaker.is_open(i):
                telemetry.log_event(
                    "ERROR", "referee.breaker_open", {"index": i}
                )
                return EXIT_ERROR

            description = row.get("DESCRIPTION", "true")

            # Pre-flight token budget check.
            if clamp:
                try:
                    clamp.estimate(description)
                except TokenBudgetExceeded as e:
                    telemetry.log_event(
                        "ERROR", "referee.token_budget", {"index": i, "error": str(e)}
                    )
                    return EXIT_ERROR

            # Mark row as EXECUTING and persist.
            try:
                manifest.update_status(i, "EXECUTING", runner="", verification="")
            except Exception as e:
                telemetry.log_event(
                    "ERROR",
                    "referee.manifest_update_failed",
                    {"index": i, "error": str(e)},
                )
                return EXIT_ERROR

            # Before spawning, check if a prior crashed referee left a live
            # container for this row. If so, re-attach instead of spawning
            # a duplicate.
            runner_id = None
            rid = None
            existing = [
                r for r in store.list_runners(sid)
                if r["index"] == i and r.get("container_id") and r["status"] in ("EXECUTING", "RUNNING")
            ]
            for row in existing:
                try:
                    candidate = await mgr.attach(row["container_id"])
                    runner_id = candidate
                    rid = row["id"]
                    telemetry.log_event(
                        "INFO", "referee.reattach", {"index": i, "container_id": row["container_id"]}
                    )
                    break
                except RunnerError:
                    pass

            if runner_id is None:
                # No live container to re-attach; spawn a fresh one.
                with store.transaction():
                    rid = store.add_runner(
                        sid, index=i, status="EXECUTING", started=time.time()
                    )

                try:
                    runner_id = await mgr.spawn(
                        image=image,
                        command=["sh", "-c", description],
                        limits=limits,
                    )
                except RunnerError as e:
                    telemetry.log_event(
                        "ERROR", "referee.spawn_failed", {"index": i, "error": str(e)}
                    )
                    protocol.handle(
                        {
                            "index": i,
                            "stderr": str(e),
                            "exit_code": -1,
                            "runner": rid,
                        },
                        manifest,
                    )
                    return EXIT_ERROR

                with store.transaction():
                    store.update_runner(
                        rid, status="RUNNING", container_id=mgr._runners[runner_id]["container_id"]
                    )

            # Poll until the container exits.
            try:
                while await mgr.is_alive(runner_id):
                    await asyncio.sleep(1)
                    if _shutdown_requested:
                        break
            except RunnerError:
                pass

            if _shutdown_requested:
                await mgr.kill(runner_id)
                return EXIT_ERROR

            # Gather exit code and logs.
            exit_code = -1
            try:
                exit_code = await mgr.wait(runner_id)
            except RunnerError:
                pass

            stdout = ""
            stderr = ""
            try:
                stdout, stderr = await mgr.get_logs(runner_id)
            except RunnerError:
                pass

            with store.transaction():
                store.update_runner(
                    rid,
                    status="COMPLETED" if exit_code == 0 else "FAILED",
                    ended=time.time(),
                )

            if exit_code == 0:
                # Success path.
                try:
                    manifest.update_status(
                        i, "COMPLETED", runner=runner_id, verification="ok"
                    )
                except Exception as e:
                    telemetry.log_event(
                        "WARNING",
                        "referee.manifest_update_warn",
                        {"index": i, "error": str(e)},
                    )

                protocol.breaker.reset(i)

                # Checkpoint if the blueprint requests per-step mode.
                if (
                    blueprint
                    and blueprint.checkpoint_policy().get("mode") == "per-step"
                ):
                    ws_dir = os.path.join(project_root, "workspace")
                    if os.path.isdir(ws_dir):
                        try:
                            ck_mgr.create(ws_dir, f"step-{i}")
                            telemetry.log_event(
                                "INFO",
                                "referee.checkpoint",
                                {"index": i, "label": f"step-{i}"},
                            )
                        except Exception as e:
                            telemetry.log_event(
                                "WARNING",
                                "referee.checkpoint_warn",
                                {"index": i, "error": str(e)},
                            )

                telemetry.log_event(
                    "INFO", "referee.row_completed", {"index": i, "runner": runner_id}
                )
                # Post-row token audit: reset the clamp for the next row.
                if clamp:
                    try:
                        clamp.audit(clamp.used)
                    except TokenBudgetExceeded as e:
                        telemetry.log_event(
                            "WARNING", "referee.token_audit", {"index": i, "error": str(e)}
                        )
            else:
                # Failure path: classify and apply exception protocol.
                protocol.handle(
                    {
                        "index": i,
                        "stderr": stderr,
                        "exit_code": exit_code,
                        "runner": runner_id,
                    },
                    manifest,
                )
                if protocol.breaker.is_open(i):
                    telemetry.log_event(
                        "ERROR", "referee.halt", {"index": i}
                    )
                    return EXIT_HUMAN_STOP

        # All rows processed (or none were pending).
        with store.transaction():
            store.update_session(sid, status="COMPLETED")
        telemetry.log_event("INFO", "referee.done", {"session": sid})
        return EXIT_OK

    except HumanInterventionRequired:
        raise
    except FileNotFoundError as e:
        # Typically docker is not installed or not on PATH.
        telemetry.log_event("CRITICAL", "referee.missing_binary", {"error": str(e)})
        return EXIT_ERROR
    except Exception as e:  # pragma: no cover - catch-all for unexpected loop errors
        telemetry.log_event("CRITICAL", "referee.crash", {"error": str(e)})
        raise
    finally:
        # Best-effort session finalisation.
        try:
            with store.transaction():
                store.update_session(sid, status="PAUSED")
        except Exception:
            pass
        store.close()
        try:
            await mgr.aclose()
        except Exception:
            pass
        try:
            os.unlink(DEFAULT_PIDFILE)
        except OSError:
            pass


def cmd_run(args: argparse.Namespace) -> int:
    """Dispatcher for the `run` subcommand."""
    if args.dry_run:
        return asyncio.run(_run_dry(args.manifest))

    # Install signal handlers before entering the async loop so that
    # SIGINT/SIGTERM set the shutdown flag and the loop can clean up.
    original_sigint = None
    original_sigterm = None
    try:
        if hasattr(signal, "SIGINT"):
            original_sigint = signal.signal(signal.SIGINT, _handle_signal)
        if hasattr(signal, "SIGTERM"):
            original_sigterm = signal.signal(signal.SIGTERM, _handle_signal)
        return asyncio.run(_run_real(args.manifest))
    finally:
        if original_sigint is not None:
            signal.signal(signal.SIGINT, original_sigint)
        if original_sigterm is not None:
            signal.signal(signal.SIGTERM, original_sigterm)
        # Also reset the flag so later CLI invocations in the same process
        # (e.g. tests) are not affected.
        global _shutdown_requested
        _shutdown_requested = False


def cmd_stop(args: argparse.Namespace) -> int:
    """Write the STOP flag into the state directory."""
    os.makedirs(args.state_dir, exist_ok=True)
    flag_path = os.path.join(args.state_dir, DEFAULT_STOP_FLAG)
    atomic_write(flag_path, "STOP\n")
    print(f"wrote {flag_path}")
    return EXIT_OK


def cmd_resume(args: argparse.Namespace) -> int:
    """Resume from the last session + checkpoint."""
    from pro.checkpoint import CheckpointManager
    from pro.referee_recovery import RefereeRecovery

    rec = RefereeRecovery()
    try:
        state = rec.recover(args.pidfile, args.db, args.manifest)
    except HumanInterventionRequired as e:
        print(
            json.dumps(
                {
                    "exit_code": EXIT_HUMAN_STOP,
                    "reason": e.reason,
                    "details": e.details,
                },
                indent=2,
            ),
            file=sys.stderr,
        )
        return EXIT_HUMAN_STOP

    if state.get("action") != "resume":
        print(json.dumps(state, indent=2))
        return EXIT_OK if state.get("action") == "no_action" else EXIT_ERROR

    # If a specific checkpoint label is requested, restore from it.
    ck_root = DEFAULT_CHECKPOINTS_DIR
    if not os.path.isdir(ck_root):
        print(
            json.dumps(
                {
                    "exit_code": EXIT_ERROR,
                    "reason": f"no checkpoints directory at {ck_root!r}",
                },
                indent=2,
            ),
            file=sys.stderr,
        )
        return EXIT_ERROR
    # Derive the project root from the manifest path so that resumes
    # work correctly when the manifest lives in a subdirectory.
    project_root = os.path.dirname(os.path.abspath(args.manifest)) or "."
    mgr = CheckpointManager(project_root)
    items = mgr.list()

    if not items:
        print(
            json.dumps(
                {
                    "exit_code": EXIT_ERROR,
                    "reason": "no checkpoints available",
                },
                indent=2,
            ),
            file=sys.stderr,
        )
        return EXIT_ERROR
    label = args.checkpoint or items[0]["label"]
    target = ".pro/last_restore"
    if not mgr.verify(label):
        return EXIT_ERROR
    mgr.restore(label, target)
    out = {
        "action": "resumed",
        "checkpoint": label,
        "restored_to": target,
        "next_index": state.get("next_index"),
        "last_completed_index": state.get("last_completed_index"),
    }
    print(json.dumps(out, indent=2))
    return EXIT_OK


# ---------------------------------------------------------------- main


def main(argv: Optional[List[str]] = None) -> int:
    """Parse argv, dispatch to the right command, return the exit code."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            return cmd_init(args)
        if args.command == "run":
            return cmd_run(args)
        if args.command == "stop":
            return cmd_stop(args)
        if args.command == "resume":
            return cmd_resume(args)
    except HumanInterventionRequired as e:
        print(
            json.dumps(
                {"exit_code": EXIT_HUMAN_STOP, "reason": e.reason, "details": e.details},
                indent=2,
            ),
            file=sys.stderr,
        )
        return EXIT_HUMAN_STOP
    except Exception as e:  # pragma: no cover - last-ditch safety net
        msg = str(e)
        from pro.secrets import mask
        safe_msg = mask(msg)
        print(f"error: {safe_msg}", file=sys.stderr)
        return EXIT_ERROR
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
