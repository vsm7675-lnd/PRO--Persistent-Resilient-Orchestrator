"""Tests for pro.runner. Mocks asyncio.create_subprocess_exec — no real docker calls."""

import asyncio
import os
import sys
from typing import List

import pytest


# --- fake subprocess machinery --------------------------------------------


class _FakeProc:
    def __init__(self, args: List[str], rc: int, stdout: str = "", stderr: str = "") -> None:
        self.args = args
        self._rc = rc
        self._stdout = stdout.encode("utf-8")
        self._stderr = stderr.encode("utf-8")
        self.returncode: int = None
        self.communicated = False
        self.killed = False

    async def communicate(self):
        self.communicated = True
        self.returncode = self._rc
        return self._stdout, self._stderr

    def kill(self) -> None:
        self.killed = True


class _SubprocessRecorder:
    """Records every asyncio.create_subprocess_exec call and serves canned responses."""

    def __init__(self) -> None:
        self.calls: List[List[str]] = []
        # responses is consumed in order; each entry is (rc, stdout, stderr)
        self.responses: list = []
        # short-circuit for `docker inspect` queries
        self.inspect_running: bool = True

    def queue(self, rc: int, stdout: str = "", stderr: str = "") -> None:
        self.responses.append((rc, stdout, stderr))

    async def fake_create_subprocess_exec(self, *args, **kwargs):
        self.calls.append(list(args))
        # Special-case `docker inspect` so callers can toggle aliveness easily.
        if len(args) >= 2 and args[1] == "inspect":
            # If the format asks for ExitCode, return a numeric string.
            if any("ExitCode" in a for a in args):
                stdout = "0" if self.inspect_running else "7"
            else:
                stdout = "true" if self.inspect_running else "false"
            return _FakeProc(list(args), 0, stdout=stdout, stderr="")
        if not self.responses:
            # Default: success with empty output
            return _FakeProc(list(args), 0, stdout="", stderr="")
        rc, so, se = self.responses.pop(0)
        return _FakeProc(list(args), rc, stdout=so, stderr=se)


@pytest.fixture
def recorder(monkeypatch) -> _SubprocessRecorder:
    rec = _SubprocessRecorder()

    async def _patched(*args, **kwargs):
        return await rec.fake_create_subprocess_exec(*args, **kwargs)

    # Patch the module under test
    from pro import runner as runner_mod
    monkeypatch.setattr(runner_mod.asyncio, "create_subprocess_exec", _patched)
    return rec


def _find_call(rec: _SubprocessRecorder, *needle: str) -> List[str]:
    for call in rec.calls:
        if all(n in call for n in needle):
            return call
    raise AssertionError(f"no call matched {needle!r}; saw {rec.calls!r}")


# --- tests ----------------------------------------------------------------


def test_spawn_returns_runner_id_and_uses_async(recorder: _SubprocessRecorder) -> None:
    """spawn() must use asyncio.create_subprocess_exec and return a string id."""
    from pro.runner import RunnerManager

    recorder.queue(rc=0, stdout="abc123container\n")
    mgr = RunnerManager(
        workspace_dir="ws",
        state_dir="state",
        input_dir="input",
        output_dir="output",
    )

    runner_id = asyncio.run(
        mgr.spawn(
            image="python:3.11-slim",
            command=["python", "run.py"],
            volumes={},
            env={"FOO": "bar"},
            limits={"memory": "256m", "cpus": "1.0"},
        )
    )
    assert isinstance(runner_id, str) and runner_id
    # Exactly one docker run call
    docker_runs = [c for c in recorder.calls if c[:2] == ["docker", "run"]]
    assert len(docker_runs) == 1
    call = docker_runs[0]
    # Security flags are present (all single-token `=` form).
    assert "--read-only" in call
    assert "--cap-drop=ALL" in call
    assert "--network=none" in call
    # `--pids-limit` is emitted as `--pids-limit=256` (one token).
    assert any(f.startswith("--pids-limit") for f in call)


    # Memory and cpus passed through
    assert "--memory" in call and "256m" in call
    assert "--cpus" in call and "1.0" in call
    # Volume mounts (workspace rw, state ro, input ro, output rw)
    assert any(":/workspace:rw" in x for x in call)
    assert any(":/state:ro" in x for x in call)
    assert any(":/input:ro" in x for x in call)
    assert any(":/output:rw" in x for x in call)
    # Image + command at the tail
    assert call[-3:] == ["python:3.11-slim", "python", "run.py"]
    # Env propagated
    assert "-e" in call and "FOO=bar" in call
    # Recorded for later use
    assert mgr._runners[runner_id]["container_id"] == "abc123container"


def test_blueprint_mount_is_read_only(recorder: _SubprocessRecorder) -> None:
    """If a blueprint path is configured, it must be mounted :ro."""
    from pro.runner import RunnerManager

    recorder.queue(rc=0, stdout="cid\n")
    mgr = RunnerManager(blueprint_path="system_blueprint.md")
    asyncio.run(
        mgr.spawn(
            image="alpine:3",
            command=["sh", "-c", "echo hi"],
            volumes={},
            env={},
            limits={},
        )
    )
    call = _find_call(recorder, "docker", "run")
    assert any(":/blueprint.md:ro" in x for x in call)


def test_spawn_docker_failure_raises(recorder: _SubprocessRecorder) -> None:
    """A non-zero rc from docker run must raise RunnerError and clean up state."""
    from pro.runner import RunnerError, RunnerManager

    recorder.queue(rc=125, stdout="", stderr="image not found")
    mgr = RunnerManager()
    with pytest.raises(RunnerError):
        asyncio.run(
            mgr.spawn(
                image="nope:latest",
                command=["x"],
                volumes={},
                env={},
                limits={},
            )
        )
    assert mgr._runners == {}


def test_is_alive_uses_docker_inspect(recorder: _SubprocessRecorder) -> None:
    """is_alive() must consult `docker inspect` and return True when running."""
    from pro.runner import RunnerManager

    recorder.queue(rc=0, stdout="cid\n")
    mgr = RunnerManager()
    rid = asyncio.run(
        mgr.spawn("alpine:3", ["true"], {}, {}, {})
    )
    recorder.inspect_running = True
    assert asyncio.run(mgr.is_alive(rid)) is True
    recorder.inspect_running = False
    assert asyncio.run(mgr.is_alive(rid)) is False
    # Unknown runner
    assert asyncio.run(mgr.is_alive("does-not-exist")) is False


def test_kill_invokes_docker_kill_and_wait(recorder: _SubprocessRecorder) -> None:
    """kill() must invoke `docker kill` then `docker wait` and drop the record."""
    from pro.runner import RunnerManager

    recorder.queue(rc=0, stdout="cid\n")
    mgr = RunnerManager()
    rid = asyncio.run(mgr.spawn("alpine:3", ["sleep", "1"], {}, {}, {}))
    recorder.queue(rc=0)  # docker kill
    recorder.queue(rc=0)  # docker wait
    recorder.inspect_running = False  # so is_alive() returns False after kill
    asyncio.run(mgr.kill(rid))
    kill_calls = [c for c in recorder.calls if c[:2] == ["docker", "kill"]]
    wait_calls = [c for c in recorder.calls if c[:2] == ["docker", "wait"]]
    assert len(kill_calls) == 1
    assert len(wait_calls) == 1
    # Record is removed once the container is confirmed gone
    assert rid not in mgr._runners


def test_get_logs_returns_stdout_and_stderr(recorder: _SubprocessRecorder) -> None:
    """get_logs() must call `docker logs` and return the captured streams."""
    from pro.runner import RunnerManager

    recorder.queue(rc=0, stdout="cid\n")
    mgr = RunnerManager()
    rid = asyncio.run(mgr.spawn("alpine:3", ["sh"], {}, {}, {}))
    # Combine docker's stdout (which carries merged logs) into a meaningful response
    recorder.queue(
        rc=0,
        stdout="hello-out\nerr-line\n",
        stderr="",
    )
    out, err = asyncio.run(mgr.get_logs(rid))
    assert "hello-out" in out
    logs_call = _find_call(recorder, "docker", "logs")
    assert "--no-color" in logs_call


def test_unknown_runner_get_logs_raises(recorder: _SubprocessRecorder) -> None:
    """get_logs() must raise for an unknown runner id."""
    from pro.runner import RunnerError, RunnerManager

    mgr = RunnerManager()
    with pytest.raises(RunnerError):
        asyncio.run(mgr.get_logs("nope"))


def test_no_blocking_subprocess_import(monkeypatch) -> None:
    """`subprocess.run` must not be called from runner.py — only asyncio is used."""
    from pro import runner as runner_mod
    # Sanity: the module does not import or call subprocess.run / subprocess.Popen
    src = open(runner_mod.__file__, "r", encoding="utf-8").read()
    assert "subprocess.run" not in src
    assert "subprocess.Popen" not in src
    assert "asyncio.create_subprocess_exec" in src


# --- New tests for the security fixes ------------------------------------


def test_spawn_passes_container_name(recorder: _SubprocessRecorder) -> None:
    """docker run argv must include --name so subsequent docker commands can target it."""
    from pro.runner import RunnerManager

    recorder.queue(rc=0, stdout="cid0001\n")
    mgr = RunnerManager()
    rid = asyncio.run(
        mgr.spawn("alpine:3", ["true"], {}, {}, {})
    )
    call = next(c for c in recorder.calls if c[:2] == ["docker", "run"])
    assert "--name" in call
    name_idx = call.index("--name")
    name_value = call[name_idx + 1]
    assert name_value == mgr._runners[rid]["name"]
    assert name_value.startswith("pro-runner-")


def test_kill_uses_container_id(recorder: _SubprocessRecorder) -> None:
    """kill() should docker-kill the actual container_id, not an arbitrary name."""
    from pro.runner import RunnerManager

    recorder.queue(rc=0, stdout="cidabcd\n")
    mgr = RunnerManager()
    rid = asyncio.run(mgr.spawn("alpine:3", ["sleep", "1"], {}, {}, {}))
    recorder.queue(rc=0)  # docker kill
    recorder.queue(rc=0)  # docker wait
    asyncio.run(mgr.kill(rid))
    kill_call = next(c for c in recorder.calls if c[:2] == ["docker", "kill"])
    # The last token in the kill argv is the target, and it must be
    # the container_id we got from docker run.
    assert kill_call[-1] == "cidabcd"


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Deny-list is Unix-path-based; on Windows '/etc' resolves to C:\\etc which is not on the list.",
)
def test_spawn_rejects_forbidden_host_path(tmp_path) -> None:
    """A workspace_dir that resolves to a forbidden host path must raise RunnerError."""
    from pro.runner import RunnerError, RunnerManager

    with pytest.raises(RunnerError):
        RunnerManager(workspace_dir="/etc")


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Deny-list is Unix-path-based.",
)
def test_spawn_rejects_etc_subdir(tmp_path) -> None:
    """A path under /etc must be rejected as a host path."""
    from pro.runner import RunnerError, RunnerManager

    with pytest.raises(RunnerError):
        RunnerManager(workspace_dir="/etc/some-project")


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Deny-list is Unix-path-based.",
)
def test_spawn_rejects_root(tmp_path) -> None:
    """The literal "/" must be rejected as a host path."""
    from pro.runner import RunnerError, RunnerManager

    with pytest.raises(RunnerError):
        RunnerManager(workspace_dir="/")


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="Windows-specific path checks.",
)
def test_spawn_rejects_windows_system_root(tmp_path) -> None:
    r"""C:\Windows must be rejected as a host path on Windows."""
    from pro.runner import RunnerError, RunnerManager

    with pytest.raises(RunnerError):
        RunnerManager(workspace_dir="C:\\Windows")


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="Windows-specific path checks.",
)
def test_spawn_rejects_program_files(tmp_path) -> None:
    r"""C:\Program Files must be rejected as a host path on Windows."""
    from pro.runner import RunnerError, RunnerManager

    with pytest.raises(RunnerError):
        RunnerManager(workspace_dir="C:\\Program Files")


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="Windows-specific path checks.",
)
def test_spawn_rejects_windows_system32_subdir(tmp_path) -> None:
    r"""A path under C:\Windows\System32 must be rejected on Windows."""
    from pro.runner import RunnerError, RunnerManager

    with pytest.raises(RunnerError):
        RunnerManager(workspace_dir="C:\\Windows\\System32\\evil")



def test_spawn_rejects_nul_in_env(recorder: _SubprocessRecorder) -> None:
    """An env value containing a NUL byte must be rejected at spawn time."""
    from pro.runner import RunnerError, RunnerManager

    mgr = RunnerManager()
    with pytest.raises(RunnerError):
        asyncio.run(
            mgr.spawn("alpine:3", ["true"], env={"BAD": "value\x00with-nul"}, limits={})
        )


def test_spawn_rejects_dash_prefixed_env_value(recorder: _SubprocessRecorder) -> None:
    """An env value starting with '-' must be rejected (could become a docker flag)."""
    from pro.runner import RunnerError, RunnerManager

    mgr = RunnerManager()
    with pytest.raises(RunnerError):
        asyncio.run(
            mgr.spawn("alpine:3", ["true"], env={"BAD": "--privileged"}, limits={})
        )


def test_runner_manager_async_context_manager(recorder: _SubprocessRecorder) -> None:
    """RunnerManager supports async `async with` and aclose() tears down runners."""
    from pro.runner import RunnerManager

    # Queue order must match the actual call order:
    #   1. spawn (consumed first)
    #   2. kill (during aclose)
    #   3. wait (during aclose)
    recorder.queue(rc=0, stdout="cidctx\n")  # spawn
    recorder.queue(rc=0)                          # docker kill
    recorder.queue(rc=0)                          # docker wait

    async def _go():
        async with RunnerManager() as mgr:
            rid = await mgr.spawn("alpine:3", ["sleep", "5"], {}, {}, {})
            assert rid in mgr._runners
        # __aexit__ called aclose() which should have tried to kill
        assert mgr._closed is True

    asyncio.run(_go())


def test_wait_returns_exit_code(recorder: _SubprocessRecorder) -> None:
    """wait() must call docker wait and return the exit code as an int."""
    from pro.runner import RunnerManager

    recorder.queue(rc=0, stdout="cidwait\n")  # spawn
    recorder.queue(rc=0, stdout="42\n")         # docker wait
    mgr = RunnerManager()
    rid = asyncio.run(mgr.spawn("alpine:3", ["false"], {}, {}, {}))
    exit_code = asyncio.run(mgr.wait(rid))
    assert exit_code == 42
    wait_call = next(c for c in recorder.calls if c[:2] == ["docker", "wait"])
    assert wait_call[-1] == "cidwait"


def test_get_exit_code_returns_int(recorder: _SubprocessRecorder) -> None:
    """get_exit_code() must call docker inspect and parse the exit code."""
    from pro.runner import RunnerManager

    recorder.queue(rc=0, stdout="cidexit\n")   # spawn
    mgr = RunnerManager()
    rid = asyncio.run(mgr.spawn("alpine:3", ["sh"], {}, {}, {}))
    # Set inspect_running=False so the fixture yields a non-zero exit code.
    recorder.inspect_running = False
    code = asyncio.run(mgr.get_exit_code(rid))
    assert code == 7
    inspect_call = next(c for c in recorder.calls if c[:2] == ["docker", "inspect"])
    assert "{{.State.ExitCode}}" in inspect_call


def test_wait_unknown_runner_raises(recorder: _SubprocessRecorder) -> None:
    """wait() must raise RunnerError for an unknown runner id."""
    from pro.runner import RunnerError, RunnerManager

    mgr = RunnerManager()
    with pytest.raises(RunnerError):
        asyncio.run(mgr.wait("nope"))


def test_get_exit_code_unknown_runner_raises(recorder: _SubprocessRecorder) -> None:
    """get_exit_code() must raise RunnerError for an unknown runner id."""
    from pro.runner import RunnerError, RunnerManager

    mgr = RunnerManager()
    with pytest.raises(RunnerError):
        asyncio.run(mgr.get_exit_code("nope"))



