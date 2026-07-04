"""Chaos & resume integration tests (all external calls mocked).

Test A: kill runner mid-execution, verify checkpoint loads, resume continues.
Test B: kill referee mid-session, verify new referee recovers from WAL + pidfile.
Test C: exception at index 003, verify rollback to 002 checkpoint + manifest rewrite.

Asserts SHA256 integrity after each resume and the expected manifest status transitions.
"""

import asyncio
import hashlib
import json
import os
import sys
import time
import types
from pathlib import Path
from typing import List, Optional

import pytest


# --- minimal in-test "Referee" (pidfile + WAL state) ---------------------


class _Referee:
    """Stand-in referee: owns a pidfile and consults the WAL-backed state store.

    Real referees in later phases will be richer; for chaos testing we only need
    the contract: writes a pidfile on start, drops it on stop, and can recover
    active runner PIDs from the state store when a new instance is constructed.
    """

    def __init__(
        self,
        state,
        pidfile_path: str,
        checkpoint_manager=None,
        session_id: Optional[str] = None,
    ) -> None:
        self.state = state
        self.pidfile_path = pidfile_path
        self.checkpoint_manager = checkpoint_manager
        # The session this referee belongs to. If the caller already created
        # one (most do), pass it in. Otherwise we leave it None and the next
        # register_runner call lazily creates its own session.
        self.session_id = session_id
        self.known_runner_pids: set = set()
        self._write_pidfile()

    def _write_pidfile(self) -> None:
        with open(self.pidfile_path, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))

    def _drop_pidfile(self) -> None:
        try:
            os.unlink(self.pidfile_path)
        except FileNotFoundError:
            pass

    def register_runner(self, runner_id: str, pid: int) -> None:
        """Register a live runner. Uses (or lazily creates) the session id.

        The runner row is keyed by the *session* id (FK target) — NOT by
        the runner_id (which is a free-form label the caller picks). This
        matters for `test_b` where the runner_id is the string "runner-A"
        and would otherwise fail the FK constraint on the runner.session_id
        column.
        """
        if self.session_id is None:
            self.session_id = self.state.create_session("unknown")
        self.known_runner_pids.add(pid)
        self.state.add_runner(
            self.session_id, index=0, status="RUNNING", pid=pid
        )
        self.state.commit()

    def stop(self) -> None:
        self._drop_pidfile()

    @classmethod
    def recover(
        cls,
        state,
        pidfile_path: str,
        checkpoint_manager=None,
    ) -> "_Referee":
        """Construct a new referee; recover active runner PIDs from the state store."""
        # If the old pidfile is still on disk, treat that as evidence we crashed.
        was_running = os.path.exists(pidfile_path)
        ref = cls(state, pidfile_path, checkpoint_manager=checkpoint_manager)
        # Pull the PIDs of runners last seen as RUNNING from the WAL-backed store.
        recovered = []
        for sid in [r["id"] for r in state._conn.execute("SELECT id FROM session").fetchall()]:
            for r in state.list_runners(sid):
                if r["status"] in ("RUNNING", "EXECUTING") and r["pid"]:
                    recovered.append(r["pid"])
                    ref.known_runner_pids.add(r["pid"])
        ref._recovered_from_pause = was_running
        ref._recovered_pids = recovered
        return ref


# --- docker / LLM mocks (same shape as test_handoff.py) -------------------


class _FakeProc:
    def __init__(self, args, rc=0, stdout="", stderr=""):
        self.args = list(args)
        self._rc = rc
        self._stdout = stdout.encode("utf-8")
        self._stderr = stderr.encode("utf-8")
        self.returncode = None

    async def communicate(self):
        self.returncode = self._rc
        return self._stdout, self._stderr

    def kill(self):
        pass


class _Docker:
    def __init__(self):
        self.calls: List[List[str]] = []
        self.containers = {}  # name -> {"running": bool, "id": str}
        self._n = 0

    def queue(self, name: str, running: bool = True) -> str:
        self._n += 1
        cid = f"cid{self._n:04d}"
        self.containers[name] = {"running": running, "id": cid}
        return cid

    def stop(self, name: str) -> None:
        if name in self.containers:
            self.containers[name]["running"] = False
            return
        # Also allow stopping by container id.
        for info in self.containers.values():
            if info.get("id") == name:
                info["running"] = False
                return

    async def fake(self, *args, **kwargs):
        cmd = list(args)
        self.calls.append(cmd)
        if cmd[:2] == ["docker", "run"]:
            name = f"pro-runner-chaos{self._n + 1:04d}"
            cid = self.queue(name, running=True)
            return _FakeProc(cmd, 0, stdout=cid + "\n", stderr="")
        if cmd[:2] == ["docker", "inspect"]:
            name = cmd[-1]
            running = self.containers.get(name, {}).get("running", False)
            return _FakeProc(cmd, 0, stdout=("true" if running else "false"), stderr="")
        if cmd[:2] == ["docker", "kill"]:
            self.stop(cmd[-1])
            return _FakeProc(cmd, 0, stdout=cmd[-1] + "\n", stderr="")
        if cmd[:2] == ["docker", "wait"]:
            return _FakeProc(cmd, 0, stdout="0\n", stderr="")
        if cmd[:2] == ["docker", "logs"]:
            return _FakeProc(cmd, 0, stdout="log-line\n", stderr="")
        return _FakeProc(cmd, 0, stdout="", stderr="")


@pytest.fixture
def docker(monkeypatch):
    d = _Docker()
    from pro import runner as runner_mod

    async def _patched(*a, **kw):
        return await d.fake(*a, **kw)

    monkeypatch.setattr(runner_mod.asyncio, "create_subprocess_exec", _patched)
    return d


@pytest.fixture
def fake_llm(monkeypatch):
    fake = types.ModuleType("tiktoken")

    class _Enc:
        def encode(self, text):
            return [0] * max(1, len(text) // 4)

    fake.get_encoding = lambda _n: _Enc()
    monkeypatch.setitem(sys.modules, "tiktoken", fake)


# --- shared scaffolding ---------------------------------------------------


SAMPLE_MANIFEST = (
    "---\n"
    "project: chaos\n"
    "version: 1\n"
    "---\n"
    "\n"
    "| INDEX | DESCRIPTION | STATUS | RUNNER | VERIFICATION |\n"
    "| --- | --- | --- | --- | --- |\n"
    "| 001 | first task | PENDING |  |  |\n"
    "| 002 | second task | PENDING |  |  |\n"
    "| 003 | third task | PENDING |  |  |\n"
)


def _seed(tmp_path: Path) -> dict:
    for d in ("workspace", "state", "input", "output"):
        (tmp_path / d).mkdir()
    (tmp_path / "workspace" / "shared.txt").write_text("snapshot-data", encoding="utf-8")
    manifest_path = tmp_path / "manifest.md"
    manifest_path.write_text(SAMPLE_MANIFEST, encoding="utf-8")
    return {
        "root": str(tmp_path),
        "workspace": str(tmp_path / "workspace"),
        "state": str(tmp_path / "state"),
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "manifest": str(manifest_path),
    }


def _write_output(output_dir: str, runner_id: str, task_id: str) -> None:
    Path(output_dir, "delta.json").write_text(
        json.dumps({"task": task_id, "runner": runner_id}), encoding="utf-8"
    )
    Path(output_dir, "verification.json").write_text(
        json.dumps({"task": task_id, "ok": True}), encoding="utf-8"
    )


# ---------------------------------------------------------------- TEST A


def test_a_kill_runner_mid_execution_then_resume(
    tmp_path, docker: _Docker, fake_llm
) -> None:
    """Kill runner-001 mid-execution; later resume from checkpoint + manifest."""
    from pro.checkpoint import CheckpointManager
    from pro.database import SQLiteStateStore
    from pro.manifest import Manifest
    from pro.runner import RunnerManager

    paths = _seed(tmp_path)
    manifest = Manifest(paths["manifest"])
    store = SQLiteStateStore(str(tmp_path / "chaos_a.db"))
    try:
        sid = store.create_session(paths["manifest"])
        mgr = RunnerManager(
            workspace_dir=paths["workspace"],
            state_dir=paths["state"],
            input_dir=paths["input"],
            output_dir=paths["output"],
        )
        ck = CheckpointManager(str(tmp_path / "proj"))

        # 1. Spawn runner-001
        rid_001 = asyncio.run(
            mgr.spawn("alpine:3", ["sh", "-c", "echo hi"], env={"T": "1"}, limits={})
        )
        # 2. Capture a pre-execution checkpoint
        ck.create(paths["workspace"], "pre-001")
        assert ck.verify("pre-001") is True

        # 3. Simulate "mid-execution": write a delta file but DO NOT mark COMPLETED.
        _write_output(paths["output"], rid_001, "001")
        # 4. Kill the runner (SIGTERM via docker kill)
        asyncio.run(mgr.kill(rid_001))
        # Container is no longer running
        assert rid_001 not in mgr._runners
        # The fake docker backend should reflect that the container was stopped.
        assert any(
            v["running"] is False for v in docker.containers.values()
        ), "expected at least one container to be stopped after kill"

        # 5. Resume: new Manifest instance loads from disk, the checkpoint
        # verifies, and we mark 001 COMPLETED with the runner's stored output.
        manifest = Manifest(paths["manifest"])
        assert manifest.get_by_index(0)["STATUS"] == "PENDING"
        assert ck.verify("pre-001") is True  # SHA256 integrity OK

        manifest.update_status(0, "COMPLETED", runner="runner-001", verification="ok")
        reloaded = Manifest(paths["manifest"])
        assert reloaded.get_by_index(0)["STATUS"] == "COMPLETED"
        assert reloaded.get_by_index(0)["RUNNER"] == "runner-001"
        # The next pending is now 002
        nxt = reloaded.get_next_pending()
        assert nxt is not None and nxt[0] == 1
    finally:
        store.close()


# ---------------------------------------------------------------- TEST B


def test_b_kill_referee_mid_session_then_recover(
    tmp_path, docker: _Docker, fake_llm
) -> None:
    """Kill the referee mid-session; a new referee recovers from WAL + pidfile."""
    from pro.database import SQLiteStateStore

    paths = _seed(tmp_path)
    pidfile = str(tmp_path / "referee.pid")
    store = SQLiteStateStore(str(tmp_path / "chaos_b.db"))
    try:
        # 1. Start the original referee and register a live runner
        sid = store.create_session(paths["manifest"])
        ref1 = _Referee(store, pidfile, session_id=sid)
        ref1.register_runner("runner-A", pid=4242)
        ref1.register_runner("runner-B", pid=4343)
        assert os.path.exists(pidfile)
        # Pidfile points at our process
        assert int(open(pidfile, "r", encoding="utf-8").read()) == os.getpid()

        # 2. Kill the referee WITHOUT a clean stop — simulate a crash by
        # leaving the pidfile on disk and not calling .stop().
        # (We do not call ref1.stop(); instead we delete the in-process state.)
        del ref1

        # 3. A new referee comes up. It should:
        #    - notice the stale pidfile
        #    - read the WAL-backed state and recover the runner pids
        store_reopen = SQLiteStateStore(store.db_path)
        ref2 = _Referee.recover(store_reopen, pidfile)
        assert getattr(ref2, "_recovered_from_pause") is True
        assert 4242 in getattr(ref2, "_recovered_pids")
        assert 4343 in getattr(ref2, "_recovered_pids")
        assert 4242 in ref2.known_runner_pids
        assert 4343 in ref2.known_runner_pids

        # 4. The session is still ACTIVE in the WAL store
        session = store_reopen.get_session(sid)
        assert session["status"] == "ACTIVE"

        # 5. Clean shutdown drops the pidfile
        ref2.stop()
        assert not os.path.exists(pidfile)
    finally:
        store.close()


# ---------------------------------------------------------------- TEST C


def test_c_exception_at_003_rolls_back_to_002_checkpoint(
    tmp_path, docker: _Docker, fake_llm
) -> None:
    """A non-retryable exception at index 003 rewrites the row to PENDING
    and leaves the most recent intact checkpoint at 002 to roll back to."""
    from pro.checkpoint import CheckpointManager
    from pro.database import SQLiteStateStore
    from pro.exceptions import (
        HUMAN_INTERVENTION_VERIFICATION,
        CircuitBreaker,
        ExceptionProtocol,
    )
    from pro.manifest import Manifest
    from pro.error_classifier import ErrorClassifier

    paths = _seed(tmp_path)
    manifest = Manifest(paths["manifest"])
    ck = CheckpointManager(str(tmp_path / "proj"))
    store = SQLiteStateStore(str(tmp_path / "chaos_c.db"))

    # 1. Mark 001 and 002 COMPLETED and checkpoint at 002.
    manifest.update_status(0, "COMPLETED", runner="r1", verification="ok")
    manifest.update_status(1, "COMPLETED", runner="r2", verification="ok")
    # Snapshot at the 002 milestone
    ck.create(paths["workspace"], "after-002")
    assert ck.verify("after-002") is True

    # 2. Now a non-retryable error happens on index 2 (the "003" row).
    # The protocol needs the workspace_dir to know WHERE to take the
    # halt-checkpoint from. The manifest's on-disk file lives in
    # `paths["root"]`; the test seeds `paths["workspace"]/shared.txt`,
    # so the halt checkpoint will be taken from there.
    ep = ExceptionProtocol(
        classifier=ErrorClassifier(),
        breaker=CircuitBreaker(),
        checkpoint_manager=ck,
        workspace_dir=paths["workspace"],
    )
    ep.handle(
        {
            "index": 2,
            "stderr": "ValidationError: bad input",
            "exit_code": 1,
            "runner": "r3",
        },
        manifest,
    )

    # 3. Manifest is rewritten: row 2 back to PENDING with the human-stop note
    m2 = Manifest(paths["manifest"])
    assert m2.get_by_index(0)["STATUS"] == "COMPLETED"
    assert m2.get_by_index(1)["STATUS"] == "COMPLETED"
    row2 = m2.get_by_index(2)
    assert row2["STATUS"] == "PENDING"
    assert row2["VERIFICATION"] == HUMAN_INTERVENTION_VERIFICATION
    assert row2["RUNNER"] == "r3"

    # 4. The most recent *intact* checkpoint is still after-002, and it verifies
    items = ck.list()
    labels = {it["label"] for it in items}
    assert "after-002" in labels
    assert "halt-2" in labels  # the auto-checkpoint taken at halt time
    assert ck.verify("after-002") is True  # SHA256 integrity preserved

    # 5. Roll back to the 002 checkpoint: a fresh CheckpointManager restores
    # the workspace contents to the state right after row 002.
    new_ws = tmp_path / "workspace_restored"
    ck.restore("after-002", str(new_ws))
    assert (new_ws / "shared.txt").read_text(encoding="utf-8") == "snapshot-data"

    # 6. Breaker for index 2 is open — no further retries on this row.
    assert ep.breaker.is_open(2) is True
    store.close()
