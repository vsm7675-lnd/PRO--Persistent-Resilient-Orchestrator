"""ErrorClassifier: regex-based classification of runner stderr into retryable tags."""

import re

RETRYABLE = "RETRYABLE"
NON_RETRYABLE = "NON_RETRYABLE"
UNKNOWN = "UNKNOWN"


# Each entry: (compiled_regex, tag, confidence)
# Order matters — first match wins.
_PATTERNS = [
    # --- RETRYABLE ---------------------------------------------------------
    (re.compile(r"\b429\b"), RETRYABLE, 0.95),
    (re.compile(r"\brate[-_ ]?limit(?:ed)?\b", re.IGNORECASE), RETRYABLE, 0.95),
    (re.compile(r"\b503\b"), RETRYABLE, 0.95),
    (re.compile(r"\bservice\s+unavailable\b", re.IGNORECASE), RETRYABLE, 0.95),
    (re.compile(r"\btoo\s+many\s+requests\b", re.IGNORECASE), RETRYABLE, 0.9),
    (
        re.compile(r"\b(OOM|out\s+of\s+memory|killed\s+process|memory\s+error)\b", re.IGNORECASE),
        RETRYABLE,
        0.95,
    ),
    (re.compile(r"\b(timeout|timed?\s*out|deadline\s+exceeded)\b", re.IGNORECASE), RETRYABLE, 0.9),
    (re.compile(r"\bconnection\s+(reset|refused|aborted)\b", re.IGNORECASE), RETRYABLE, 0.9),
    (re.compile(r"\b5\d{2}\b"), RETRYABLE, 0.7),  # generic 5xx
    # --- NON_RETRYABLE -----------------------------------------------------
    (re.compile(r"\bSyntaxError\b"), NON_RETRYABLE, 0.99),
    (re.compile(r"\bValidationError\b"), NON_RETRYABLE, 0.99),
    (re.compile(r"\bpydantic.*ValidationError\b", re.DOTALL), NON_RETRYABLE, 0.99),
    (re.compile(r"\bAssertionError\b"), NON_RETRYABLE, 0.99),
    (re.compile(r"\bassertion\b", re.IGNORECASE), NON_RETRYABLE, 0.9),
    (re.compile(r"\b(IndentationError|TabError|NameError|ImportError)\b"), NON_RETRYABLE, 0.9),
]


# Exit codes that map to RETRYABLE without needing stderr text.
_RETRYABLE_EXIT_CODES = {124, 137, 143}  # timeout, OOM-kill, SIGTERM


class ErrorClassifier:
    """Classify a (stderr, exit_code) pair into a retryability tag + confidence."""

    def classify(self, stderr: str, exit_code: int) -> tuple[str, float]:
        """Return (tag, confidence) for the given stderr text and exit code."""
        # Exit-code shortcuts
        if exit_code in _RETRYABLE_EXIT_CODES:
            return RETRYABLE, 0.99
        # UNKNOWN / empty input → fail-safe NON_RETRYABLE
        if stderr is None or stderr == "" or stderr == "UNKNOWN":
            return NON_RETRYABLE, 0.5
        for pattern, tag, conf in _PATTERNS:
            if pattern.search(stderr):
                return tag, conf
        # Novel / unrecognized error → fail-safe NON_RETRYABLE
        return NON_RETRYABLE, 0.5

    def is_retryable(self, tag: str) -> bool:
        """Return True iff the tag indicates the error is worth retrying."""
        return tag == RETRYABLE
