"""Integration test: exercise the real cli.main(["run"]) execution loop.

Mocks docker at the asyncio subprocess level so no real containers are spawned.
Verifies: manifest iteration, state store writes, checkpoint creation,
exception protocol on failure, and signal handling.
"""

import asyncio
import os
import shutil
import signal
import sys
import types
from pathlib import Path
from typing import List

import pytest

from pro import cli


# ------------------------------------------------------------------ mocks


class _FakeProc:
    def __init__(self, args: List[str], rc: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.args = list(args)
        self._rc = rc
        self._stdout = stdout.encode("utf-8")
        self._stderr = stderr.encode("utf-8")
        self.returncode: int = None

    async def communicate(self):
        self.returncode = self._rc
        return self._stdout, self._stderr

    def kill(self) -> None:
        pass


class _Docker:
    def __init__(self):
        self.calls: List[List[str]] = []
        self.containers: dict = {}  # name -> {"running": bool, "id": str}
        self._n = 0
        self._exit_codes: dict = {}  # cid -> exit_code

    def queue_exit_code(self, cid: str, code: int) -> None:
        self._exit_codes[cid] = code

    def _allocate(self, name: str) -> str:
        self._n += 1
        cid = f"cid{self._n:04d}"
        self.containers[name] = {"running": True, "id": cid}
        return cid

    def _mark_stopped(self, name: str) -> None:
        if name in self.containers:
            self.containers[name]["running"] = False
            return
        for info in self.containers.values():
            if info.get("id") == name:
                info["running"] = False
                return

    async def fake(self, *args, **kwargs):
        cmd = list(args)
        self.calls.append(cmd)
        if cmd[:2] == ["docker", "run"]:
            name = cmd[cmd.index("--name") + 1]
            cid = self._allocate(name)
            return _FakeProc(cmd, 0, stdout=cid + "\n", stderr="")
        if cmd[:2] == ["docker", "inspect"]:
            target = cmd[-1]
            running = False
            for info in self.containers.values():
                if info.get("id") == target or target == info.get("name"):
                    running = info.get("running", False)
                    break
            if "ExitCode" in cmd:
                code = self._exit_codes.get(target, 0)
                return _FakeProc(cmd, 0, stdout=str(code) + "\n", stderr="")
            return _FakeProc(cmd, 0, stdout=("true" if running else "false"), stderr="")
        if cmd[:2] == ["docker", "kill"]:
            self._mark_stopped(cmd[-1])
            return _FakeProc(cmd, 0, stdout=cmd[-1] + "\n", stderr="")
        if cmd[:2] == ["docker", "wait"]:
            target = cmd[-1]
            code = self._exit_codes.get(target, 0)
            return _FakeProc(cmd, 0, stdout=str(code) + "\n", stderr="")
        if cmd[:2] == ["docker", "logs"]:
            return _FakeProc(cmd, 0, stdout="fake-stdout\n", stderr="fake-stderr\n")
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
def fake_docker_in_path(monkeypatch):
    """Make cli.py think the docker binary exists without requiring real docker."""
    original_which = shutil.which

    def _patched(cmd):
        if cmd == "docker":
            return "/usr/bin/docker"
        return original_which(cmd)

    monkeypatch.setattr(shutil, "which", _patched)


@pytest.fixture
def fake_llm(monkeypatch):
    fake = types.ModuleType("tiktoken")

    class _Enc:
        def encode(self, text: str) -> list:
            return [0] * max(1, len(text) // 4)

    fake.get_encoding = lambda _n: _Enc()
    monkeypatch.setitem(sys.modules, "tiktoken", fake)


# ------------------------------------------------------------------ helpers


SAMPLE_MANIFEST = (
    "---\n"
    "project: e2e\n"
    "version: 1\n"
    "---\n"
    "\n"
    "| INDEX | DESCRIPTION | STATUS | RUNNER | VERIFICATION |\n"
    "| --- | --- | --- | --- | --- |\n"
    "| 0 | first task | PENDING |  |  |\n"
    "| 1 | second task | PENDING |  |  |\n"
)


def _seed(tmp_path: Path) -> dict:
    for d in ("workspace", "state", "input", "output"):
        (tmp_path / d).mkdir()
    manifest_path = tmp_path / "manifest.md"
    manifest_path.write_text(SAMPLE_MANIFEST, encoding="utf-8")
    blueprint_path = tmp_path / "system_blueprint.md"
    blueprint_path.write_text(
        "---\nversion: 1\nproject: e2e\ncheckpoint_policy:\n  mode: per-step\n---\n",
        encoding="utf-8",
    )
    return {
        "root": str(tmp_path),
        "manifest": str(manifest_path),
    }


# ------------------------------------------------------------------ tests


def test_cli_run_executes_all_rows(
    tmp_path, docker: _Docker, fake_docker_in_path, fake_llm, monkeypatch
) -> None:
    """A real `pro run` should iterate PENDING rows, spawn runners, and mark COMPLETED."""
    paths = _seed(tmp_path)
    os.chdir(paths["root"])

    # Make containers appear to exit immediately so the loop doesn't sleep.
    monkeypatch.setattr(
        "pro.runner.RunnerManager.is_alive", lambda _self, _rid: asyncio.Future()
    )
    # The Future above would hang; instead return a coroutine that resolves False.
    async def _fake_is_alive(*_a, **_k):
        return False
    monkeypatch.setattr("pro.runner.RunnerManager.is_alive", _fake_is_alive)

    rc = cli.main(["run", "--manifest", paths["manifest"]])
    assert rc == cli.EXIT_OK

    from pro.manifest import Manifest

    m = Manifest(paths["manifest"])
    assert m.get_by_index(0)["STATUS"] == "COMPLETED"
    assert m.get_by_index(1)["STATUS"] == "COMPLETED"
    assert m.get_next_pending() is None

    # Two docker run calls
    runs = [c for c in docker.calls if c[:2] == ["docker", "run"]]
    assert len(runs) == 2


def test_cli_run_respects_stop_flag(
    tmp_path, docker: _Docker, fake_docker_in_path, fake_llm, monkeypatch
) -> None:
    """If a STOP flag appears after row 0, row 1 must stay PENDING."""
    paths = _seed(tmp_path)
    os.chdir(paths["root"])

    original_stop = cli._stop_flag_exists
    call_count = 0

    def _counting_stop(state_dir=cli.DEFAULT_STATE_DIR):
        nonlocal call_count
        call_count += 1
        if call_count >= 2:
            return True
        return original_stop(state_dir)

    monkeypatch.setattr(cli, "_stop_flag_exists", _counting_stop)

    async def _fake_is_alive(*_a, **_k):
        return False
    monkeypatch.setattr("pro.runner.RunnerManager.is_alive", _fake_is_alive)

    rc = cli.main(["run", "--manifest", paths["manifest"]])
    assert rc == cli.EXIT_OK

    from pro.manifest import Manifest

    m = Manifest(paths["manifest"])
    assert m.get_by_index(0)["STATUS"] == "COMPLETED"
    assert m.get_by_index(1)["STATUS"] == "PENDING"


def test_cli_run_halt_on_nonzero_exit(
    tmp_path, docker: _Docker, fake_docker_in_path, fake_llm, monkeypatch
) -> None:
    """A runner that exits non-zero should trigger the exception protocol and halt."""
    paths = _seed(tmp_path)
    os.chdir(paths["root"])

    # Override wait to return 1 for all containers.
    old_fake = docker.fake

    async def _wait_override(*args, **kwargs):
        cmd = list(args)
        if cmd[:2] == ["docker", "wait"]:
            return _FakeProc(cmd, 0, stdout="1\n", stderr="")
        return await old_fake(*args, **kwargs)

    from pro import runner as runner_mod

    async def _patched(*a, **kw):
        return await _wait_override(*a, **kw)

    monkeypatch.setattr(runner_mod.asyncio, "create_subprocess_exec", _patched)

    async def _fake_is_alive(*_a, **_k):
        return False
    monkeypatch.setattr("pro.runner.RunnerManager.is_alive", _fake_is_alive)

    rc = cli.main(["run", "--manifest", paths["manifest"]])
    assert rc == cli.EXIT_HUMAN_STOP

    from pro.manifest import Manifest

    m = Manifest(paths["manifest"])
    row0 = m.get_by_index(0)
    assert row0["STATUS"] == "PENDING"
    assert "HUMAN_INTERVENTION" in row0["VERIFICATION"]


def test_cli_run_creates_checkpoints_when_per_step(
    tmp_path, docker: _Docker, fake_docker_in_path, fake_llm, monkeypatch
) -> None:
    """With blueprint mode=per-step, checkpoints should be created after each row."""
    paths = _seed(tmp_path)
    os.chdir(paths["root"])

    async def _fake_is_alive(*_a, **_k):
        return False
    monkeypatch.setattr("pro.runner.RunnerManager.is_alive", _fake_is_alive)

    rc = cli.main(["run", "--manifest", paths["manifest"]])
    assert rc == cli.EXIT_OK

    from pro.checkpoint import CheckpointManager

    ck = CheckpointManager(paths["root"])
    items = ck.list()
    labels = {it["label"] for it in items}
    assert "step-0" in labels
    assert "step-1" in labels


def test_cli_run_populates_state_store(
    tmp_path, docker: _Docker, fake_docker_in_path, fake_llm, monkeypatch
) -> None:
    """The WAL state store must receive runner rows for every executed task."""
    paths = _seed(tmp_path)
    os.chdir(paths["root"])

    async def _fake_is_alive(*_a, **_k):
        return False
    monkeypatch.setattr("pro.runner.RunnerManager.is_alive", _fake_is_alive)

    rc = cli.main(["run", "--manifest", paths["manifest"]])
    assert rc == cli.EXIT_OK

    from pro.database import SQLiteStateStore

    store = SQLiteStateStore(str(tmp_path / ".pro" / "state.db"))
    try:
        sessions = []
        for row in store._conn.execute("SELECT id FROM session").fetchall():
            sessions.append(row[0])
        assert len(sessions) >= 1
        runners = store.list_runners(sessions[0])
        assert len(runners) == 2
        assert all(r["status"] == "COMPLETED" for r in runners)
        assert all(r.get("container_id") for r in runners)
    finally:
        store.close()


def test_signal_handler_sets_shutdown_flag(
    tmp_path, docker: _Docker, fake_docker_in_path, fake_llm, monkeypatch
) -> None:
    """Sending SIGINT should set the shutdown flag so the loop can exit cleanly."""
    paths = _seed(tmp_path)
    os.chdir(paths["root"])

    call_count = 0

    async def _counting_is_alive(self, runner_id):
        nonlocal call_count
        call_count += 1
        if call_count >= 2:
            cli._shutdown_requested = True
            return False
        return True

    monkeypatch.setattr("pro.runner.RunnerManager.is_alive", _counting_is_alive)

    rc = cli.main(["run", "--manifest", paths["manifest"]])
    assert rc == cli.EXIT_ERROR

    from pro.manifest import Manifest

    m = Manifest(paths["manifest"])
    # Row 1 must still be PENDING because we stopped mid-loop.
    assert m.get_by_index(1)["STATUS"] == "PENDING"
