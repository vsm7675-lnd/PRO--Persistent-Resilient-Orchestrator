"""Read-only Blueprint loaded from a system_blueprint.md with YAML frontmatter."""

from typing import List, Dict

import yaml

from pro.atomic_fs import safe_read


class Blueprint:
    """Read-only view of a system_blueprint.md YAML frontmatter document."""

    def __init__(self, path: str) -> None:
        """Load system_blueprint.md from disk and validate required fields."""
        self.path = path
        raw = safe_read(path)
        # Normalise CRLF → LF so frontmatter delimiters work on Windows.
        text = raw.replace("\r\n", "\n")
        if not text.startswith("---\n"):
            raise ValueError(f"Blueprint file {path!r} is missing YAML frontmatter")
        end = text.find("\n---\n", 4)
        if end == -1:
            raise ValueError(f"Blueprint file {path!r} has unterminated YAML frontmatter")
        fm_text = text[4:end]
        data = yaml.safe_load(fm_text)
        if not isinstance(data, dict):
            raise ValueError(f"Blueprint file {path!r} frontmatter is not a mapping")
        for field in ("version", "project", "checkpoint_policy"):
            if field not in data:
                raise ValueError(
                    f"Blueprint file {path!r} is missing required field {field!r}"
                )
        cp = data.get("checkpoint_policy")
        if not isinstance(cp, dict) or "mode" not in cp:
            raise ValueError(
                f"Blueprint file {path!r} is missing required field "
                f"'checkpoint_policy.mode'"
            )
        self._data = data

    def objective(self) -> str:
        """Return the project objective string."""
        return str(self._data.get("objective", ""))

    def boundaries(self) -> List[str]:
        """Return the project boundaries as a list of strings."""
        b = self._data.get("boundaries", [])
        if b is None:
            return []
        return [str(x) for x in b]

    def exception_protocol(self) -> Dict:
        """Return the exception protocol mapping (may be empty)."""
        ep = self._data.get("exception_protocol", {})
        if ep is None:
            return {}
        return dict(ep)

    def checkpoint_policy(self) -> Dict:
        """Return the checkpoint policy mapping."""
        return dict(self._data.get("checkpoint_policy", {}))

    def _read_only(self) -> None:
        raise RuntimeError(
            f"Blueprint at {self.path!r} is read-only; write operations are not permitted"
        )

    def save(self) -> None:
        """Write method stub — not permitted on a read-only Blueprint."""
        self._read_only()

    def write(self) -> None:
        """Write method stub — not permitted on a read-only Blueprint."""
        self._read_only()
