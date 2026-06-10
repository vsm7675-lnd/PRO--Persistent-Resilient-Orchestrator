"""Tests for pro.exceptions.ExceptionProtocol."""

import os

import pytest

from pro.exceptions import HUMAN_INTERVENTION_VERIFICATION, ExceptionProtocol
from pro.error_classifier import ErrorClassifier


SAMPLE_MANIFEST = (
    "---\n"
    "project: exc-test\n"
    "version: 1\n"
    "---\n"
    "\n"
    "| INDEX | DESCRIPTION | STATUS | RUNNER | VERIFICATION |\n"
    "| --- | --- | --- | --- | --- |\n"
    "| 0 | first task | PENDING |  |  |\n"
    "| 1 | second task | PENDING |  |  |\n"
)


def _write(path: str, content: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


@pytest.fixture
def manifest_path(tmp_path):
    p = str(tmp_path / "manifest.md")
    _write(p, SAMPLE_MANIFEST)
    return p


def test_three_retryable_failures_open_circuit(
    manifest_path, tmp_path
) -> None:
    """Three RETRYABLE failures on the same index must open the breaker."""
    from pro.exceptions import CircuitBreaker
    from pro.manifest import Manifest

    m = Manifest(manifest_path)
    ep = ExceptionProtocol(
        classifier=ErrorClassifier(),
        breaker=CircuitBreaker(max_retries=2),
        checkpoint_manager=None,
    )

    for _ in range(3):
        ep.handle(
            {
                "index": 0,
                "stderr": "HTTP 429 too many requests",
                "exit_code": 0,
                "runner": "r",
            },
            m,
        )
    # Three attempts (2 retries) — breaker opens on the 3rd record.
    assert ep.breaker.is_open(0) is True
    # And the manifest row must NOT have been rewritten (still PENDING).
    assert m.get_by_index(0)["STATUS"] == "PENDING"


def test_non_retryable_triggers_immediate_stop(manifest_path, tmp_path) -> None:
    """A single NON_RETRYABLE failure must halt the run and rewrite the manifest."""
    from pro.exceptions import CircuitBreaker
    from pro.manifest import Manifest

    p = str(tmp_path / "manifest.md")
    m = Manifest(p)
    ck_root = tmp_path / "ck"
    ck_root.mkdir()
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "x.txt").write_text("data", encoding="utf-8")
    from pro.checkpoint import CheckpointManager

    ep = ExceptionProtocol(
        classifier=ErrorClassifier(),
        breaker=CircuitBreaker(),
        checkpoint_manager=CheckpointManager(str(ck_root)),
        workspace_dir=str(ws),
    )

    ep.handle(
        {
            "index": 0,
            "stderr": "SyntaxError: invalid syntax",
            "exit_code": 1,
            "runner": "r-A",
        },
        m,
    )
    # Manifest is rewritten to PENDING with the human-stop message
    row = m.get_by_index(0)
    assert row["STATUS"] == "PENDING"
    assert row["VERIFICATION"] == HUMAN_INTERVENTION_VERIFICATION
    assert row["RUNNER"] == "r-A"
    # And a halt checkpoint was taken
    items = ep.checkpoint_manager.list()
    assert any(item["label"] == "halt-0" for item in items)


def test_unknown_defaults_to_non_retryable(manifest_path, tmp_path) -> None:
    """UNKNOWN stderr must be treated like NON_RETRYABLE: immediate halt, no retry."""
    from pro.exceptions import CircuitBreaker
    from pro.manifest import Manifest

    p = str(tmp_path / "manifest.md")
    m = Manifest(p)
    ep = ExceptionProtocol(
        classifier=ErrorClassifier(),
        breaker=CircuitBreaker(),
        checkpoint_manager=None,
    )
    ep.handle(
        {
            "index": 1,
            "stderr": "UNKNOWN",
            "exit_code": 1,
            "runner": "r-B",
        },
        m,
    )
    row = m.get_by_index(1)
    assert row["STATUS"] == "PENDING"
    assert row["VERIFICATION"] == HUMAN_INTERVENTION_VERIFICATION
    # And the breaker considers the index halted (so is_open is True)
    assert ep.breaker.is_open(1) is True


def test_handle_missing_index_raises(manifest_path) -> None:
    """A failure dict that omits 'index' must raise ValueError."""
    from pro.manifest import Manifest
    from pro.exceptions import ExceptionProtocol

    m = Manifest(manifest_path)
    ep = ExceptionProtocol()
    with pytest.raises(ValueError):
        ep.handle({"stderr": "boom", "exit_code": 1, "runner": "r"}, m)
