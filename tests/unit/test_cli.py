"""Tests for pro.cli. Stdlib argparse, no click/typer."""

import contextlib
import io
import json
import os

import pytest

from pro import cli
from pro.cli import main


# ---------------------------------------------------------------- helpers


@contextlib.contextmanager
def _chdir(path):
    """Context manager: chdir into `path` for the duration of the block."""
    prev = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(prev)


# ---------------------------------------------------------------- tests


def test_init_creates_correct_structure(tmp_path) -> None:
    """`init` creates .pro/, blueprint, manifest, and supporting directories."""
    with _chdir(str(tmp_path)):
        rc = main(["init"])
        assert rc == cli.EXIT_OK

        assert os.path.isdir(".pro")
        assert os.path.isdir(".pro/logs")
        assert os.path.isdir("state")
        assert os.path.isdir(".pro/checkpoints")
        assert os.path.isfile("system_blueprint.md")
        assert os.path.isfile("manifest.md")
        assert os.path.isfile("pro.config.yaml")

        with open("system_blueprint.md", "r", encoding="utf-8") as f:
            bp = f.read()
        for key in ("version:", "project:", "checkpoint_policy:"):
            assert key in bp

        with open("pro.config.yaml", "r", encoding="utf-8") as f:
            cfg = f.read()
        for key in ("llm:", "sandbox:", "tokens:"):
            assert key in cfg

        from pro.manifest import Manifest

        m = Manifest(os.path.abspath("manifest.md"))
        assert len(m.rows) >= 1
        assert m.get_next_pending() is not None


def test_init_is_idempotent(tmp_path) -> None:
    """Running `init` twice does not error and does not destroy existing files."""
    with _chdir(str(tmp_path)):
        assert main(["init"]) == cli.EXIT_OK
        with open("manifest.md", "a", encoding="utf-8") as f:
            f.write("| 99 | extra | PENDING |  |  |\n")
        assert main(["init"]) == cli.EXIT_OK
        with open("manifest.md", "r", encoding="utf-8") as f:
            after = f.read()
        assert "extra" in after


def test_run_dry_run_uses_mocks(tmp_path) -> None:
    """`run --dry-run` must not spawn any real runners; it prints a plan only."""
    with _chdir(str(tmp_path)):
        assert main(["init"]) == cli.EXIT_OK

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = main(["run", "--dry-run", "--manifest", "manifest.md"])
        assert rc == cli.EXIT_OK
        out = buf.getvalue()
        plan = json.loads(out)
        assert plan["dry_run"] is True
        assert plan["manifest_path"].endswith("manifest.md")
        assert plan["next_pending"] is not None


def test_run_real_uses_recovery_state(tmp_path, monkeypatch) -> None:
    """`run` (no --dry-run) should consult RefereeRecovery and emit a plan."""
    with _chdir(str(tmp_path)):
        assert main(["init"]) == cli.EXIT_OK
        # Pretend docker exists so recovery proceeds; the actual subprocess
        # will still fail because real docker is not running in this test.
        monkeypatch.setattr("pro.cli.shutil.which", lambda _cmd: "/usr/bin/docker")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = main(["run", "--manifest", "manifest.md"])
        out = buf.getvalue()
        # The output should mention a resume plan, not throw.
        assert "action" in out
        assert rc in (cli.EXIT_OK, cli.EXIT_ERROR, cli.EXIT_HUMAN_STOP)


def test_run_real_without_docker_is_user_friendly(tmp_path, monkeypatch) -> None:
    """If Docker is not installed, `run` should print a helpful message."""
    with _chdir(str(tmp_path)):
        assert main(["init"]) == cli.EXIT_OK
        monkeypatch.setattr("pro.cli.shutil.which", lambda _cmd: None)

        buf = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
            rc = main(["run", "--manifest", "manifest.md"])
        assert rc == cli.EXIT_ERROR
        assert "Docker is not installed" in err.getvalue()


def test_stop_writes_flag(tmp_path) -> None:
    """`stop` must create the STOP flag in the configured state dir."""
    with _chdir(str(tmp_path)):
        rc = main(["stop"])
        assert rc == cli.EXIT_OK
        assert os.path.isfile(os.path.join("state", "STOP"))
        with open(os.path.join("state", "STOP"), "r", encoding="utf-8") as f:
            assert f.read().strip() == "STOP"


def test_stop_writes_flag_to_custom_dir(tmp_path) -> None:
    """`stop --state-dir <path>` should drop the flag in that directory."""
    with _chdir(str(tmp_path)):
        rc = main(["stop", "--state-dir", "custom_state"])
        assert rc == cli.EXIT_OK
        assert os.path.isfile(os.path.join("custom_state", "STOP"))


def test_resume_loads_checkpoint(tmp_path) -> None:
    """`resume` must verify and restore a checkpoint, then report success."""
    with _chdir(str(tmp_path)):
        assert main(["init"]) == cli.EXIT_OK

        # Seed a workspace and take a checkpoint under the expected root.
        os.makedirs("workspace", exist_ok=True)
        with open("workspace/payload.txt", "w", encoding="utf-8") as f:
            f.write("checkpoint-data")
        from pro.checkpoint import CheckpointManager

        ck = CheckpointManager(".")
        ck.create("workspace", "snap")

        # Drop a stale pidfile so recovery proceeds (and is removed).
        os.makedirs(".pro", exist_ok=True)
        with open(".pro/referee.pid", "w", encoding="utf-8") as f:
            f.write("999999")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = main(["resume", "--checkpoint", "snap"])
        assert rc == cli.EXIT_OK
        out = json.loads(buf.getvalue())
        assert out["action"] == "resumed"
        assert out["checkpoint"] == "snap"
        # Restored contents must include the original payload
        assert os.path.isfile(os.path.join(".pro", "last_restore", "payload.txt"))


def test_resume_human_stop_on_corrupt_manifest(tmp_path) -> None:
    """`resume` against a corrupt manifest must exit with the human-stop code."""
    with _chdir(str(tmp_path)):
        assert main(["init"]) == cli.EXIT_OK
        with open("manifest.md", "w", encoding="utf-8") as f:
            f.write("not a real manifest\n")

        os.makedirs(".pro", exist_ok=True)
        with open(".pro/referee.pid", "w", encoding="utf-8") as f:
            f.write("999999")

        rc = main(["resume", "--manifest", "manifest.md"])
        assert rc == cli.EXIT_HUMAN_STOP


def test_argparse_parses_all_subcommands(tmp_path) -> None:
    """Every documented subcommand must be accepted by the parser."""
    with _chdir(str(tmp_path)):
        # init/run/stop/resume must all parse without raising
        for argv, expected_cmd in (
            (["init"], "init"),
            (["run"], "run"),
            (["run", "--dry-run", "--manifest", "manifest.md"], "run"),
            (["stop"], "stop"),
            (["stop", "--state-dir", "x"], "stop"),
            (["resume"], "resume"),
            (["resume", "--checkpoint", "snap"], "resume"),
        ):
            args = cli._build_parser().parse_args(argv)
            assert args.command == expected_cmd, f"argv {argv!r} -> {args.command!r}"


def test_help_exits_cleanly(tmp_path, capsys) -> None:
    """`--help` must exit via SystemExit(0)."""
    with _chdir(str(tmp_path)):
        with pytest.raises(SystemExit) as exc:
            main(["--help"])
        assert exc.value.code == 0


def test_unknown_subcommand_exits_with_error(tmp_path) -> None:
    """An unknown subcommand must exit with a non-zero code."""
    with _chdir(str(tmp_path)):
        with pytest.raises(SystemExit) as exc:
            main(["bogus"])
        assert exc.value.code != 0
