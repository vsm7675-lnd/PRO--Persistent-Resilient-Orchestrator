"""TokenClamp: pre-flight + streaming + post-call token accounting."""

import os
from typing import Dict, Optional

import tiktoken

from pro.atomic_fs import atomic_append


ESTIMATE = "ESTIMATE"
STREAM = "STREAM"
HARD = "HARD"


class TokenBudgetExceeded(RuntimeError):
    """Raised when usage crosses the HARD threshold or drifts too far."""

    def __init__(self, used: int, limit: int, reason: str = "hard limit") -> None:
        super().__init__(
            f"Token budget exceeded: used {used} of {reason} {limit}"
        )
        self.used = used
        self.limit = limit
        self.reason = reason


def _get_encoder(encoding_name: str = "cl100k_base") -> "tiktoken.Encoding":
    """Resolve a tiktoken encoder, falling back gracefully if the cache is offline."""
    try:
        return tiktoken.get_encoding(encoding_name)
    except Exception:
        return tiktoken.get_encoding("cl100k_base")


# Cap on the in-memory stream buffer. If we accumulate more than this many
# chars without being able to count (e.g. because the encoder raises), we
# drop the buffer rather than OOM the process. (See P0-8.)
_MAX_BUFFER_CHARS = 1_048_576  # 1 MiB


class TokenClamp:
    """Three-tier token budget guard: estimate, stream, hard kill."""

    def __init__(
        self,
        budget: int,
        thresholds: Optional[Dict[str, float]] = None,
        output_dir: str = "output",
        encoding_name: str = "cl100k_base",
        # How far the post-call audit may differ from our running counter
        # before we raise. 0.0 = strict; 0.5 = allow ±50% drift.
        audit_drift_tolerance: float = 0.5,
        # Inject a pre-built encoder (for tests / alternative tokenizers).
        encoder=None,
    ) -> None:
        """Initialize a clamp with a total budget and per-tier thresholds."""
        if budget <= 0:
            raise ValueError("budget must be a positive integer")
        self.budget = int(budget)
        t = thresholds or {}
        self.warn_pct = float(t.get("estimate_warn", 0.80))
        self.stream_buffer_pct = float(t.get("stream_buffer", 0.80))
        self.hard_pct = float(t.get("hard", 0.95))
        if not 0.0 < self.warn_pct <= 1.0:
            raise ValueError("estimate_warn threshold must be in (0, 1]")
        if not self.warn_pct < self.hard_pct <= 1.0:
            raise ValueError("hard threshold must be in (warn_pct, 1]")
        if not 0.0 <= audit_drift_tolerance <= 5.0:
            raise ValueError("audit_drift_tolerance must be in [0, 5]")
        self.audit_drift_tolerance = float(audit_drift_tolerance)
        self.output_dir = output_dir
        os.makedirs(self.output_dir, exist_ok=True)
        self.partial_log_path = os.path.join(self.output_dir, "partial.log")
        # If an encoder is injected, use it directly. Otherwise resolve
        # the default one (which may itself have been monkey-patched).
        self._encoder = encoder if encoder is not None else _get_encoder(encoding_name)
        self._used = 0
        self._stream_buffer: str = ""
        self._tier: str = ESTIMATE
        # Flush threshold in characters derived from stream_buffer_pct.
        self._buffer_flush_chars = max(1, int(self.budget * self.stream_buffer_pct))


    @property
    def used(self) -> int:
        return self._used

    @property
    def hard_limit(self) -> int:
        return int(self.budget * self.hard_pct)

    def _count(self, text: str) -> int:
        if not text:
            return 0
        return len(self._encoder.encode(text))

    def estimate(self, text: str) -> int:
        """Pre-flight token count for text. Returns the count, sets tier to ESTIMATE."""
        n = self._count(text)
        # estimate is authoritative for upper bound; take the max so a
        # subsequent smaller estimate doesn't lower the running counter.
        self._used = max(self._used, n)
        self._tier = ESTIMATE
        if self._used >= int(self.budget * self.hard_pct):
            raise TokenBudgetExceeded(self._used, self.hard_limit, reason="hard limit")
        return self._used

    def stream_chunk(self, chunk: str) -> None:
        """Incrementally count streamed tokens; flush buffered partial to /output/partial.log.

        The buffer is bounded to `_MAX_BUFFER_CHARS` so an encoder failure
        mid-stream cannot OOM the process. Any exception during counting
        flushes and clears the buffer before re-raising.
        """
        if not chunk:
            return
        self._tier = STREAM
        # Guard against an unbounded buffer (P0-8).
        if len(chunk) > _MAX_BUFFER_CHARS:
            # A single huge chunk would overflow the buffer even after
            # dropping; truncate it to the max allowed size.
            chunk = chunk[-_MAX_BUFFER_CHARS:]
        if len(self._stream_buffer) + len(chunk) > _MAX_BUFFER_CHARS:
            self._stream_buffer = ""  # drop, don't grow
        self._stream_buffer += chunk
        # Flush when the buffer reaches the configured threshold.
        if len(self._stream_buffer) >= self._buffer_flush_chars:
            self._flush_buffer()
        try:
            n = self._count(chunk)
        except Exception:
            # Encoding failure: drop the buffer (the partial was either
            # already flushed or it was junk). Re-raise so the caller
            # sees the encoder problem.
            self._stream_buffer = ""
            raise
        self._used += n
        if self._used >= self.hard_limit:
            # Make sure the partial is on disk for forensics
            self._flush_buffer()
            raise TokenBudgetExceeded(self._used, self.hard_limit, reason="hard limit")

    def _flush_buffer(self) -> None:
        if not self._stream_buffer:
            return
        # atomic_append: concurrent writers will serialise on the per-file
        # lock, and the kernel will actually append the bytes — no
        # read-modify-write window. (P0-1.)
        atomic_append(self.partial_log_path, self._stream_buffer)
        self._stream_buffer = ""

    def audit(self, actual_usage: int) -> None:
        """Post-call verification. Raises if actual usage exceeds the hard limit,
        or if the caller's reported actual usage differs suspiciously from
        the running counter.
        """
        self._tier = HARD
        actual = int(actual_usage)
        if actual < 0:
            raise ValueError("actual_usage must be non-negative")
        if actual > self.budget:
            raise TokenBudgetExceeded(actual, self.budget)
        if actual >= self.hard_limit:
            raise TokenBudgetExceeded(actual, self.hard_limit)
        # Drift check: the caller's reported number should be roughly
        # consistent with our running counter. If it differs by more than
        # `audit_drift_tolerance` we raise so the caller can investigate.
        if self._used > 0 and self.audit_drift_tolerance > 0.0:
            low = self._used * (1.0 - self.audit_drift_tolerance)
            high = self._used * (1.0 + self.audit_drift_tolerance)
            if not (low <= actual <= high):
                raise TokenBudgetExceeded(
                    actual,
                    int(high),
                    reason="audit drift",
                )
        self._used = actual
