"""Tests for pro.referee_recovery.RefereeRecovery."""

import os

import pytest

from pro.referee_recovery import (
    HumanInterventionRequired,
    RefereeRecovery,
)


def _write(path: str, content: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def _live_pid() -> int:
    """Return a pid that is very likely alive right now (this process)."""
    return os.getpid()


def _dead_pid() -> int:
    """Return a pid that is almost certainly NOT alive."""
    # Pick a high number; PIDs are usually < ~2^22 on Linux. Sleep tiny bit
    # just to be safe.
    return 999_999


# ---------------------------------------------------------------- helpers


GOOD_MANIFEST = (
    "---\n"
    "project: recovery\n"
    "version: 1\n"
    "---\n"
    "\n"
    "| INDEX | DESCRIPTION | STATUS | RUNNER | VERIFICATION |\n"
    "| --- | --- | --- | --- | --- |\n"
    "| 0 | first | COMPLETED | r1 | ok |\n"
    "| 1 | second | COMPLETED | r2 | ok |\n"
    "| 2 | third | PENDING |  |  |\n"
    "| 3 | fourth | PENDING |  |  |\n"
)


def _good_manifest_path(tmp_path) -> str:
    p = str(tmp_path / "manifest.md")
    _write(p, GOOD_MANIFEST)
    return p


# ---------------------------------------------------------------- tests


def test_stale_pidfile_clean_manifest_auto_resume(tmp_path) -> None:
    """A stale pidfile + a clean, partly-completed manifest must auto-resume."""
    pidfile = str(tmp_path / "referee.pid")
    db_path = str(tmp_path / "state.db")
    manifest_path = _good_manifest_path(tmp_path)

    # Write a stale pid (a pid that no longer exists).
    _write(pidfile, str(_dead_pid()))
    assert os.path.exists(pidfile)

    rec = RefereeRecovery()
    state = rec.recover(pidfile, db_path, manifest_path)

    assert state["action"] == "resume"
    # The last completed index is row 1; next pending is row 2.
    assert state["next_index"] == 2
    assert state["last_completed_index"] == 1
    # And the stale pidfile is removed as part of recovery.
    assert not os.path.exists(pidfile)


def test_stale_pidfile_no_completed_work_resumes_from_zero(tmp_path) -> None:
    """A stale pidfile with no completed work must still auto-resume (index 0)."""
    pidfile = str(tmp_path / "referee.pid")
    db_path = str(tmp_path / "state.db")
    path = str(tmp_path / "manifest.md")
    _write(
        path,
        "---\nproject: r\nversion: 1\n---\n\n"
        "| INDEX | DESCRIPTION | STATUS | RUNNER | VERIFICATION |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| 0 | only | PENDING |  |  |\n",
    )
    _write(pidfile, str(_dead_pid()))

    state = RefereeRecovery().recover(pidfile, db_path, path)
    assert state["action"] == "resume"
    assert state["next_index"] == 0
    assert state["last_completed_index"] is None


def test_active_pidfile_no_action(tmp_path) -> None:
    """An active pidfile (recording a currently-alive pid) must yield no_action."""
    pidfile = str(tmp_path / "referee.pid")
    db_path = str(tmp_path / "state.db")
    manifest_path = _good_manifest_path(tmp_path)

    _write(pidfile, str(_live_pid()))
    state = RefereeRecovery().recover(pidfile, db_path, manifest_path)

    assert state["action"] == "no_action"
    assert state["next_index"] is None
    assert "active" in state["reason"].lower() or "running" in state["reason"].lower()
    # And the pidfile is NOT removed when a live referee owns it.
    assert os.path.exists(pidfile)


def test_no_pidfile_clean_manifest_resumes(tmp_path) -> None:
    """No pidfile at all is a clean state — just resume from the manifest."""
    pidfile = str(tmp_path / "referee.pid")
    db_path = str(tmp_path / "state.db")
    manifest_path = _good_manifest_path(tmp_path)
    assert not os.path.exists(pidfile)

    state = RefereeRecovery().recover(pidfile, db_path, manifest_path)
    assert state["action"] == "resume"
    assert state["next_index"] == 2
    assert state["last_completed_index"] == 1


def test_stale_pidfile_corrupt_manifest_human_stop(tmp_path) -> None:
    """A stale pidfile + a corrupt manifest must raise HumanInterventionRequired."""
    pidfile = str(tmp_path / "referee.pid")
    db_path = str(tmp_path / "state.db")
    # Garbage that doesn't even have YAML frontmatter.
    path = str(tmp_path / "manifest.md")
    _write(path, "this is not a manifest at all\n\njust text\n")

    _write(pidfile, str(_dead_pid()))

    rec = RefereeRecovery()
    with pytest.raises(HumanInterventionRequired) as exc:
        rec.recover(pidfile, db_path, path)
    assert "frontmatter" in str(exc.value).lower() or "yaml" in str(exc.value).lower()


def test_stale_pidfile_missing_manifest_human_stop(tmp_path) -> None:
    """A stale pidfile + a missing manifest must raise HumanInterventionRequired."""
    pidfile = str(tmp_path / "referee.pid")
    db_path = str(tmp_path / "state.db")
    _write(pidfile, str(_dead_pid()))

    rec = RefereeRecovery()
    with pytest.raises(HumanInterventionRequired) as exc:
        rec.recover(pidfile, db_path, str(tmp_path / "does_not_exist.md"))
    assert "missing" in str(exc.value).lower() or "unreadable" in str(exc.value).lower()


def test_stale_pidfile_invalid_yaml_human_stop(tmp_path) -> None:
    """Invalid YAML in the frontmatter must trigger human stop."""
    pidfile = str(tmp_path / "referee.pid")
    db_path = str(tmp_path / "state.db")
    path = str(tmp_path / "manifest.md")
    # Starts with --- so the frontmatter guard passes, but the YAML is broken.
    _write(path, "---\n[unbalanced: : :\n---\n\nbody\n")

    _write(pidfile, str(_dead_pid()))

    with pytest.raises(HumanInterventionRequired):
        RefereeRecovery().recover(pidfile, db_path, path)


def test_unparseable_pidfile_is_treated_as_stale(tmp_path) -> None:
    """An unparseable pidfile (no integer) is treated as stale and recovered."""
    pidfile = str(tmp_path / "referee.pid")
    _write(pidfile, "not-a-pid\n")
    db_path = str(tmp_path / "state.db")
    manifest_path = _good_manifest_path(tmp_path)

    state = RefereeRecovery().recover(pidfile, db_path, manifest_path)
    # Treatable as stale, so the recovery runs.
    assert state["action"] == "resume"
    assert state["next_index"] == 2
    assert not os.path.exists(pidfile)


def test_recovery_clears_stale_pidfile(tmp_path) -> None:
    """The stale pidfile must be removed during successful recovery."""
    pidfile = str(tmp_path / "referee.pid")
    _write(pidfile, str(_dead_pid()))
    db_path = str(tmp_path / "state.db")
    manifest_path = _good_manifest_path(tmp_path)

    RefereeRecovery().recover(pidfile, db_path, manifest_path)
    assert not os.path.exists(pidfile)
