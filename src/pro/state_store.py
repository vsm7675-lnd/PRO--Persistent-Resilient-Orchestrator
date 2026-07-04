"""Abstract state store interface for sessions and runners."""

from abc import ABC, abstractmethod
from typing import Any


class StateStore(ABC):
    """Abstract interface for persisting session and runner state."""

    @abstractmethod
    def create_session(self, manifest_path: str) -> str:
        """Create a new session for the given manifest path and return its id."""

    @abstractmethod
    def update_runner(self, runner_id: str, **kwargs: Any) -> None:
        """Update fields on an existing runner. Secret-like values must be scrubbed."""

    @abstractmethod
    def get_session(self, session_id: str) -> dict:
        """Return a plain dict for the given session id."""

    @abstractmethod
    def list_runners(self, session_id: str) -> list:
        """Return a list of plain dicts describing runners for the session."""

    @abstractmethod
    def update_session(self, session_id: str, **kwargs: Any) -> None:
        """Update fields on an existing session."""
