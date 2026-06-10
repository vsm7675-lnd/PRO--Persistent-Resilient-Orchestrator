"""Tests for pro.error_classifier."""

import pytest

from pro.error_classifier import (
    NON_RETRYABLE,
    RETRYABLE,
    ErrorClassifier,
)


@pytest.fixture
def clf() -> ErrorClassifier:
    return ErrorClassifier()


# --- RETRYABLE mappings ----------------------------------------------------


def test_429_is_retryable(clf: ErrorClassifier) -> None:
    tag, conf = clf.classify("HTTP 429 too many requests", exit_code=0)
    assert tag == RETRYABLE
    assert 0.0 < conf <= 1.0
    assert clf.is_retryable(tag) is True


def test_503_is_retryable(clf: ErrorClassifier) -> None:
    tag, conf = clf.classify("upstream returned 503", exit_code=0)
    assert tag == RETRYABLE
    assert clf.is_retryable(tag) is True


def test_oom_is_retryable(clf: ErrorClassifier) -> None:
    tag, _ = clf.classify("process killed: out of memory (OOM)", exit_code=137)
    assert tag == RETRYABLE
    assert clf.is_retryable(tag) is True


def test_timeout_is_retryable(clf: ErrorClassifier) -> None:
    tag, _ = clf.classify("ERROR: request timed out after 30s", exit_code=124)
    assert tag == RETRYABLE
    assert clf.is_retryable(tag) is True


def test_deadline_exceeded_is_retryable(clf: ErrorClassifier) -> None:
    tag, _ = clf.classify("rpc error: deadline exceeded", exit_code=0)
    assert tag == RETRYABLE


# --- NON_RETRYABLE mappings ------------------------------------------------


def test_syntax_error_is_non_retryable(clf: ErrorClassifier) -> None:
    tag, _ = clf.classify("SyntaxError: invalid syntax at line 12", exit_code=1)
    assert tag == NON_RETRYABLE
    assert clf.is_retryable(tag) is False


def test_validation_error_is_non_retryable(clf: ErrorClassifier) -> None:
    tag, _ = clf.classify("pydantic.ValidationError: 2 validation errors", exit_code=1)
    assert tag == NON_RETRYABLE


def test_assertion_is_non_retryable(clf: ErrorClassifier) -> None:
    tag, _ = clf.classify("AssertionError: expected 1 == 2", exit_code=1)
    assert tag == NON_RETRYABLE
    tag2, _ = clf.classify("self.assertEqual(x, y) failed", exit_code=1)
    assert tag2 == NON_RETRYABLE


def test_import_error_is_non_retryable(clf: ErrorClassifier) -> None:
    tag, _ = clf.classify("ModuleNotFoundError: No module named 'foo'", exit_code=1)
    assert tag == NON_RETRYABLE


# --- Fail-safe behavior ----------------------------------------------------


def test_unknown_string_is_non_retryable(clf: ErrorClassifier) -> None:
    tag, conf = clf.classify("UNKNOWN", exit_code=1)
    assert tag == NON_RETRYABLE
    assert clf.is_retryable(tag) is False
    assert 0.0 < conf <= 1.0


def test_empty_stderr_is_non_retryable(clf: ErrorClassifier) -> None:
    tag, _ = clf.classify("", exit_code=1)
    assert tag == NON_RETRYABLE


def test_novel_error_defaults_non_retryable(clf: ErrorClassifier) -> None:
    """A stderr that matches nothing must default to NON_RETRYABLE (fail-safe)."""
    tag, _ = clf.classify("ZzzQqxXyY: this string matches nothing", exit_code=42)
    assert tag == NON_RETRYABLE
    assert clf.is_retryable(tag) is False


def test_is_retryable_helper(clf: ErrorClassifier) -> None:
    assert clf.is_retryable(RETRYABLE) is True
    assert clf.is_retryable(NON_RETRYABLE) is False
    assert clf.is_retryable("SOMETHING_ELSE") is False
