"""Tests for pro.reaper.ProcessReaper. psutil is mocked — no real processes."""

import logging
from typing import List
from unittest.mock import MagicMock

import psutil
import pytest

from pro.reaper import ProcessReaper


# --- fake psutil process ---------------------------------------------------


class _FakeProc:
    """A minimal psutil.Process stand-in used by the reaper tests."""

    def __init__(self, pid: int, ppid: int = None, running: bool = True) -> None:
        self.pid = pid
        self._ppid = ppid
        self._running = running
        self.terminated = 0
        self.killed = 0
        self.terminate_calls: List[int] = []
        self.kill_calls: List[int] = []

    def ppid(self) -> int:
        return self._ppid

    def is_running(self) -> bool:
        # Once terminate() succeeds, the process is no longer running.
        return self._running

    def status(self) -> str:
        return psutil.STATUS_RUNNING if self._running else psutil.STATUS_ZOMBIE

    def cmdline(self) -> List[str]:
        return ["docker", "run", "--name", f"pro-runner-{self.pid}"]

    def name(self) -> str:
        return f"pro-runner-{self.pid}"

    def terminate(self) -> None:
        # In real life SIGTERM causes the process to exit (and hence
        # become "not running"). Mirror that here so the reaper's
        # wait-until-gone loop succeeds without escalating to SIGKILL.
        self.terminated += 1
        self.terminate_calls.append(self.pid)
        self._running = False

    def kill(self) -> None:
        self.killed += 1
        self.kill_calls.append(self.pid)
        self._running = False



@pytest.fixture
def fake_process_iter(monkeypatch):
    """Patch psutil.process_iter to return the supplied processes."""
    procs: List[_FakeProc] = []

    def _iter(attrs=None):
        return iter(procs)

    def _process(pid: int) -> _FakeProc:
        for p in procs:
            if p.pid == pid:
                return p
        raise psutil.NoSuchProcess(pid)

    monkeypatch.setattr(psutil, "process_iter", _iter)
    monkeypatch.setattr(psutil, "Process", _process)
    return procs


# --- tests -----------------------------------------------------------------


def test_reap_all_targets_orphans(fake_process_iter, caplog) -> None:
    """reap_all() should kill processes whose parent is gone (pid 1 or None)."""
    # parent_500 has ppid=1 (init, always valid per the reaper contract).
    # 1001/1002 have ppids 42/77 which are NOT in the procs list, so
    # the reaper's parent-lookup raises NoSuchProcess → they're
    # correctly classified as orphans. 1003's parent (500) exists and
    # is running, so it's NOT orphan.
    parent_500 = _FakeProc(pid=500, ppid=1, running=True)
    orphan = _FakeProc(pid=1001, ppid=42)               # parent 42 missing
    orphan2 = _FakeProc(pid=1002, ppid=77)              # parent 77 missing
    active = _FakeProc(pid=1003, ppid=500)              # NOT reaped

    fake_process_iter.extend([parent_500, orphan, orphan2, active])


    reaper = ProcessReaper(known_runner_pids=set(), escalation_timeout=0.0)

    with caplog.at_level(logging.INFO, logger="pro.reaper"):
        killed = reaper.reap_all()

    assert sorted(killed) == [1001, 1002]
    assert orphan.terminated == 1
    assert orphan2.terminated == 1
    assert active.terminated == 0
    # The reaper logged its actions
    assert any("SIGTERM" in rec.message for rec in caplog.records)



def test_reap_runner_targets_specific_pid(fake_process_iter, caplog) -> None:
    """reap_runner() should terminate only the named process."""
    p = _FakeProc(pid=42, ppid=999)
    fake_process_iter.append(p)
    # Give the reaper a real polling window so SIGTERM alone (not the
    # SIGKILL escalation) handles this. 0.0 is racy on slow CI.
    reaper = ProcessReaper(escalation_timeout=0.5)

    with caplog.at_level(logging.INFO, logger="pro.reaper"):
        result = reaper.reap_runner("42")

    assert result is True
    assert p.terminated == 1
    # And it does NOT touch any other process
    assert p.killed == 0



def test_reap_runner_returns_false_for_missing_pid(fake_process_iter) -> None:
    """reap_runner() must return False (not raise) if the pid is gone."""
    reaper = ProcessReaper(escalation_timeout=0.0)
    result = reaper.reap_runner("7777")
    assert result is False


def test_reap_runner_returns_false_for_invalid_pid(fake_process_iter) -> None:
    """reap_runner() must return False for a PID that does not exist."""
    reaper = ProcessReaper(escalation_timeout=0.0)
    assert reaper.reap_runner(999_999) is False


def test_sigkill_escalation_when_sigterm_does_not_kill(
    fake_process_iter, monkeypatch
) -> None:
    """If SIGTERM doesn't take effect within the timeout, SIGKILL must follow."""
    # ppid=42 is missing from the procs list, so the parent-lookup
    # raises NoSuchProcess → 1234 is correctly classified as orphan.
    stubborn = _FakeProc(pid=1234, ppid=42, running=True)
    fake_process_iter.append(stubborn)

    # The reaper's _wait_until_gone polls. Stub it to always return False
    # so SIGKILL is escalated immediately.
    from pro import reaper as reaper_mod

    monkeypatch.setattr(reaper_mod, "_wait_until_gone", lambda *a, **kw: False)
    reaper = ProcessReaper(escalation_timeout=5.0)

    killed = reaper.reap_all()
    assert killed == [1234]
    assert stubborn.terminated == 1
    assert stubborn.killed == 1


def test_known_runner_pids_are_not_reaped(fake_process_iter) -> None:
    """PIDs in known_runner_pids are skipped — they have active owners."""
    tracked = _FakeProc(pid=200, ppid=1)  # would otherwise be an orphan
    fake_process_iter.append(tracked)
    reaper = ProcessReaper(known_runner_pids={200}, escalation_timeout=0.0)
    killed = reaper.reap_all()
    assert killed == []
    assert tracked.terminated == 0


def test_reap_handles_vanished_processes_gracefully(
    fake_process_iter, monkeypatch
) -> None:
    """If a process disappears between iteration and termination, skip it."""
    # We use a plain MagicMock (no `spec=psutil.Process` — psutil.Process
    # is a C-extension class and its method surface is incomplete for spec).
    # The reaper checks `_is_orphan` (which calls ppid) BEFORE calling
    # terminate(). ppid=1 makes _is_orphan return True; the terminate()
    # call then raises NoSuchProcess, which the reaper must catch and skip.
    ghost = MagicMock()
    ghost.pid = 9001
    ghost.ppid.return_value = 1
    ghost.terminate.side_effect = psutil.NoSuchProcess(9001)
    fake_process_iter.append(ghost)  # type: ignore[arg-type]
    reaper = ProcessReaper(escalation_timeout=0.0)
    killed = reaper.reap_all()
    assert killed == []  # The vanishing process is not counted



