"""SecurityProfile: derive hardened docker run flags from a SandboxConfig."""

import os
from typing import List, Optional, Tuple

from pro.config import SandboxConfig



# Hard-coded mandatory security flags. Every sandbox MUST carry these.
# IMPORTANT: when the runner builds the argv, some flags are emitted as
# two separate tokens (e.g. `--network none`), so each required item is
# listed as a tuple of (token-pairs) — all of which must appear in order
# in the produced argv. We accept BOTH the two-token form (`--network none`)
# and the single-token `=` form (`--network=none`) as equivalent; the
# runner currently emits the `=` form.
_REQUIRED_FLAGS: List[tuple] = [
    ("--read-only",),
    ("--cap-drop=ALL",),
    ("--security-opt=no-new-privileges",),
    ("--network=none",),
]



# Forbidden docker flags / argv tokens. We use a combination of
# exact-match and prefix-match to be robust without false positives.
# (Previously this used substring matches like "-v /:/" which were
# both confusing and easy to bypass — see P0-7.)
_FORBIDDEN_EXACT = {
    "--privileged",
    "--network=host",
    "--network=HOST",
    "--pid=host",
    "--ipc=host",
    "--userns=host",
}
_FORBIDDEN_PREFIX = (
    "--cap-add",          # any addition of capabilities is denied
    "--device",           # no host device passthrough
    "--volume",           # refuse the long form; only -v is allowed
    "--privileged",
)


def _is_forbidden(flag: str) -> str:
    """Return a reason string if `flag` is forbidden, else empty string."""
    if flag in _FORBIDDEN_EXACT:
        return f"exact match {flag!r}"
    for bad in _FORBIDDEN_PREFIX:
        if flag == bad or flag.startswith(bad + "=") or flag.startswith(bad + " "):
            return f"prefix match {bad!r}"
    return ""


class SecurityProfile:
    """Builds and validates the security-critical docker run flags for a sandbox."""

    def __init__(
        self,
        extra_required: Optional[List] = None,
        base_dir: Optional[str] = None,
    ) -> None:
        """Optionally tighten the required-flag set beyond the defaults.

        Each entry of `extra_required` may be a single-token string
        (e.g. `"--no-imagination"`) or a tuple of tokens that must
        appear consecutively in the argv (e.g. `("--user", "65532")`).

        `base_dir` is the project root used to resolve allowed host-path
        prefixes dynamically instead of at import time.
        """
        self.required_flags: List[tuple] = list(_REQUIRED_FLAGS)
        if extra_required:
            for item in extra_required:
                if isinstance(item, str):
                    self.required_flags.append((item,))
                else:
                    self.required_flags.append(tuple(item))
        self._base_dir = base_dir


    # The canonical (single source of truth) security flags. Every
    # security-relevant docker-run flag the runner applies is listed
    # here. Both `build_flags` (two-token form) and the merged `=`
    # form used by `RunnerManager` are derived from this set.
    #
    # Order matters: `_canonical_argv()` preserves it so the resulting
    # argv is reproducible (and testable) across callers.
    _CANONICAL_SECURITY_FLAGS: List[tuple] = [
        ("--read-only",),
        ("--cap-drop=ALL",),
        ("--security-opt=no-new-privileges",),
        ("--user", "65532:65532"),
        ("--network", "none"),
        ("--pids-limit", "256"),
        ("--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=64m"),
    ]

    def canonical_security_argv(self, merged: bool = True) -> List[str]:
        """Return the canonical hardened-flag argv as a flat list.

        With `merged=True` (the default) the result is in the
        single-token `=` form (e.g. `--network=none`,
        `--user=65532:65532`); the caller can splat this directly into
        a `docker run` argv. With `merged=False` the result is the
        two-token form, which is what `build_flags` and the
        `SecurityProfile.validate()` unit tests expect.

        This is the SINGLE source of truth for the security flags; both
        `build_flags` and `RunnerManager._security_flags` now delegate
        to here so the two paths can never drift.
        """
        argv: List[str] = []
        for seq in self._CANONICAL_SECURITY_FLAGS:
            if merged and len(seq) == 2 and seq[0].startswith("-"):
                argv.append(f"{seq[0]}={seq[1]}")
            else:
                argv.extend(seq)
        return argv

    def build_flags(self, config: SandboxConfig) -> List[str]:
        """Return the docker run flag list that the manager must apply for this sandbox.

        Resource limits (`--memory`, `--cpus`, `--stop-timeout`) are
        appended on top of the canonical security set so the SandboxConfig
        knobs are honoured.
        """
        flags: List[str] = []
        # 1) Canonical hardened-security set (two-token form, for
        #    backwards-compat with the test suite that asserts on this).
        flags.extend(self.canonical_security_argv(merged=False))
        # 2) Resource limits from the SandboxConfig.
        if config.memory_limit:
            flags.extend(["--memory", str(config.memory_limit)])
        if config.cpu_limit:
            flags.extend(["--cpus", str(config.cpu_limit)])
        if config.timeout and int(config.timeout) > 0:
            flags.extend(["--stop-timeout", str(int(config.timeout))])
        return flags

    def validate(self, flags: List[str]) -> None:
        """Raise if `flags` is missing any of the mandatory security flags.

        Each required flag is a tuple of one or more tokens that must
        appear consecutively in `flags`. We accept BOTH the canonical
        two-token form (e.g. `("--network", "none")`) AND the
        single-token `=` form (e.g. `("--network=none",)`) as
        equivalent. This is intentional: SecurityProfile.build_flags
        still emits the two-token form, while RunnerManager has been
        consolidated to the `=` form to keep `docker run` argv
        round-trips simple.
        """
        missing: List[tuple] = []
        for seq in self.required_flags:
            n = len(seq)
            # 1) Canonical sequence-as-tokens match.
            if any(flags[i : i + n] == list(seq) for i in range(len(flags) - n + 1)):
                continue
            # 2) Two-token required flag → accept merged `=` form.
            if n == 2 and seq[0].startswith("-"):
                merged = f"{seq[0]}={seq[1]}"
                if merged in flags:
                    continue
            # 3) Merged required flag → accept two-token split form.
            if n == 1 and "=" in seq[0]:
                base = seq[0].split("=", 1)[0]
                value = seq[0].split("=", 1)[1]
                if any(
                    flags[i] == base and flags[i + 1] == value
                    for i in range(len(flags) - 1)
                ):
                    continue
            missing.append(seq)
        if missing:
            raise ValueError(
                f"docker run argv is missing required security flags: {missing!r}"
            )
        for f in flags:
            reason = _is_forbidden(f)
            if reason:
                raise ValueError(
                    f"docker run argv contains forbidden flag {f!r} ({reason})"
                )


    @property
    def allowed_host_prefixes(self) -> Tuple[str, ...]:
        """Return allowed host-path prefixes resolved against the project root.

        Computed dynamically so chdir() after import does not invalidate
        the prefix list.
        """
        base = self._base_dir or os.getcwd()
        return (
            os.path.abspath(os.path.join(base, "workspace")),
            os.path.abspath(os.path.join(base, "output")),
            os.path.abspath(os.path.join(base, "input")),
            os.path.abspath(os.path.join(base, "state")),
        )


# A module-level default profile for callers that don't need to customise.
DEFAULT = SecurityProfile()



