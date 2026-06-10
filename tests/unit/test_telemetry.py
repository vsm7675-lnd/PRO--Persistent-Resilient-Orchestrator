"""Tests for pro.telemetry. Stdlib logging + json only."""

import json
import os

import pytest

from pro.telemetry import Telemetry, log_event


def _read_jsonl(path: str) -> list:
    """Parse a JSONL file and return a list of dicts (one per line)."""
    with open(path, "r", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def test_log_event_writes_valid_jsonl(tmp_path) -> None:
    """Each log_event call should produce one valid JSON object on its own line."""
    log = Telemetry(log_path=str(tmp_path / "session.jsonl"), also_stdout=False)
    log.log_event("INFO", "runner.spawned", {"runner_id": "abc", "image": "alpine"})
    log.log_event("ERROR", "runner.failed", {"runner_id": "abc", "stderr": "boom"})

    events = _read_jsonl(str(tmp_path / "session.jsonl"))
    assert len(events) == 2
    # Every line is valid JSON
    assert all(isinstance(e, dict) for e in events)
    # And every line has the structured shape
    assert events[0]["level"] == "INFO"
    assert events[0]["event_type"] == "runner.spawned"
    assert events[0]["data"]["runner_id"] == "abc"
    assert events[1]["level"] == "ERROR"
    assert events[1]["event_type"] == "runner.failed"
    assert events[1]["data"]["stderr"] == "boom"


def test_level_filtering_drops_below_min(tmp_path) -> None:
    """Events below the configured min_level must be filtered out."""
    log = Telemetry(
        log_path=str(tmp_path / "session.jsonl"),
        min_level="WARNING",
        also_stdout=False,
    )
    log.log_event("DEBUG", "trace", {"x": 1})
    log.log_event("INFO", "info.event", {"x": 2})
    log.log_event("WARNING", "warn.event", {"x": 3})
    log.log_event("ERROR", "err.event", {"x": 4})
    log.log_event("CRITICAL", "crit.event", {"x": 5})

    events = _read_jsonl(str(tmp_path / "session.jsonl"))
    levels = [e["level"] for e in events]
    assert levels == ["WARNING", "ERROR", "CRITICAL"]
    # And the data is preserved
    assert [e["data"]["x"] for e in events] == [3, 4, 5]


def test_unknown_level_does_not_drop(tmp_path) -> None:
    """An unrecognized level must not be silently filtered out."""
    log = Telemetry(
        log_path=str(tmp_path / "session.jsonl"),
        min_level="INFO",
        also_stdout=False,
    )
    log.log_event("MYSTERY", "weird.event", {"k": "v"})
    events = _read_jsonl(str(tmp_path / "session.jsonl"))
    assert len(events) == 1
    assert events[0]["level"] == "MYSTERY"


def test_invalid_min_level_raises(tmp_path) -> None:
    """An invalid min_level is a configuration error and must raise."""
    with pytest.raises(ValueError):
        Telemetry(
            log_path=str(tmp_path / "session.jsonl"),
            min_level="NOPE",
        )


def test_stdout_summary_is_human_readable(tmp_path, capsys) -> None:
    """When also_stdout is on, each event should print a one-line summary."""
    log = Telemetry(
        log_path=str(tmp_path / "session.jsonl"),
        min_level="INFO",
        also_stdout=True,
    )
    log.log_event("INFO", "manifest.updated", {"index": 0, "status": "COMPLETED"})
    captured = capsys.readouterr()
    assert "INFO" in captured.out
    assert "manifest.updated" in captured.out


def test_file_is_jsonl_parseable_by_jsonl_loads(tmp_path) -> None:
    """The session.jsonl file must be parseable line-by-line by json.loads."""
    log = Telemetry(log_path=str(tmp_path / "session.jsonl"), also_stdout=False)
    for i in range(5):
        log.log_event("INFO", "tick", {"i": i})
    path = tmp_path / "session.jsonl"
    # Open the file and parse each non-empty line independently
    with open(path, "r", encoding="utf-8") as f:
        lines = [line for line in f.read().splitlines() if line]
    assert len(lines) == 5
    parsed = [json.loads(line) for line in lines]
    assert [p["data"]["i"] for p in parsed] == [0, 1, 2, 3, 4]


def test_classifier_can_consume_stderr_field(tmp_path) -> None:
    """session.jsonl must carry enough info for the error classifier to work."""
    from pro.error_classifier import ErrorClassifier

    log = Telemetry(log_path=str(tmp_path / "session.jsonl"), also_stdout=False)
    log.log_event("ERROR", "runner.failed", {"stderr": "HTTP 429 too many requests"})
    log.log_event("ERROR", "runner.failed", {"stderr": "SyntaxError: bad syntax"})

    clf = ErrorClassifier()
    events = _read_jsonl(str(tmp_path / "session.jsonl"))
    tags = [clf.classify(e["data"]["stderr"], 0)[0] for e in events]
    assert tags[0] == "RETRYABLE"
    assert tags[1] == "NON_RETRYABLE"


def test_module_level_log_event_helper(tmp_path, monkeypatch) -> None:
    """The convenience log_event() helper should write to the default instance."""
    from pro import telemetry as t_mod

    log = Telemetry(
        log_path=str(tmp_path / "default.jsonl"),
        also_stdout=False,
    )
    monkeypatch.setattr(t_mod, "_default", log)
    t_mod.log_event("INFO", "module.event", {"k": "v"})
    events = _read_jsonl(str(tmp_path / "default.jsonl"))
    assert len(events) == 1
    assert events[0]["event_type"] == "module.event"
    assert events[0]["data"]["k"] == "v"


def test_atomic_write_no_partial_lines(tmp_path) -> None:
    """Many rapid writes must produce a coherent JSONL file (no half-lines)."""
    log = Telemetry(log_path=str(tmp_path / "burst.jsonl"), also_stdout=False)
    for i in range(50):
        log.log_event("INFO", "burst", {"i": i})
    raw = (tmp_path / "burst.jsonl").read_text(encoding="utf-8")
    # Every non-empty line must round-trip through json.loads
    for line in raw.splitlines():
        if not line:
            continue
        json.loads(line)
