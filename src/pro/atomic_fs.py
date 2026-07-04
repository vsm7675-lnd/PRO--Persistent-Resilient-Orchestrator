"""Atomic filesystem operations: tmp file + filelock + os.replace.

Two flavours of write:

  - atomic_write: replaces the whole file's content atomically under a
    per-file lock. Safe for many writers; never produces a torn file.
  - atomic_append: opens the file in append mode under the same lock, so
    concurrent appends from multiple processes are serialised and the bytes
    that one writer thinks it appended are not lost. Use this for log-style
    files (jsonl, partial.log).
"""

import os
import tempfile
from filelock import FileLock


def _lock_for(path: str) -> FileLock:
    """Return a singleton-per-path FileLock so reentrant acquisitions work.

    `is_singleton=True` makes filelock return the same lock object for
    the same path within a process, which lets the same thread
    re-acquire the lock from `safe_read` while the outer `atomic_write`
    already holds it. Without this, callers like `Manifest.update_status`
    that need read-modify-write under one logical lock would deadlock.
    """
    return FileLock(path + ".lock", is_singleton=True)


def atomic_write(filepath: str, content: str) -> None:
    """Write content to filepath atomically using tmp file + filelock + os.replace."""
    with _lock_for(filepath):
        dirpath = os.path.dirname(os.path.abspath(filepath)) or "."
        fd, tmp_path = tempfile.mkstemp(dir=dirpath, prefix=".tmp_", text=True)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(content)
            os.replace(tmp_path, filepath)
        except Exception:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise


def atomic_append(filepath: str, content: str) -> None:
    """Append content to filepath under a per-file lock.

    Unlike read-modify-write, this opens the destination in 'ab' mode so
    the kernel handles the actual append. The lock just serialises the
    writers; the bytes are never lost to a concurrent read-modify-write.
    """
    if not content:
        return
    with _lock_for(filepath):
        # Create the file if it does not exist (open(..., 'ab') does that).
        with open(filepath, "ab") as f:
            f.write(content.encode("utf-8"))


def safe_read(filepath: str) -> str:
    """Read filepath with shared filelock. Return content."""
    with _lock_for(filepath):
        with open(filepath, "r", encoding="utf-8") as f:
            return f.read()



