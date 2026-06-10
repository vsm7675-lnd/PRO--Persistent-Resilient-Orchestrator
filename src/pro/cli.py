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
import sys
from typing import List, Optional

from pro.atomic_fs import atomic_write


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


# ---------------------------------------------------------------- helpers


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

    if not os.path.exists(bp_path):
        atomic_write(bp_path, BLUEPRINT_TEMPLATE)
    if not os.path.exists(mf_path):
        atomic_write(mf_path, MANIFEST_TEMPLATE)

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

    if not os.path.isfile(manifest_path):
        print(f"manifest not found: {manifest_path}", file=sys.stderr)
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
    # We just iterate the manifest and emit a structured plan; actual runner
    # wiring lives in later phases.
    m = Manifest(manifest_path)
    print(
        json.dumps(
            {
                "rows": [
                    {
                        "index": i,
                        "description": row.get("DESCRIPTION", ""),
                        "status": row.get("STATUS", ""),
                    }
                    for i, row in enumerate(m.rows)
                ]
            },
            indent=2,
        )
    )
    return EXIT_OK


def cmd_run(args: argparse.Namespace) -> int:
    """Dispatcher for the `run` subcommand."""
    if args.dry_run:
        return asyncio.run(_run_dry(args.manifest))
    return asyncio.run(_run_real(args.manifest))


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
    from pro.referee_recovery import (
        HumanInterventionRequired,
        RefereeRecovery,
    )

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
    # CheckpointManager joins (base_dir, ".pro", "checkpoints"). We pass
    # the cwd so the resulting root is `.pro/checkpoints` (matching
    # DEFAULT_CHECKPOINTS_DIR above), not `.pro/.pro/checkpoints`.
    mgr = CheckpointManager(".")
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
        print(f"error: {e}", file=sys.stderr)
        return EXIT_ERROR
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
