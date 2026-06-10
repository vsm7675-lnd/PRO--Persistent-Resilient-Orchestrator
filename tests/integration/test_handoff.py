"""End-to-end integration test: two-runner handoff using all Phase 1 modules.

No real docker, no real LLM, no real API calls — subprocess and LLM are mocked.
Exercises: Manifest, SQLiteStateStore, CheckpointManager, atomic_fs.
"""

import asyncio
import json
import os
import sys
import types
from typing import List

import pytest


# --- Test fixtures shared by every mocked layer ----------------------------


SAMPLE_MANIFEST = (
    "---\n"
    "project: handoff\n"
    "version: 1\n"
    "---\n"
    "\n"
    "| INDEX | DESCRIPTION | STATUS | RUNNER | VERIFICATION |\n"
    "| --- | --- | --- | --- | --- |\n"
    "| 001 | first task: write delta | PENDING |  |  |\n"
    "| 002 | second task: verify delta | PENDING |  |  |\n"
)


class _FakeProc:
    def __init__(self, args: List[str], rc: int, stdout: str = "", stderr: str = "") -> None:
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


class _DockerRecorder:
    """Records docker invocations and dispatches canned responses per command."""

    def __init__(self) -> None:
        self.calls: List[List[str]] = []
        self.containers: dict = {}  # name -> {"running": bool}
        self.scripted_outputs: dict = {}  # cid -> {"delta": ..., "verify": ...}
        self._counter = 0

    def queue_container(self, name: str) -> str:
        """Allocate a fake container id, register it as 'running'."""
        self._counter += 1
        cid = f"cid{self._counter:04d}"
        self.containers[name] = {"running": True, "id": cid}
        # Simulate stdout (delta) and stderr (verify-result) that the container
        # would have written during its lifetime.
        self.scripted_outputs[cid] = {
            "delta": {"produced_by": name, "payload": "hello from " + name},
            "verify": {"checks_passed": 2, "checks_failed": 0},
        }
        return cid

    def mark_stopped(self, name: str) -> None:
        if name in self.containers:
            self.containers[name]["running"] = False

    async def fake_create_subprocess_exec(self, *args, **kwargs):
        cmd = list(args)
        self.calls.append(cmd)
        if cmd[:2] == ["docker", "run"]:
            # Tail: [..., image, cmd1, cmd2, ...] — first is image, then runner cmd
            image = cmd[-3] if len(cmd) >= 3 else "?"
            runner_cmd = cmd[-2:]
            # Allocate a unique container name; the manager will have set the
            # -d flag so the first stdout line is the container id.
            name = f"pro-runner-mock{self._counter + 1:04d}"
            cid = self.queue_container(name)
            return _FakeProc(cmd, 0, stdout=cid + "\n", stderr="")
        if cmd[:2] == ["docker", "inspect"]:
            name = cmd[-1]
            running = self.containers.get(name, {}).get("running", False)
            return _FakeProc(cmd, 0, stdout=("true" if running else "false"), stderr="")
        if cmd[:2] == ["docker", "kill"]:
            name = cmd[-1]
            self.mark_stopped(name)
            return _FakeProc(cmd, 0, stdout=name + "\n", stderr="")
        if cmd[:2] == ["docker", "wait"]:
            name = cmd[-1]
            return _FakeProc(cmd, 0, stdout="0\n", stderr="")
        if cmd[:2] == ["docker", "logs"]:
            name = cmd[-1]
            cid = self.containers.get(name, {}).get("id", "")
            payload = self.scripted_outputs.get(cid, {})
            out = json.dumps(payload.get("delta", {})) + "\n"
            err = json.dumps(payload.get("verify", {})) + "\n"
            return _FakeProc(cmd, 0, stdout=out, stderr=err)
        # Default
        return _FakeProc(cmd, 0, stdout="", stderr="")


@pytest.fixture
def docker(monkeypatch):
    """Patch pro.runner.asyncio.create_subprocess_exec with the recorder."""
    rec = _DockerRecorder()
    from pro import runner as runner_mod

    async def _patched(*args, **kwargs):
        return await rec.fake_create_subprocess_exec(*args, **kwargs)

    monkeypatch.setattr(runner_mod.asyncio, "create_subprocess_exec", _patched)
    return rec


@pytest.fixture
def fake_llm(monkeypatch):
    """Install a fake tiktoken so no tokenizer network/disk access happens."""
    fake = types.ModuleType("tiktoken")

    class _Enc:
        def encode(self, text: str) -> list:
            return [0] * max(1, len(text) // 4)

    fake.get_encoding = lambda _n: _Enc()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "tiktoken", fake)


# --- helpers ---------------------------------------------------------------


def _seed_dirs(tmp_path) -> dict:
    """Create the workspace/state/input/output tree and a starting manifest."""
    for d in ("workspace", "state", "input", "output"):
        (tmp_path / d).mkdir()
    manifest_path = tmp_path / "manifest.md"
    manifest_path.write_text(SAMPLE_MANIFEST, encoding="utf-8")
    return {
        "workspace": str(tmp_path / "workspace"),
        "state": str(tmp_path / "state"),
        "input": str(tmp_path / "input"),
        "output": str(tmp_path / "output"),
        "manifest": str(manifest_path),
    }


def _simulate_runner(runner_id: str, output_dir: str, task_id: str) -> None:
    """Pretend the container did its work: write delta.json + verification.json."""
    from pathlib import Path

    delta = {
        "task": task_id,
        "produced_by": runner_id,
        "output_files": [f"{task_id}.txt"],
    }
    verify = {
        "task": task_id,
        "checks_passed": 2,
        "checks_failed": 0,
        "ok": True,
    }
    out = Path(output_dir)
    (out / "delta.json").write_text(json.dumps(delta), encoding="utf-8")
    (out / "verification.json").write_text(json.dumps(verify), encoding="utf-8")


# --- the integration test --------------------------------------------------


def test_two_runner_handoff(
    tmp_path, docker: _DockerRecorder, fake_llm, monkeypatch
) -> None:
    """End-to-end: two runners, handoff via disk, manifest updates, checkpoint."""
    from pro.checkpoint import CheckpointManager
    from pro.database import SQLiteStateStore
    from pro.manifest import Manifest
    from pro.runner import RunnerManager

    paths = _seed_dirs(tmp_path)
    manifest = Manifest(paths["manifest"])
    assert manifest.get_next_pending() is not None
    assert manifest.get_next_pending()[0] == 0

    # ----- 1) Create session in the state store --------------------------
    store = SQLiteStateStore(str(tmp_path / "handoff.db"))
    try:
        sid = store.create_session(paths["manifest"])
        assert sid
        session = store.get_session(sid)
        assert session["status"] == "ACTIVE"
        assert session["manifest_path"] == paths["manifest"]

        # ----- 2) Runner-001 executes row 0 -------------------------------
        mgr = RunnerManager(
            workspace_dir=paths["workspace"],
            state_dir=paths["state"],
            input_dir=paths["input"],
            output_dir=paths["output"],
        )
        rid_001 = asyncio.run(
            mgr.spawn(
                image="alpine:3",
                command=["sh", "-c", "echo hello"],
                env={"TASK": "001"},
                limits={"memory": "128m", "cpus": "0.5", "timeout": 30},
            )
        )
        assert isinstance(rid_001, str) and rid_001
        # Sanity: docker run was called with the expected security flags
        run_call = next(
            c for c in docker.calls if c[:2] == ["docker", "run"]
        )
        for flag in ("--read-only", "--cap-drop=ALL", "--network=none", "--pids-limit"):
            # `in` on a list is exact-match, so accept both `--pids-limit`
            # alone and `--pids-limit=256`.
            assert flag in run_call or any(
                f == flag or f.startswith(flag + "=") for f in run_call
            )
        assert any(":/workspace:rw" in x for x in run_call)
        assert any(":/state:ro" in x for x in run_call)
        assert any(":/input:ro" in x for x in run_call)
        assert any(":/output:rw" in x for x in run_call)

        # Runner-001 simulates doing its task
        _simulate_runner(rid_001, paths["output"], "001")
        assert (tmp_path / "output" / "delta.json").exists()
        assert (tmp_path / "output" / "verification.json").exists()

        # LLM audit via token clamp (mocked tiktoken). The fake encoder
        # counts 1 token per 4 chars; we use a long-ish estimate so the
        # post-call audit (120 tokens) is within the default 50% drift.
        from pro.token_clamp import TokenClamp
        clamp = TokenClamp(budget=10000, output_dir=str(tmp_path / "output"))
        clamp.estimate("a" * 600)  # ~150 tokens; within drift of 120
        clamp.audit(120)  # within budget

        # Mark 001 COMPLETED on the manifest and persist
        manifest.update_status(0, "COMPLETED", runner="runner-001", verification="ok")
        assert manifest.get_by_index(0)["STATUS"] == "COMPLETED"
        # Reload to confirm on-disk persistence
        m2 = Manifest(paths["manifest"])
        assert m2.get_by_index(0)["STATUS"] == "COMPLETED"
        assert m2.get_by_index(0)["RUNNER"] == "runner-001"
        # And the next pending is now row 1
        nxt = m2.get_next_pending()
        assert nxt is not None and nxt[0] == 1

        # ----- 3) Checkpoint the current source tree ---------------------
        # Snapshot the workspace (where runner-001 wrote files).
        ck = CheckpointManager(str(tmp_path / "proj"))
        ck.create(paths["workspace"], "after-001")
        assert ck.verify("after-001") is True
        items = ck.list()
        assert any(item["label"] == "after-001" for item in items)

        # ----- 4) Runner-002 reads the manifest + prior delta ------------
        # Persist the manifest into workspace so runner-002 can read it
        # alongside delta.json (which is in /output).
        import shutil

        shutil.copy(paths["manifest"], os.path.join(paths["workspace"], "manifest.md"))
        # Runner-002 reads the manifest and the prior delta before doing its task
        runner_002_manifest = Manifest(os.path.join(paths["workspace"], "manifest.md"))
        assert runner_002_manifest.get_by_index(0)["STATUS"] == "COMPLETED"
        with open(os.path.join(paths["output"], "delta.json"), "r", encoding="utf-8") as f:
            prior_delta = json.load(f)
        assert prior_delta["task"] == "001"

        # Spawn runner-002
        rid_002 = asyncio.run(
            mgr.spawn(
                image="alpine:3",
                command=["sh", "-c", "cat /workspace/manifest.md"],
                env={"TASK": "002"},
                limits={"memory": "128m", "cpus": "0.5", "timeout": 30},
            )
        )
        assert rid_002 != rid_001
        # Simulate runner-002's verification of the handoff
        _simulate_runner(rid_002, paths["output"], "002")

        # Mark 002 COMPLETED
        manifest.update_status(1, "COMPLETED", runner="runner-002", verification="ok")
        m3 = Manifest(paths["manifest"])
        assert m3.get_by_index(1)["STATUS"] == "COMPLETED"
        assert m3.get_by_index(1)["RUNNER"] == "runner-002"
        # Nothing left pending
        assert m3.get_next_pending() is None

        # ----- 5) Cleanup ------------------------------------------------
        asyncio.run(mgr.kill(rid_001))
        asyncio.run(mgr.kill(rid_002))
    finally:
        store.close()
