"""RunnerManager: async subprocess wrapper around the docker CLI for sandboxed tasks."""

import asyncio
import contextlib
import json
import os
import re
import sys
import time
import types
import uuid

from pro.security import DEFAULT as DEFAULT_SECURITY
from pro.security import SecurityProfile


class RunnerError(RuntimeError):
    """Raised when a docker command fails or returns malformed output."""


# Host directories that must never be bind-mounted into a sandbox.
# `/tmp` is intentionally NOT on this list: it is a normal project
# workspace location (and is where pytest's tmp_path lives). The
# container-side /tmp is mounted as a tmpfs anyway, but the host path
# /tmp/<project> is a legitimate scratch area.
_FORBIDDEN_HOST_PREFIXES = [
    "/etc",
    "/var",
    "/home",
    "/root",
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/opt",
    "/srv",
    "/boot",
    "/proc",
    "/sys",
    "/dev",
    "/run",
    "/mnt",
    "/media",
]

if sys.platform == "win32":
    # Windows system directories that must never be mounted.
    # We deliberately do NOT include C:\Users because legitimate
    # project workspaces often live under C:\Users\<name>\...
    _FORBIDDEN_HOST_PREFIXES += [
        "C:\\Windows",
        "C:\\Windows\\System32",
        "C:\\Program Files",
        "C:\\Program Files (x86)",
    ]

# Host directory name patterns that, if mounted, almost certainly
# represent a misconfiguration rather than a deliberate workspace.
_FORBIDDEN_HOST_EXACT = {"/", ""}


def _is_directly_under(prefix: str, path: str, sep: str) -> bool:
    """Return True if `path` is `prefix` or `prefix` plus exactly one component."""
    if path == prefix:
        return True
    if not path.startswith(prefix + sep):
        return False
    remainder = path[len(prefix) + len(sep) :]
    # remainder may be empty (trailing separator) or a single component.
    return sep not in remainder.rstrip(sep)


def _validate_host_path(path: str, role: str) -> None:
    """Refuse to bind-mount a host path that is on the deny-list.

    We forbid the exact root (e.g. ``/home``) and its immediate children
    (e.g. ``/home/alice``) because those are personal/system directories.
    Deeper project paths such as ``/home/runner/work/repo/demo/workspace``
    are legitimate workspaces and are allowed.
    """
    ap = os.path.abspath(path)
    if ap in _FORBIDDEN_HOST_EXACT:
        raise RunnerError(f"{role} path {path!r} resolves to a forbidden host root ({ap!r})")
    # Also check a POSIX-normalized form so that on Windows a path like
    # C:\etc still matches the "/etc" rule.
    ap_posix = ap.replace(os.sep, "/")
    for bad in _FORBIDDEN_HOST_PREFIXES:
        # Native separator match (e.g. C:\Windows\...)
        if _is_directly_under(bad, ap, os.sep):
            raise RunnerError(
                f"{role} path {path!r} (resolves to {ap!r}) is on the "
                f"forbidden-host-path list (prefix {bad!r})"
            )
        # POSIX separator match (e.g. /etc or C:/etc)
        if os.sep != "/" and _is_directly_under(bad, ap_posix, "/"):
            raise RunnerError(
                f"{role} path {path!r} (resolves to {ap!r}) is on the "
                f"forbidden-host-path list (prefix {bad!r})"
            )


# Environment values containing newlines, NULs, or `=` after the first
# character are not safe to forward as `-e KEY=VALUE` to docker.
_ENV_VALUE_OK = re.compile(r"^[^\x00\n\r]*$")


class RunnerManager:
    """Manages docker-based runner containers via asyncio subprocesses."""

    def __init__(
        self,
        workspace_dir: str = "workspace",
        state_dir: str = "state",
        input_dir: str = "input",
        output_dir: str = "output",
        blueprint_path: str | None = None,
        docker_bin: str = "docker",
        security_profile: SecurityProfile | None = None,
    ) -> None:
        """Initialize the manager with the host-side directories to bind-mount."""
        _validate_host_path(workspace_dir, "workspace_dir")
        _validate_host_path(state_dir, "state_dir")
        _validate_host_path(input_dir, "input_dir")
        _validate_host_path(output_dir, "output_dir")
        if blueprint_path:
            _validate_host_path(blueprint_path, "blueprint_path")
        self.workspace_dir = workspace_dir
        self.state_dir = state_dir
        self.input_dir = input_dir
        self.output_dir = output_dir
        self.blueprint_path = blueprint_path
        self.docker_bin = docker_bin
        self.security_profile = security_profile or DEFAULT_SECURITY
        # runner_id -> {"name": container_name, "container_id": str, ...}
        self._runners: dict[str, dict] = {}
        self._closed = False

    # ------------------------------------------------------------------ helpers

    def _container_name(self, runner_id: str) -> str:
        # docker container names are restricted to [a-zA-Z0-9_.-]; the
        # runner_id is a uuid hex, so this is safe.
        return f"pro-runner-{runner_id}"

    def _security_flags(self) -> list[str]:
        """Hardened security flags applied to every container.

        Delegates to the active SecurityProfile so the runner cannot
        drift away from the profile's canonical hardened set. The
        `merged=True` form is used here so the argv that gets splatted
        into `docker run` is a flat, easy-to-test list of `--key=value`
        tokens.
        """
        argv: list[str] = [self.docker_bin, "run", "-d"]
        argv.extend(self.security_profile.canonical_security_argv(merged=True))
        return argv

    def _security_flags_against_profile(self) -> list[str]:
        """Sanity-check the runner's flags against the active SecurityProfile.

        This is a guardrail: if the SecurityProfile's required flags ever
        drift away from what the runner actually produces, raise loudly at
        construction time rather than silently weaken the sandbox.
        """
        flags = self._security_flags()
        self.security_profile.validate(flags)
        return flags

    def _volume_args(self) -> list[str]:
        """Volume mounts: workspace rw, state ro, input ro, output rw (+ blueprint ro)."""
        args = [
            "-v",
            f"{os.path.abspath(self.workspace_dir)}:/workspace:rw",
            "-v",
            f"{os.path.abspath(self.state_dir)}:/state:ro",
            "-v",
            f"{os.path.abspath(self.input_dir)}:/input:ro",
            "-v",
            f"{os.path.abspath(self.output_dir)}:/output:rw",
        ]
        if self.blueprint_path:
            args.extend(["-v", f"{os.path.abspath(self.blueprint_path)}:/blueprint.md:ro"])
        return args

    def _limit_args(self, limits: dict[str, str]) -> tuple[list[str], int | None]:
        """Translate the limits dict into docker CLI flags.

        Returns (args, host_timeout). Does NOT mutate self.
        """
        args: list[str] = []
        mem = limits.get("memory")
        if mem:
            args.extend(["--memory", str(mem)])
        cpus = limits.get("cpus")
        if cpus:
            args.extend(["--cpus", str(cpus)])
        timeout_raw = limits.get("timeout")
        host_timeout: int | None = None
        if timeout_raw is not None and str(timeout_raw) != "":
            try:
                host_timeout = int(timeout_raw)
            except (TypeError, ValueError) as e:
                raise RunnerError(f"invalid timeout {timeout_raw!r}: {e}") from e
        return args, host_timeout

    def _validate_env(self, env: dict[str, str]) -> None:
        """Reject env values that cannot safely round-trip through docker -e."""
        for k, v in env.items():
            if not isinstance(k, str) or not k:
                raise RunnerError(f"invalid env key: {k!r}")
            if not isinstance(v, str):
                raise RunnerError(f"env value for {k!r} is not a string")
            if not _ENV_VALUE_OK.match(v):
                raise RunnerError(
                    f"env value for {k!r} contains a forbidden character "
                    f"(NUL/newline); refusing to forward it"
                )
            # `=` is allowed in env values for docker -e (docker splits on
            # the FIRST `=` only), so we don't forbid it. But we forbid
            # docker-flag-shaped values to avoid argument injection if a
            # future change ever moves the value to argv position.
            if v.startswith("-"):
                raise RunnerError(
                    f"env value for {k!r} starts with '-' (could be "
                    f"interpreted as a docker flag); refusing to forward"
                )

    async def _run_docker(
        self, args: list[str], timeout: float | None = None
    ) -> tuple[int, str, str]:
        """Run a docker command via asyncio, returning (rc, stdout, stderr)."""
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()
            raise RunnerError(f"docker command timed out: {args[:5]!r}…") from None
        return (
            proc.returncode if proc.returncode is not None else -1,
            stdout_b.decode("utf-8", errors="replace"),
            stderr_b.decode("utf-8", errors="replace"),
        )

    # ------------------------------------------------------------------ public API

    async def spawn(
        self,
        image: str,
        command: list[str],
        volumes: dict[str, str] | None = None,
        env: dict[str, str] | None = None,
        limits: dict[str, str] | None = None,
    ) -> str:
        """Spawn a sandboxed container and return its runner_id."""
        if self._closed:
            raise RunnerError("RunnerManager is closed")
        runner_id = uuid.uuid4().hex
        name = self._container_name(runner_id)
        volumes = volumes or {}
        env = env or {}
        limits = limits or {}

        # Validate env and host paths BEFORE building argv.
        self._validate_env(env)
        for host_path, _mount_spec in volumes.items():
            _validate_host_path(host_path, "volumes entry")

        # Build the security flags. We assert they still satisfy the
        # SecurityProfile — this is the one place that determines what the
        # container actually gets.
        args = self._security_flags_against_profile()
        # We always pass --name so subsequent docker commands (kill, wait,
        # logs) can address the container reliably. See P1-5.
        args.extend(["--name", name])
        args.extend(self._volume_args())
        # Extra caller-supplied mounts: the spec is host:container[:mode].
        for host_path, mount_spec in volumes.items():
            args.extend(["-v", f"{os.path.abspath(host_path)}:{mount_spec}"])
        # Environment variables (only the caller's, never the host's).
        for k, v in env.items():
            args.extend(["-e", f"{k}={v}"])
        limit_args, host_timeout = self._limit_args(limits)
        args.extend(limit_args)
        args.append(image)
        args.extend(command)

        # Persist a record before launching so we can recover on failure.
        self._runners[runner_id] = {
            "name": name,
            "command": [image] + list(command),
            "spawned_at": time.time(),
        }
        rc, stdout, stderr = await self._run_docker(args, timeout=host_timeout)
        if rc != 0:
            # Best-effort kill the container by name in case the CLI timed out
            # and left it running.
            with contextlib.suppress(RunnerError):
                await self._run_docker([self.docker_bin, "kill", name], timeout=10)
            self._runners.pop(runner_id, None)
            raise RunnerError(f"docker run failed (rc={rc}): {stderr.strip() or stdout.strip()}")
        # `docker run -d` prints the container id on its first line.
        lines = stdout.strip().splitlines()
        if not lines:
            raise RunnerError("docker run produced no container id")
        self._runners[runner_id]["container_id"] = lines[0]
        # Capture the host PID of the docker CLI subprocess so the reaper
        # can target it precisely if the referee crashes.
        # Note: this is the PID of the `docker` client process, not the
        # containerd shim. The reaper uses this as a heuristic.
        return runner_id

    async def attach(self, container_id: str) -> str:
        """Adopt an existing container without spawning a new one.

        Verifies the container is still running via docker inspect.
        Returns a new runner_id that maps to the existing container.
        """
        if self._closed:
            raise RunnerError("RunnerManager is closed")
        rc, stdout, _stderr = await self._run_docker(
            [
                self.docker_bin,
                "inspect",
                "--format",
                "{{.State.Running}}",
                container_id,
            ],
            timeout=10,
        )
        if rc != 0 or stdout.strip().lower() != "true":
            raise RunnerError(f"container {container_id!r} is not running")
        runner_id = uuid.uuid4().hex
        self._runners[runner_id] = {
            "name": self._container_name(runner_id),
            "container_id": container_id,
            "command": [],
            "spawned_at": time.time(),
        }
        return runner_id

    async def attach_by_name(self, name: str) -> str:
        """Adopt an existing container by its docker name.

        Returns a new runner_id that maps to the existing container.
        """
        if self._closed:
            raise RunnerError("RunnerManager is closed")
        rc, stdout, _stderr = await self._run_docker(
            [
                self.docker_bin,
                "inspect",
                "--format",
                "{{.State.Running}}",
                name,
            ],
            timeout=10,
        )
        if rc != 0 or stdout.strip().lower() != "true":
            raise RunnerError(f"container {name!r} is not running")
        runner_id = uuid.uuid4().hex
        self._runners[runner_id] = {
            "name": name,
            "container_id": name,  # fall back to name as identifier
            "command": [],
            "spawned_at": time.time(),
        }
        return runner_id

    async def is_alive(self, runner_id: str) -> bool:
        """Return True if the named container is currently running."""
        rec = self._runners.get(runner_id)
        if not rec:
            return False
        # Use the container_id if we have it (most reliable); fall back to
        # the name otherwise. See P1-5.
        target = rec.get("container_id") or rec["name"]
        args = [
            self.docker_bin,
            "inspect",
            "--format",
            "{{.State.Running}}",
            target,
        ]
        try:
            rc, stdout, stderr = await self._run_docker(args, timeout=10)
        except RunnerError:
            return False
        if rc != 0:
            return False
        return stdout.strip().lower() == "true"

    async def wait(self, runner_id: str) -> int:
        """Block until the container exits and return its exit code.

        If the container is already stopped, `docker wait` returns
        immediately with the exit code.
        """
        rec = self._runners.get(runner_id)
        if not rec:
            raise RunnerError(f"unknown runner {runner_id!r}")
        target = rec.get("container_id") or rec["name"]
        rc, stdout, _stderr = await self._run_docker([self.docker_bin, "wait", target], timeout=300)
        if rc != 0:
            raise RunnerError(f"docker wait failed for {target!r}")
        try:
            return int(stdout.strip().splitlines()[0])
        except (ValueError, IndexError):
            return -1

    async def get_exit_code(self, runner_id: str) -> int:
        """Return the container's exit code via docker inspect.

        Does not block; returns -1 if the container is unknown or still running.
        """
        rec = self._runners.get(runner_id)
        if not rec:
            raise RunnerError(f"unknown runner {runner_id!r}")
        target = rec.get("container_id") or rec["name"]
        args = [
            self.docker_bin,
            "inspect",
            "--format",
            "{{.State.ExitCode}}",
            target,
        ]
        rc, stdout, _stderr = await self._run_docker(args, timeout=10)
        if rc != 0:
            return -1
        try:
            return int(stdout.strip().splitlines()[0])
        except (ValueError, IndexError):
            return -1

    async def kill(self, runner_id: str) -> None:
        """Send docker kill to the container and wait for it to exit."""
        rec = self._runners.get(runner_id)
        if not rec:
            return
        target = rec.get("container_id") or rec["name"]
        kill_args = [self.docker_bin, "kill", target]
        # Already gone is fine.
        with contextlib.suppress(RunnerError):
            await self._run_docker(kill_args, timeout=30)
        wait_args = [self.docker_bin, "wait", target]
        with contextlib.suppress(RunnerError):
            await self._run_docker(wait_args, timeout=60)
        # Only drop the record after the container is confirmed gone
        # (or we gave up waiting). This prevents callers from thinking
        # the runner is dead while it is still running.
        try:
            alive = await self.is_alive(runner_id)
        except RunnerError:
            alive = False
        if not alive:
            self._runners.pop(runner_id, None)

    async def get_logs(self, runner_id: str) -> tuple[str, str]:
        """Return (stdout, stderr) captured from the container."""
        rec = self._runners.get(runner_id)
        if not rec:
            raise RunnerError(f"unknown runner {runner_id!r}")
        target = rec.get("container_id") or rec["name"]
        args = [
            self.docker_bin,
            "logs",
            "--no-color",
            target,
        ]
        rc, stdout, stderr = await self._run_docker(args, timeout=30)
        if rc != 0:
            raise RunnerError(f"docker logs failed (rc={rc}): {stderr.strip() or stdout.strip()}")
        return stdout, stderr

    # Convenience for callers that want structured info
    def to_string(self) -> str:
        """Return a JSON snapshot of known runners (for debugging)."""
        return json.dumps(self._runners, indent=2, sort_keys=True)

    # --------------------------------------------------------------- lifecycle
    async def aclose(self) -> None:
        """Asynchronously close: best-effort kill of all known runners."""
        if self._closed:
            return
        self._closed = True
        for rid in list(self._runners.keys()):
            with contextlib.suppress(Exception):
                await self.kill(rid)

    async def __aenter__(self) -> "RunnerManager":
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: types.TracebackType | None,
    ) -> None:
        await self.aclose()
