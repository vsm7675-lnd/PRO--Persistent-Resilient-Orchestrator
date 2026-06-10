"""Manifest module: load and update a markdown+YAML manifest with a table of tasks."""

import base64
import re
from typing import Optional, Tuple

import yaml

from pro.atomic_fs import atomic_write, safe_read


VALID_STATUSES = {"PENDING", "EXECUTING", "COMPLETED"}


# Markdown-table separator: `| --- | :---: | ---: |` (with optional
# surrounding pipes, optional whitespace, optional colons for alignment).
# Patched to also match the plain `| --- | --- | ...` form used by
# `pro init` and most external editors.
_SEPARATOR_RE = re.compile(
    r"^\s*\|?\s*:?-{1,}:?\s*(\|\s*:?-{1,}:?\s*)+\|?\s*$"
)


def _maybe_encode(value: str) -> str:
    """Base64-encode a cell value if it contains characters that would break a markdown table."""
    if "\n" in value or "|" in value:
        return base64.b64encode(value.encode("utf-8")).decode("ascii")
    return value


def _maybe_decode(value: str) -> str:
    """Decode a base64-encoded cell value, falling back to the raw string on failure."""
    try:
        decoded = base64.b64decode(value, validate=True).decode("utf-8")
        return decoded
    except Exception:
        return value


class Manifest:
    """Represents a manifest.md file with YAML frontmatter and a markdown task table."""

    def __init__(self, path: str) -> None:
        """Load manifest.md from disk."""
        self.path = path
        self.frontmatter: dict = {}
        self.headers: list = []
        self.rows: list = []
        self._load()

    def _load(self) -> None:
        raw = safe_read(self.path)
        text = raw
        if text.startswith("---\n"):
            end = text.find("\n---\n", 4)
            if end != -1:
                fm_text = text[4:end]
                self.frontmatter = yaml.safe_load(fm_text) or {}
                text = text[end + 5 :]
        else:
            self.frontmatter = {}
        lines = [ln for ln in text.splitlines() if ln.strip()]
        if not lines:
            self.headers = []
            self.rows = []
            return
        header_line = lines[0]
        sep_line = lines[1] if len(lines) > 1 else ""
        if "|" not in header_line or not _SEPARATOR_RE.match(sep_line):
            self.headers = []
            self.rows = []
            return
        self.headers = [h.strip() for h in header_line.strip().strip("|").split("|")]
        self.rows = []
        for line in lines[2:]:
            if "|" not in line:
                continue
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            row = {}
            for i, h in enumerate(self.headers):
                val = cells[i] if i < len(cells) else ""
                if i >= 1:
                    val = _maybe_decode(val)
                row[h] = val
            self.rows.append(row)

    def _serialize(self) -> str:
        out = []
        if self.frontmatter:
            out.append("---")
            # default_flow_style=False: emit block-style YAML, which is
            # more diff-friendly. sort_keys=False: keep insertion order
            # (PyYAML >= 5.1 honours dict insertion order).
            out.append(
                yaml.safe_dump(
                    self.frontmatter,
                    sort_keys=False,
                    default_flow_style=False,
                    allow_unicode=True,
                ).rstrip()
            )
            out.append("---")
            out.append("")
        if not self.headers:
            return "\n".join(out) + ("\n" if out else "")
        out.append("| " + " | ".join(self.headers) + " |")
        out.append("| " + " | ".join(["---"] * len(self.headers)) + " |")
        for row in self.rows:
            cells = []
            for i, h in enumerate(self.headers):
                val = str(row.get(h, ""))
                if i >= 1:
                    val = _maybe_encode(val)
                cells.append(val)
            out.append("| " + " | ".join(cells) + " |")
        return "\n".join(out) + "\n"

    def update_status(self, index: int, status: str, runner: str, verification: str) -> None:
        """Update the status/runner/verification columns of a row and persist atomically.

        Concurrency: under the per-file filelock we re-read the manifest
        from disk and merge our single-row change. This prevents the
        classic "two processes both think they have the latest copy"
        corruption that a pure in-memory update would allow.
        """
        if status not in VALID_STATUSES:
            raise ValueError(
                f"Invalid status: {status!r}. Must be one of {sorted(VALID_STATUSES)}"
            )
        if index < 0 or index >= len(self.rows):
            raise IndexError(f"Row index {index} out of range (0..{len(self.rows) - 1})")
        # Mutate our in-memory copy so the caller's view is consistent.
        row = self.rows[index]
        row["STATUS"] = status
        row["RUNNER"] = runner
        row["VERIFICATION"] = verification
        # Reload-then-write under ONE lock acquisition. We can't use
        # atomic_write here because it would re-acquire the same
        # per-file lock and the filelock library is non-reentrant by
        # default. So we drive the write directly: take the lock, read
        # the current file, merge, write the tmp + replace.
        import os
        import tempfile
        from pro.atomic_fs import _lock_for
        with _lock_for(self.path):

            fresh = Manifest(self.path)
            if index >= len(fresh.rows):
                raise IndexError(
                    f"Row index {index} disappeared after reload "
                    f"(had {len(self.rows)} rows, now {len(fresh.rows)})"
                )
            fresh.rows[index]["STATUS"] = status
            fresh.rows[index]["RUNNER"] = runner
            fresh.rows[index]["VERIFICATION"] = verification
            payload = fresh._serialize()
            dirpath = os.path.dirname(os.path.abspath(self.path))
            fd, tmp_path = tempfile.mkstemp(dir=dirpath, prefix=".tmp_", text=True)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(payload)
                os.replace(tmp_path, self.path)
            except Exception:
                if os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
                raise
        # Update our own view to match what was written.
        self.rows = fresh.rows


    def get_next_pending(self) -> Optional[Tuple[int, str]]:
        """Return (index, task description) of the first row whose STATUS is PENDING, else None."""
        for i, row in enumerate(self.rows):
            if row.get("STATUS") == "PENDING":
                desc = row.get("DESCRIPTION") or row.get("TASK") or ""
                return (i, desc)
        return None

    def get_by_index(self, index: int) -> dict:
        """Return the row at index as a dict."""
        if index < 0 or index >= len(self.rows):
            raise IndexError(f"Row index {index} out of range (0..{len(self.rows) - 1})")
        return dict(self.rows[index])

    def to_string(self) -> str:
        """Return the full serialized manifest string."""
        return self._serialize()
