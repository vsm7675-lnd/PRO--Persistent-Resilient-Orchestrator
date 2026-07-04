"""Tests for pro.blueprint."""

import pytest

from pro.blueprint import Blueprint

VALID_BLUEPRINT = (
    "---\n"
    "version: 1\n"
    "project: demo\n"
    "objective: ship a small CLI\n"
    "boundaries:\n"
    "  - no network calls\n"
    "  - no background services\n"
    "exception_protocol:\n"
    "  on_error: halt\n"
    "  notify: operator\n"
    "checkpoint_policy:\n"
    "  mode: per-step\n"
    "  autosave: true\n"
    "---\n"
)


def _write(path: str, content: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def test_load_valid_blueprint_and_accessors(tmp_path):
    """A valid blueprint should load and every accessor should return the right type/value."""
    path = str(tmp_path / "system_blueprint.md")
    _write(path, VALID_BLUEPRINT)

    bp = Blueprint(path)

    assert isinstance(bp.objective(), str)
    assert bp.objective() == "ship a small CLI"

    bounds = bp.boundaries()
    assert isinstance(bounds, list)
    assert all(isinstance(b, str) for b in bounds)
    assert bounds == ["no network calls", "no background services"]

    ep = bp.exception_protocol()
    assert isinstance(ep, dict)
    assert ep == {"on_error": "halt", "notify": "operator"}

    cp = bp.checkpoint_policy()
    assert isinstance(cp, dict)
    assert cp["mode"] == "per-step"
    assert cp["autosave"] is True


def test_missing_required_field_raises(tmp_path):
    """Missing required fields should raise ValueError on load."""
    base = (
        "---\n"
        "version: 1\n"
        "project: demo\n"
        "objective: x\n"
        "boundaries: []\n"
        "exception_protocol: {}\n"
        "checkpoint_policy:\n"
        "  mode: per-step\n"
        "---\n"
    )

    # Missing 'project'
    missing_project = base.replace("project: demo\n", "")
    path = str(tmp_path / "bp_no_project.md")
    _write(path, missing_project)
    with pytest.raises(ValueError):
        Blueprint(path)

    # Missing 'version'
    missing_version = base.replace("version: 1\n", "")
    path = str(tmp_path / "bp_no_version.md")
    _write(path, missing_version)
    with pytest.raises(ValueError):
        Blueprint(path)

    # Missing 'checkpoint_policy.mode'
    missing_mode = base.replace("  mode: per-step\n", "")
    path = str(tmp_path / "bp_no_mode.md")
    _write(path, missing_mode)
    with pytest.raises(ValueError):
        Blueprint(path)

    # And missing 'checkpoint_policy' entirely
    no_cp = base.replace("checkpoint_policy:\n  mode: per-step\n", "")
    path = str(tmp_path / "bp_no_cp.md")
    _write(path, no_cp)
    with pytest.raises(ValueError):
        Blueprint(path)


def test_write_operation_raises(tmp_path):
    """A Blueprint is read-only; any write method must raise an exception."""
    path = str(tmp_path / "system_blueprint.md")
    _write(path, VALID_BLUEPRINT)

    bp = Blueprint(path)
    with pytest.raises(RuntimeError):
        bp.save()
    with pytest.raises(RuntimeError):
        bp.write()
