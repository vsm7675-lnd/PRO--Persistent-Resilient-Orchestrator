"""Tests for pro.token_clamp. Uses an injected fake encoder — no real tiktoken."""

import os

import pytest


# --- fake encoder (no tiktoken import) -----------------------------------


class _FakeEncoder:
    """Minimal stand-in for `tiktoken.Encoding` that we inject into TokenClamp."""

    def __init__(self, chars_per_token: int = 4) -> None:
        self._cpt = chars_per_token

    def encode(self, text: str) -> list:
        if not text:
            return []
        # Round up so a single char still counts as 1 token.
        n = (len(text) + self._cpt - 1) // self._cpt
        return [0] * n


def _make_clamp(tmp_path, *, cpt: int = 4, **kwargs):
    """Construct a TokenClamp with an injected fake encoder."""
    from pro.token_clamp import TokenClamp

    return TokenClamp(
        budget=kwargs.pop("budget", 1000),
        output_dir=str(tmp_path),
        encoder=_FakeEncoder(chars_per_token=cpt),
        **kwargs,
    )


# --- tests ------------------------------------------------------------------


def test_estimate_under_budget(tmp_path):
    """estimate() should return a count when usage is well under the hard limit."""
    clamp = _make_clamp(tmp_path, cpt=4, budget=1000)
    n = clamp.estimate("hello world")  # 11 chars -> 3 tokens at cpt=4
    assert n == 3
    assert clamp.used == 3


def test_estimate_over_budget_raises(tmp_path):
    """estimate() should raise TokenBudgetExceeded when it crosses the hard threshold."""
    from pro.token_clamp import TokenBudgetExceeded

    clamp = _make_clamp(tmp_path, cpt=1, budget=100)
    # hard_pct default 0.95 -> 95 tokens triggers hard kill
    with pytest.raises(TokenBudgetExceeded):
        clamp.estimate("x" * 200)


def test_stream_accumulation(tmp_path):
    """stream_chunk() should accumulate usage across many calls."""
    clamp = _make_clamp(tmp_path, cpt=1, budget=1000)
    for _ in range(10):
        clamp.stream_chunk("abcd")  # 4 tokens each
    assert clamp.used == 40


def test_partial_log_written_mid_stream(tmp_path):
    """Once a stream buffer fills, output/partial.log should be written and grow."""
    clamp = _make_clamp(tmp_path, cpt=1000, budget=1000)  # 0 tokens per chunk
    # The buffer flushes when it reaches 512 chars.
    clamp.stream_chunk("a" * 1024)
    partial_path = os.path.join(str(tmp_path), "partial.log")
    assert os.path.exists(partial_path)
    with open(partial_path, "r", encoding="utf-8") as f:
        contents = f.read()
    assert len(contents) >= 512
    # And a second large chunk appends, doesn't truncate.
    clamp.stream_chunk("b" * 1024)
    with open(partial_path, "r", encoding="utf-8") as f:
        contents2 = f.read()
    assert len(contents2) > len(contents)


def test_hard_exception_at_95_percent(tmp_path):
    """Crossing the 95% hard threshold during streaming must raise."""
    from pro.token_clamp import TokenBudgetExceeded

    clamp = _make_clamp(tmp_path, cpt=1, budget=100)
    # 94 tokens — under threshold
    clamp.stream_chunk("x" * 94)
    assert clamp.used == 94
    # Crossing 95 must raise
    with pytest.raises(TokenBudgetExceeded):
        clamp.stream_chunk("x" * 2)


def test_audit_with_actual_usage(tmp_path):
    """audit() should accept a measured post-call usage and reject overruns.

    Uses `audit_drift_tolerance=0` so we test only the hard-limit semantics
    (drift is exercised in a separate test).
    """
    from pro.token_clamp import TokenBudgetExceeded, TokenClamp

    enc = _FakeEncoder(chars_per_token=1)
    clamp = TokenClamp(
        budget=100, output_dir=str(tmp_path), audit_drift_tolerance=0.0, encoder=enc
    )
    clamp.audit(50)
    assert clamp.used == 50
    with pytest.raises(TokenBudgetExceeded):
        clamp.audit(95)  # exactly at hard threshold
    clamp2 = TokenClamp(
        budget=100, output_dir=str(tmp_path), audit_drift_tolerance=0.0, encoder=enc
    )
    with pytest.raises(TokenBudgetExceeded):
        clamp2.audit(150)
    clamp3 = TokenClamp(
        budget=100, output_dir=str(tmp_path), audit_drift_tolerance=0.0, encoder=enc
    )
    with pytest.raises(ValueError):
        clamp3.audit(-1)


def test_audit_drift_detection(tmp_path):
    """When audit()'s reported usage drifts far from the running counter, raise."""
    from pro.token_clamp import TokenBudgetExceeded, TokenClamp

    enc = _FakeEncoder(chars_per_token=1)
    clamp = TokenClamp(
        budget=1000,
        output_dir=str(tmp_path),
        audit_drift_tolerance=0.5,  # ±50% allowed
        encoder=enc,
    )
    # Run a stream so used = 100
    clamp.stream_chunk("x" * 100)
    assert clamp.used == 100
    clamp.audit(100)  # within tolerance
    # 250 = 150% over used — clearly outside ±50%
    with pytest.raises(TokenBudgetExceeded):
        clamp.audit(250)
    # 25 = 75% under used — clearly outside ±50%
    with pytest.raises(TokenBudgetExceeded):
        clamp.audit(25)



def test_audit_drift_tolerance_zero_disables_check(tmp_path):
    """With tolerance=0 the drift check is fully permissive (still catches overruns)."""
    from pro.token_clamp import TokenClamp

    enc = _FakeEncoder(chars_per_token=1)
    clamp = TokenClamp(
        budget=1000, output_dir=str(tmp_path), audit_drift_tolerance=0.0, encoder=enc
    )
    clamp.stream_chunk("x" * 100)
    # Far-apart audit value is still accepted.
    clamp.audit(900)
    assert clamp.used == 900


def test_estimate_warn_at_80_percent_does_not_raise(tmp_path):
    """Crossing 80% during estimate is just a warning, not a kill."""
    clamp = _make_clamp(tmp_path, cpt=1, budget=100)
    # 82 tokens: above warn (80) but below hard (95)
    n = clamp.estimate("x" * 82)
    assert n == 82
    assert clamp.used == 82
