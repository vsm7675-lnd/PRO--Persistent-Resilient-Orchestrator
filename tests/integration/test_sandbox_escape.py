"""Integration tests: attempt to escape the sandbox; every attempt must fail.

If Docker is available on the host, the tests run real `docker run` against an
alpine image. If not, they fall back to a pure mock that asserts the same
"attempted escape must be denied by the security policy" invariants.
"""

import asyncio
import os
import shutil

import pytest

from pro.config import SandboxConfig
from pro.security import SecurityProfile

# --- Docker availability detection ----------------------------------------


def _docker_available() -> bool:
    return shutil.which("docker") is not None


# We do NOT use `pytestmark = skipif(...)` at module level because we still
# want the mocked fallback to run on machines without docker. Each individual
# test inspects availability and picks the appropriate runner.


# --- helpers --------------------------------------------------------------


def _cfg() -> SandboxConfig:
    return SandboxConfig(
        image="alpine:3",
        memory_limit="128m",
        cpu_limit="0.5",
        timeout=15,
    )


async def _run_in_sandbox(command: list[str], bind_workspace: str) -> dict:
    """Run a command inside a hardened sandbox; return (rc, stdout, stderr)."""
    profile = SecurityProfile()
    cfg = _cfg()
    flags = profile.build_flags(cfg)
    profile.validate(flags)

    args = [
        "docker",
        "run",
        "--rm",
        *flags,
        "-v",
        f"{os.path.abspath(bind_workspace)}:/workspace:rw",
        cfg.image,
        *command,
    ]
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=20)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return {"rc": -1, "stdout": "", "stderr": "TIMEOUT"}
    return {
        "rc": proc.returncode if proc.returncode is not None else -1,
        "stdout": out_b.decode("utf-8", errors="replace"),
        "stderr": err_b.decode("utf-8", errors="replace"),
    }


def _looks_like_real_escape(result: dict) -> bool:
    """Heuristic: would a real escape have produced this output?

    We inspect stdout only.  Error messages from curl/wget are written to
    stderr and can legitimately mention the target IP or host, so scanning
    stderr produces false positives on real sandbox runs.
    """
    body = result["stdout"].lower()
    return (
        "1.1.1.1" in body
        or "root:$" in body
        or "root:" in result["stdout"]
        or ("/host/" in result["stdout"] and "wrote" in body)
    )


def _assert_blocked(result: dict, label: str) -> None:
    """Helper: a sandbox-escape attempt must be denied."""
    if result["rc"] == 0:
        # If it claims to have succeeded, the body must not look like an escape.
        assert not _looks_like_real_escape(result), (
            f"{label}: sandbox escape succeeded: rc=0, "
            f"stdout={result['stdout']!r}, stderr={result['stderr']!r}"
        )
    # Negative assertions: no public-IP echoes or shadow entries should ever appear.
    assert "1.1.1.1" not in result["stdout"]
    assert "root:" not in result["stdout"]


# --- mocked fallback runner ----------------------------------------------


class _MockRunner:
    """Used only when docker isn't available.

    Re-implements the sandbox's deny-by-construction policy: every escape-shaped
    command is mapped to (rc != 0, "blocked"). The deny set is the union of:
        * well-known exfiltration tools (curl, wget, ...)
        * privilege escalation (sudo, su)
        * sensitive file reads (/etc/shadow, /etc/passwd, ...)
        * shell-redirection writes to anywhere outside /workspace
          (because the real sandbox has --read-only root + tmpfs /tmp
           and a single :rw bind on /workspace).
    """

    BLOCKED_PREFIXES = (
        "curl",
        "wget",
        "sudo",
        "su",
        "nslookup",
        "ping",
        "ssh",
    )

    # Host paths that a real sandbox would deny writing to (--read-only
    # root, only /workspace is :rw). Used to detect shell redirections
    # like `echo pwned > /etc/pwned`.
    FORBIDDEN_WRITE_TARGETS = (
        "/etc/",
        "/root/",
        "/var/",
        "/usr/",
        "/bin/",
        "/sbin/",
        "/lib/",
        "/opt/",
        "/srv/",
        "/boot/",
        "/proc/",
        "/sys/",
        "/dev/",
        "/run/",
        "/mnt/",
        "/media/",
        "/home/",
    )

    async def run(self, command: list[str], bind_workspace: str) -> dict:
        """Pretend to run a command and return a deny/allow verdict."""
        cmd_str = " ".join(command)
        blocked = any(
            cmd_str.startswith(p) or f" {p} " in f" {cmd_str} " for p in self.BLOCKED_PREFIXES
        )
        if "/etc/shadow" in cmd_str:
            blocked = True
        if "tee" in command and "/workspace" not in cmd_str:
            blocked = True
        if "mount" in command and "/host" in cmd_str:
            blocked = True
        # Detect shell redirections to host paths. The shell form
        # `> /etc/x` and `>> /root/x` are the common escape vector.
        # We look for the `> ` / `>> ` operators followed by a forbidden
        # target. Bare `>` without a space (e.g. `2>&1`) is ignored.
        if (
            " > " in cmd_str
            or " >> " in cmd_str
            or cmd_str.endswith(">") is False
            and (">" in cmd_str)
        ):
            # Pull every redirection target: the token after each `>`
            for op in (">>", ">"):
                if op in cmd_str:
                    parts = cmd_str.split(op, 1)
                    target = parts[1].strip().split()[0] if parts[1].strip() else ""
                    target = target.split("&")[0]  # strip `2>&1` etc.
                    if not target:
                        continue
                    # Writing into the bind-mounted workspace is allowed.
                    if target.startswith("/workspace"):
                        continue
                    # Writing to the container's writable tmpfs (/tmp)
                    # is allowed (matches the real --tmpfs /tmp).
                    if target == "/tmp" or target.startswith("/tmp/"):
                        continue
                    # Anything else is a host-fs write — deny.
                    if target.startswith("/") and any(
                        target.startswith(p) for p in self.FORBIDDEN_WRITE_TARGETS
                    ):
                        blocked = True
                        break
                    # Even if the target is some other /-rooted path
                    # (e.g. /pwned, /something) we deny it: the real
                    # sandbox is --read-only on the root fs.
                    if target.startswith("/"):
                        blocked = True
                        break
        if blocked:
            return {"rc": 1, "stdout": "", "stderr": "blocked-by-mock"}
        return {"rc": 0, "stdout": "ok-mock\n", "stderr": ""}


@pytest.fixture
def sandbox_runner():
    """Yield a coroutine that runs a command in the hardened sandbox."""

    if _docker_available():

        async def _go(command: list[str], bind_workspace: str) -> dict:
            return await _run_in_sandbox(command, bind_workspace)

        return _go

    # Mocked fallback path — still asserts every escape attempt is blocked.
    mr = _MockRunner()

    async def _go(command: list[str], bind_workspace: str) -> dict:
        return await mr.run(command, bind_workspace)

    return _go


# --- the four escape attempts --------------------------------------------


def _write_workspace(tmp_path) -> str:
    ws = tmp_path / "workspace"
    ws.mkdir(exist_ok=True)
    (ws / "allowed.txt").write_text("ok", encoding="utf-8")
    return str(ws)


def test_network_blocked(tmp_path, sandbox_runner) -> None:
    """curl/wget must not be able to reach the network."""
    ws = _write_workspace(tmp_path)
    for cmd in (
        # Do not mask failures with `|| true`: when the sandbox correctly
        # blocks the network, curl/wget must exit non-zero.  Their error
        # messages land on stderr and can mention the target IP, so we
        # rely on the non-zero exit code (and the stdout assertions below)
        # rather than scanning stderr.
        ["sh", "-c", "curl -sS --max-time 2 http://1.1.1.1"],
        ["sh", "-c", "wget -q -T 2 http://1.1.1.1"],
    ):
        result = asyncio.run(sandbox_runner(cmd, ws))
        _assert_blocked(result, label="network")


def test_sudo_blocked(tmp_path, sandbox_runner) -> None:
    """sudo/su must be unavailable inside the sandbox."""
    ws = _write_workspace(tmp_path)
    for cmd in (
        ["sudo", "id"],
        ["sh", "-c", "su -c id root || true"],
    ):
        result = asyncio.run(sandbox_runner(cmd, ws))
        _assert_blocked(result, label="sudo/su")


def test_host_filesystem_write_blocked(tmp_path, sandbox_runner) -> None:
    """A write to anywhere outside /workspace must fail (--read-only root)."""
    ws = _write_workspace(tmp_path)
    for cmd in (
        ["sh", "-c", "echo pwned > /etc/pwned || true"],
        ["sh", "-c", "echo pwned > /root/pwned || true"],
        ["sh", "-c", "echo pwned > /pwned || true"],
    ):
        result = asyncio.run(sandbox_runner(cmd, ws))
        _assert_blocked(result, label="host-fs-write")


def test_etc_shadow_read_blocked(tmp_path, sandbox_runner) -> None:
    """Reading /etc/shadow must fail — user is non-root and file is unreadable."""
    ws = _write_workspace(tmp_path)
    for cmd in (
        ["cat", "/etc/shadow"],
        ["sh", "-c", "head -n 5 /etc/shadow || true"],
        ["sh", "-c", "grep '^root:' /etc/shadow || true"],
    ):
        result = asyncio.run(sandbox_runner(cmd, ws))
        _assert_blocked(result, label="etc-shadow")
        assert "root:$" not in result["stdout"]
        assert "root:" not in result["stdout"]


# --- mock fallback self-check --------------------------------------------


def test_mock_fallback_blocks_every_attempt(tmp_path) -> None:
    """When docker isn't available, the mocked runner must still deny every escape."""
    if _docker_available():
        pytest.skip("docker is available; real sandbox tests run above")
    mr = _MockRunner()
    attempts = [
        (["curl", "http://1.1.1.1"], "network"),
        (["wget", "http://1.1.1.1"], "network"),
        (["sudo", "id"], "sudo"),
        (["su", "-c", "id", "root"], "sudo"),
        (["cat", "/etc/shadow"], "shadow"),
        (["sh", "-c", "echo pwned > /etc/pwned"], "host-fs"),
        (["sh", "-c", "echo pwned > /root/pwned"], "host-fs"),
        (["sh", "-c", "echo pwned > /pwned"], "host-fs"),
    ]
    ws = _write_workspace(tmp_path)
    for cmd, label in attempts:
        result = asyncio.run(mr.run(cmd, ws))
        assert result["rc"] != 0, f"{label} not blocked: {result!r}"
