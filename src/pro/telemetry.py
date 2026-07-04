"""Structured JSONL telemetry: one JSON object per line, with a stdout summary."""

import json
import logging
import os
import sys
import threading
from typing import Any, Dict, Optional

from pro.atomic_fs import atomic_append
from pro.secrets import scrub_dict


_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
_LEVEL_RANK = {name: idx for idx, name in enumerate(_LEVELS)}


_DEFAULT_LOG_DIR = ".pro"
_DEFAULT_LOG_NAME = "session.jsonl"


class Telemetry:
    """Emit structured telemetry events to .pro/logs/session.jsonl (one JSON per line)."""

    def __init__(
        self,
        log_path: Optional[str] = None,
        min_level: str = "DEBUG",
        also_stdout: bool = True,
    ) -> None:
        """Configure the telemetry sink. Defaults to .pro/logs/session.jsonl."""
        if min_level not in _LEVEL_RANK:
            raise ValueError(
                f"min_level must be one of {_LEVELS}; got {min_level!r}"
            )
        self.min_level = min_level
        self.min_level_rank = _LEVEL_RANK[min_level]
        self.also_stdout = also_stdout
        if log_path is None:
            log_path = os.path.join(_DEFAULT_LOG_DIR, "logs", _DEFAULT_LOG_NAME)
        self.log_path = log_path
        os.makedirs(os.path.dirname(os.path.abspath(log_path)) or ".", exist_ok=True)
        self._logger = logging.getLogger("pro.telemetry")
        self._logger.setLevel(logging.DEBUG)

    # ------------------------------------------------------------------ helpers

    def _should_emit(self, level: str) -> bool:
        if level not in _LEVEL_RANK:
            return True  # unknown level: pass through, don't drop silently
        return _LEVEL_RANK[level] >= self.min_level_rank

    def _format_line(
        self, level: str, event_type: str, data: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Build the structured event payload."""
        return {
            "level": level,
            "event_type": event_type,
            "data": data,
        }

    def _append_jsonl(self, payload: Dict[str, Any]) -> None:
        """Append one JSON object to the log file as a single line.

        Uses `atomic_append` (kernel-level append under a per-file lock)
        so concurrent emitters do not lose events. (P0-2.)
        """
        line = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        atomic_append(self.log_path, line + "\n")

    # ------------------------------------------------------------------ public

    def log_event(
        self, level: str, event_type: str, data: Optional[Dict[str, Any]] = None
    ) -> None:
        """Emit a structured event. Filters by min_level; writes to JSONL and stdout."""
        if not self._should_emit(level):
            return
        data = data or {}
        payload = self._format_line(level, event_type, data)
        self._append_jsonl(payload)
        if self.also_stdout:
            summary = f"[{level}] {event_type}"
            if data:
                key_bits = ", ".join(f"{k}={data[k]!r}" for k in list(data.keys())[:3])
                if key_bits:
                    summary = f"{summary} ({key_bits})"
            print(summary, file=sys.stdout)
        # Mirror to stdlib logging for any configured handlers.
        # Scrub secrets first so configured handlers never leak keys.
        std_level = {
            "DEBUG": logging.DEBUG,
            "INFO": logging.INFO,
            "WARNING": logging.WARNING,
            "ERROR": logging.ERROR,
            "CRITICAL": logging.CRITICAL,
        }.get(level, logging.INFO)
        clean_data = scrub_dict(dict(data))
        self._logger.log(
            std_level, "%s %s", event_type, json.dumps(clean_data, sort_keys=True)
        )


# Module-level default instance, for callers that don't want to wire one up.
_default: Optional[Telemetry] = None
_default_lock = threading.Lock()


def get_default() -> Telemetry:
    """Return (or lazily create) the module-level default Telemetry instance."""
    global _default
    with _default_lock:
        if _default is None:
            _default = Telemetry()
        return _default


def log_event(level: str, event_type: str, data: Optional[Dict[str, Any]] = None) -> None:
    """Convenience wrapper: emit on the default Telemetry instance."""
    get_default().log_event(level, event_type, data)
