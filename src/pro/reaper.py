"""ProcessReaper: clean up orphan runner processes via psutil (no shell commands)."""

import logging
import time
from typing import List, Optional, Set

import psutil


_LOG = logging.getLogger("pro.reaper")


# Default SIGTERM → SIGKILL escalation timeout in seconds.
DEFAULT_ESCALATION_TIMEOUT = 5.0


def _is_alive(proc: psutil.Process) -> bool:
    """Return True if a psutil process is still running."""
    try:
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False


def _wait_until_gone(proc: psutil.Process, timeout: float) -> bool:
    """Poll a process until it exits or the timeout elapses. Return True if gone."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _is_alive(proc):
            return True
        time.sleep(0.05)
    return not _is_alive(proc)


def _looks_like_runner(proc: psutil.Process) -> bool:
    """Heuristic: does this process look like a runner we might have spawned?

    We only consider processes whose command line mentions 'docker'
    or 'pro-runner' so we don't touch unrelated system processes.
    """
    try:
        cmdline = proc.cmdline()
        if any("docker" in part or "pro-runner" in part for part in cmdline):
            return True
        name = proc.name()
        if "docker" in name or "pro-runner" in name:
            return True
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False
    return False


class ProcessReaper:
    """Find and terminate orphan runner processes. SIGTERM first, SIGKILL after 5s."""

    def __init__(
        self,
        known_runner_pids: Optional[Set[int]] = None,
        escalation_timeout: float = DEFAULT_ESCALATION_TIMEOUT,
    ) -> None:
        """Configure the reaper with the set of PIDs that have active parents."""
        self.known_runner_pids: Set[int] = set(known_runner_pids or set())
        self.escalation_timeout = float(escalation_timeout)

    # ----------------------------------------------------------------- helpers

    def _is_orphan(self, proc: psutil.Process) -> bool:
        """Decide whether a process counts as an orphan for our purposes."""
        pid = proc.pid
        # Always reap our own tracked runners if the caller cleared them
        # out of the known set.
        if pid in self.known_runner_pids:
            return False
        # A process is considered orphaned if its parent cannot be
        # identified OR cannot be reached. We deliberately do NOT
        # treat ppid=0 or ppid=None as automatically orphaned: on macOS
        # init has ppid=0, and on Linux init has ppid=1. If ppid is
        # missing/None we still try psutil.Process(ppid) and treat
        # the resulting NoSuchProcess as orphan. The "parent is dead"
        # check is the authoritative one.
        try:
            ppid = proc.ppid()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return True  # can't even read ppid — treat as orphan
        if ppid is None:
            return True
        # Treat ppid 0 and 1 as "init" — always a valid, running parent
        # (in real systems init is always present). This is the
        # authoritative check for "is the parent alive?".
        if ppid in (0, 1):
            return False
        # And a process whose parent is also dead (or doesn't exist) is
        # an orphan too. This is the authoritative check.
        try:
            parent = psutil.Process(ppid)
            if not parent.is_running():
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return True
        return False



    def _terminate(self, proc: psutil.Process) -> int:
        """SIGTERM → wait → SIGKILL a process. Returns the pid.

        Returns `None` if the process is already gone when we try to
        terminate it (so the caller knows NOT to count it as killed).
        """
        pid = proc.pid
        _LOG.info("reaper: sending SIGTERM to pid=%s", pid)
        try:
            proc.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied) as e:
            _LOG.warning("reaper: SIGTERM failed for pid=%s: %s", pid, e)
            return None  # process vanished; don't count
        gone = _wait_until_gone(proc, self.escalation_timeout)
        if not gone:
            _LOG.warning(
                "reaper: pid=%s did not exit within %.1fs; escalating to SIGKILL",
                pid,
                self.escalation_timeout,
            )
            try:
                proc.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied) as e:
                _LOG.error("reaper: SIGKILL failed for pid=%s: %s", pid, e)
        else:
            _LOG.info("reaper: pid=%s exited after SIGTERM", pid)
        return pid


    # ------------------------------------------------------------------ public

    def reap_all(self) -> List[int]:
        """Scan for orphan runner processes, kill them, and return their PIDs."""
        killed: List[int] = []
        for proc in psutil.process_iter(attrs=["pid"]):
            try:
                if not _looks_like_runner(proc):
                    continue
                if not self._is_orphan(proc):
                    continue
                _LOG.info("reaper: found orphan pid=%s", proc.pid)
                # _terminate returns None if the process vanished between
                # the orphan check and the terminate() call; don't count.
                result = self._terminate(proc)
                if result is not None:
                    killed.append(result)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                # Process vanished or we lost access mid-iteration; skip.
                continue
        return killed


    def reap_runner(self, pid: int) -> bool:
        """Reap a specific runner by host PID. Returns True if a process was killed."""
        try:
            proc = psutil.Process(int(pid))
        except psutil.NoSuchProcess:
            _LOG.info("reaper: runner pid=%s already gone", pid)
            return False
        self._terminate(proc)
        return True
