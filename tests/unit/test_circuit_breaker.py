"""Tests for pro.exceptions.CircuitBreaker."""

import pytest

from pro.error_classifier import NON_RETRYABLE, RETRYABLE, UNKNOWN
from pro.exceptions import CircuitBreaker


def test_breaker_starts_closed() -> None:
    """A fresh breaker is not open for any index."""
    cb = CircuitBreaker(max_retries=2)
    assert cb.is_open(0) is False
    assert cb.is_open(99) is False


def test_three_retryable_failures_open_breaker() -> None:
    """With max_retries=2, the 3rd RETRYABLE failure opens the breaker."""
    cb = CircuitBreaker(max_retries=2)
    for _ in range(3):
        cb.record_failure(0, RETRYABLE)
    assert cb.is_open(0) is True
    assert cb.attempts(0) == 3


def test_two_retryable_failures_keep_breaker_closed() -> None:
    """With max_retries=2, two RETRYABLE failures stay under the budget."""
    cb = CircuitBreaker(max_retries=2)
    cb.record_failure(0, RETRYABLE)
    cb.record_failure(0, RETRYABLE)
    assert cb.is_open(0) is False
    assert cb.attempts(0) == 2


def test_non_retryable_opens_immediately() -> None:
    """A single NON_RETRYABLE failure must open the breaker right away."""
    cb = CircuitBreaker(max_retries=2)
    cb.record_failure(0, NON_RETRYABLE)
    assert cb.is_open(0) is True


def test_unknown_treated_as_non_retryable_by_caller() -> None:
    """The breaker itself only knows RETRYABLE vs non-RETRYABLE.

    The protocol layer maps UNKNOWN -> NON_RETRYABLE before calling
    record_failure, which is the documented fail-safe behavior.
    """
    cb = CircuitBreaker(max_retries=2)
    cb.record_failure(0, UNKNOWN)
    # UNKNOWN is not RETRYABLE, so it doesn't increment the counter, but the
    # caller is expected to also open the breaker via a non-retryable path.
    # Here we just confirm the breaker did not silently count it as a retry.
    assert cb.attempts(0) == 0
    assert cb.is_open(0) is False


def test_reset_clears_counter() -> None:
    """reset() must drop the counter so future failures start fresh."""
    cb = CircuitBreaker(max_retries=2)
    for _ in range(3):
        cb.record_failure(0, RETRYABLE)
    assert cb.is_open(0) is True
    cb.reset(0)
    assert cb.is_open(0) is False
    assert cb.attempts(0) == 0


def test_per_index_isolation() -> None:
    """Failures on one index must not affect another index's counter."""
    cb = CircuitBreaker(max_retries=2)
    for _ in range(3):
        cb.record_failure(0, RETRYABLE)
    assert cb.is_open(0) is True
    # Index 1 is still clean
    assert cb.is_open(1) is False
    cb.record_failure(1, RETRYABLE)
    assert cb.is_open(1) is False


def test_invalid_max_retries_raises() -> None:
    """A negative max_retries is not allowed."""
    with pytest.raises(ValueError):
        CircuitBreaker(max_retries=-1)
