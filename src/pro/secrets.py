"""Secrets management: env-only, never persisted, with masking helpers."""

import os
import re
from typing import Iterable, Tuple


# Whitelist of well-known environment variable names that hold secrets.
ALLOWED_SECRET_KEYS: Tuple[str, ...] = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GOOGLE_API_KEY",
    "AZURE_OPENAI_API_KEY",
    "HUGGINGFACEHUB_API_TOKEN",
    "GITHUB_TOKEN",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "SLACK_BOT_TOKEN",
    "PRO_API_KEY",
)


# Generic key-name patterns that mark a dict key as secret-bearing.
_SECRET_KEY_RE = re.compile(
    r"(api[_-]?key|secret|token|password|passwd|credential|access[_-]?key|"
    r"private[_-]?key|bearer|auth(?:_?token)?|client[_-]?secret)",
    re.IGNORECASE,
)

_MASK = "***"


class SecretsError(RuntimeError):
    """Raised when a secret is requested but not present in the environment."""


def load(key: str) -> str:
    """Load a secret from the environment. Validates that the key is in the whitelist."""
    if key not in ALLOWED_SECRET_KEYS:
        raise SecretsError(
            f"Secret key {key!r} is not in ALLOWED_SECRET_KEYS; refusing to read it"
        )
    value = os.environ.get(key)
    if value is None or value == "":
        raise SecretsError(
            f"Secret {key!r} is not set in the environment; refusing to return a default"
        )
    return value


def mask(data: str) -> str:
    """Replace occurrences of any loaded secret with *** in the given string."""
    if not isinstance(data, str) or not data:
        return data
    masked = data
    # Sort by length (longest first) so a shorter secret that is a substring
    # of a longer one does not partially mask the longer secret.
    secrets = sorted(
        ((k, os.environ.get(k)) for k in ALLOWED_SECRET_KEYS),
        key=lambda kv: len(kv[1]) if kv[1] else 0,
        reverse=True,
    )
    for key, val in secrets:
        if not val:
            continue
        if val in masked:
            masked = masked.replace(val, _MASK)
    return masked


def _scrub(value):
    """Recursively walk a value, masking any dict key that looks secret-bearing."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if _SECRET_KEY_RE.search(str(k)):
                out[k] = _MASK
            else:
                out[k] = _scrub(v)
        return out
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_scrub(v) for v in value)
    if isinstance(value, str):
        return mask(value)
    return value


def scrub_dict(data: dict) -> dict:
    """Recursively mask any secret values in a dict before storage/logging."""
    if not isinstance(data, dict):
        raise TypeError(f"scrub_dict expected a dict, got {type(data).__name__}")
    return _scrub(data)
