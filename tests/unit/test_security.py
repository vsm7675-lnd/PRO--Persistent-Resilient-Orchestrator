"""Tests for pro.security.SecurityProfile."""

import pytest
from pydantic import ValidationError

from pro.config import SandboxConfig
from pro.security import SecurityProfile


def _cfg(**overrides) -> SandboxConfig:
    defaults = {
        "image": "alpine:3",
        "memory_limit": "256m",
        "cpu_limit": "0.5",
        "timeout": 30,
    }
    defaults.update(overrides)
    return SandboxConfig(**defaults)


def test_build_flags_includes_all_mandatory_hardening() -> None:
    """Every mandatory security flag must be present in the produced argv."""
    flags = SecurityProfile().build_flags(_cfg())
    for f in ("--read-only", "--cap-drop=ALL", "--network", "none"):
        assert f in flags
    assert "--security-opt=no-new-privileges" in flags
    assert "--user" in flags
    # Resource limits from the SandboxConfig
    assert "--memory" in flags and "256m" in flags
    assert "--cpus" in flags and "0.5" in flags
    assert "--stop-timeout" in flags and "30" in flags
    # A scratch tmpfs is mounted to give --read-only containers a writable spot.
    # build_flags emits this as two tokens ("--tmpfs", "/tmp:rw,...") so we
    # check for the adjacent pair rather than a single combined token.
    pairs = list(zip(flags, flags[1:]))
    assert any(
        a == "--tmpfs" and b.startswith("/tmp")
        for a, b in pairs
    )



def test_build_flags_handles_missing_resource_values() -> None:
    """Empty/zero resource values must NOT generate empty docker flags."""
    flags = SecurityProfile().build_flags(
        _cfg(memory_limit="", cpu_limit="", timeout=0)
    )
    assert "--memory" not in flags
    assert "--cpus" not in flags
    # timeout <= 0 must not produce a --stop-timeout
    assert "--stop-timeout" not in flags


def test_validate_passes_for_complete_flag_set() -> None:
    """A complete hardened argv should validate cleanly."""
    flags = SecurityProfile().build_flags(_cfg())
    SecurityProfile().validate(flags)  # must not raise


def test_validate_rejects_missing_required_flag() -> None:
    """Dropping --read-only (or any other required flag) must raise ValueError."""
    flags = SecurityProfile().build_flags(_cfg())
    flags = [f for f in flags if f != "--read-only"]
    with pytest.raises(ValueError):
        SecurityProfile().validate(flags)


def test_validate_rejects_forbidden_flags() -> None:
    """--privileged, --cap-add, --network=host, etc. must be rejected."""
    sp = SecurityProfile()
    for bad in (
        "--privileged",
        "--cap-add=NET_ADMIN",
        "--cap-add",                # bare form too
        "--network=host",
        "--network=HOST",
        "--pid=host",
        "--ipc=host",
        "--userns=host",
        "--device=/dev/sda",        # no host device passthrough
        "--volume",                 # long-form forbidden
    ):
        flags = sp.build_flags(_cfg()) + [bad]
        with pytest.raises(ValueError):
            sp.validate(flags)



def test_default_profile_is_strict() -> None:
    """The module-level DEFAULT profile must enforce the same rules."""
    from pro.security import DEFAULT

    flags = DEFAULT.build_flags(_cfg())
    DEFAULT.validate(flags)


def test_extra_required_flags_are_enforced() -> None:
    """A profile with extra_required can demand more flags than the defaults."""
    sp = SecurityProfile(extra_required=["--user"])
    flags = sp.build_flags(_cfg())
    # --user is already produced by build_flags, so this passes
    sp.validate(flags)
    # And demanding an unrelated flag we didn't add must fail
    sp2 = SecurityProfile(extra_required=["--no-imagination"])
    with pytest.raises(ValueError):
        sp2.validate(flags)
