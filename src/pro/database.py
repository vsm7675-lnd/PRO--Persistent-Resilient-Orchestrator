"""SQLite implementation of the StateStore interface with secret scrubbing."""

import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from typing import Any, List, Optional

from pro.state_store import StateStore


# Match secret-named keys but ONLY when the name IS the secret (i.e. the
# entire name, not a prefix). This avoids scrubbing innocent keys like
# `token_usage`, `passwordless`, `my_secret_sauce` where the secret word
# is part of a legitimate column name.
_SECRET_KEY_RE = re.compile(
    r"^(api[_-]?key|secret|token|password|passwd|credential|access[_-]?key|"
    r"private[_-]?key|bearer|auth(?:_?token)?|client[_-]?secret)$",
    re.IGNORECASE,
)
# Use the same mask value as secrets.py for consistency.
_MASK = "***"



# Public columns on the `runner` table. The keys here are the *logical*
# names callers may pass; the values are the actual SQLite column names.
# (Trailing underscore on `index_` exists because `INDEX` is a reserved
# word in SQL.)
_RUNNER_COLUMN_MAP = {
    "status": "status",
    "index": "index_",
    "index_": "index_",
    "token_usage": "token_usage",
    "pid": "pid",
    "container_id": "container_id",
    "started": "started",
    "ended": "ended",
}


def _scrub(value: Any) -> Any:
    """Recursively mask any dict KEY (and its value) that looks like a secret."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if _SECRET_KEY_RE.match(str(k)):
                out[k] = _MASK
            else:
                out[k] = _scrub(v)
        return out
    if isinstance(value, (list, tuple)):
        return [_scrub(v) for v in value]
    return value



def _scrub_kwargs(kwargs: dict) -> dict:
    """Mask any kwargs whose key IS a secret (whole-name match). Values are also scrubbed."""
    out = {}
    for k, v in kwargs.items():
        if _SECRET_KEY_RE.match(str(k)):
            out[k] = _MASK
        else:
            out[k] = _scrub(v)
    return out



class SQLiteStateStore(StateStore):
    """SQLite-backed implementation of StateStore with WAL + secret scrubbing."""

    # Public so callers can introspect / extend.
    runner_column_map = _RUNNER_COLUMN_MAP

    def __init__(self, db_path: str) -> None:
        """Open (or create) the SQLite database and apply the required PRAGMAs."""
        self.db_path = db_path
        os.makedirs(os.path.dirname(os.path.abspath(db_path)) or ".", exist_ok=True)
        # Use explicit transactions (DEFERRED) so callers can batch writes.
        # Previously isolation_level=None caused an implicit COMMIT per execute(),
        # which is wasteful and prevents atomic multi-statement batches.
        self._conn = sqlite3.connect(db_path, isolation_level="DEFERRED", check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        # Enforce FK constraints (so a runner with a bogus session_id fails).
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._create_tables()
        self._migrate()
        self._closed = False

    def _create_tables(self) -> None:
        cur = self._conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS session (
                id TEXT PRIMARY KEY,
                created REAL NOT NULL,
                status TEXT NOT NULL,
                manifest_path TEXT NOT NULL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS runner (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                index_ INTEGER NOT NULL,
                status TEXT NOT NULL,
                token_usage INTEGER NOT NULL DEFAULT 0,
                pid INTEGER,
                container_id TEXT,
                started REAL,
                ended REAL,
                FOREIGN KEY (session_id) REFERENCES session(id)
            )
            """
        )
        self._conn.commit()

    def _migrate(self) -> None:
        """Add columns that were introduced after the initial schema."""
        cur = self._conn.execute("PRAGMA table_info(runner)")
        columns = {row[1] for row in cur.fetchall()}
        if "container_id" not in columns:
            self._conn.execute("ALTER TABLE runner ADD COLUMN container_id TEXT")
            self._conn.commit()

    def create_session(self, manifest_path: str) -> str:
        """Create a new session row and return its id."""
        sid = uuid.uuid4().hex
        scrubbed = _scrub(manifest_path)
        self._conn.execute(
            "INSERT INTO session (id, created, status, manifest_path) VALUES (?, ?, ?, ?)",
            (sid, time.time(), "ACTIVE", scrubbed),
        )
        return sid

    def update_runner(self, runner_id: str, **kwargs) -> None:
        """Update a runner row; secret-like kwargs are scrubbed before persistence.

        Raises ValueError if any NON-secret kwarg is not a known column.
        Previously unknown columns were silently dropped, which caused
        production data loss. Secret-named kwargs are scrubbed and dropped
        silently (the whole point of `api_key=` is to NOT store the key).
        """
        if not kwargs:
            return
        # First: split kwargs into (secret, non_secret). Secrets are
        # scrubbed and dropped; non-secrets are validated against the
        # known column map.
        secret_kwargs = {k: v for k, v in kwargs.items() if _SECRET_KEY_RE.match(str(k))}
        non_secret_kwargs = {
            k: v for k, v in kwargs.items() if not _SECRET_KEY_RE.match(str(k))
        }
        # Recursively scrub values of the non-secret kwargs too (e.g. a
        # dict payload that happens to contain a token).
        clean_non_secret = _scrub(non_secret_kwargs)
        columns: List[str] = []
        values: List[Any] = []
        for k, v in clean_non_secret.items():
            col = _RUNNER_COLUMN_MAP.get(k) or _RUNNER_COLUMN_MAP.get(k.lower())
            if col is None:
                raise ValueError(
                    f"unknown runner column {k!r}; "
                    f"valid columns: {sorted(set(_RUNNER_COLUMN_MAP.keys()))}"
                )
            columns.append(col)
            values.append(v)
        if not columns:
            return
        set_clause = ", ".join(f"{c} = ?" for c in columns)
        values.append(runner_id)
        self._conn.execute(
            f"UPDATE runner SET {set_clause} WHERE id = ?",
            values,
        )

    def update_session(self, session_id: str, **kwargs) -> None:
        """Update a session row; secret-like kwargs are scrubbed.

        Only the 'status' column is currently mutable.
        """
        if not kwargs:
            return
        clean = _scrub(kwargs)
        allowed = {"status": "status"}
        columns: List[str] = []
        values: List[Any] = []
        for k, v in clean.items():
            col = allowed.get(k)
            if col is None:
                raise ValueError(f"unknown session column {k!r}; valid: {sorted(allowed.keys())}")
            columns.append(col)
            values.append(v)
        if not columns:
            return
        set_clause = ", ".join(f"{c} = ?" for c in columns)
        values.append(session_id)
        self._conn.execute(
            f"UPDATE session SET {set_clause} WHERE id = ?",
            values,
        )

    def get_session(self, session_id: str) -> dict:
        """Return a plain dict for the given session id."""
        cur = self._conn.execute(
            "SELECT id, created, status, manifest_path FROM session WHERE id = ?",
            (session_id,),
        )
        row = cur.fetchone()
        if row is None:
            return {}
        return {
            "id": row["id"],
            "created": row["created"],
            "status": row["status"],
            "manifest_path": row["manifest_path"],
        }

    def list_runners(self, session_id: str) -> list:
        """Return a list of plain dicts for runners of the given session."""
        cur = self._conn.execute(
            "SELECT id, session_id, index_, status, token_usage, pid, container_id, started, ended "
            "FROM runner WHERE session_id = ? ORDER BY index_ ASC",
            (session_id,),
        )
        result = []
        for row in cur.fetchall():
            result.append(
                {
                    "id": row["id"],
                    "session_id": row["session_id"],
                    "index": row["index_"],
                    "status": row["status"],
                    "token_usage": row["token_usage"],
                    "pid": row["pid"],
                    "container_id": row["container_id"],
                    "started": row["started"],
                    "ended": row["ended"],
                }
            )
        return result

    # Internal helper used by tests + callers that need to add a runner row.
    def add_runner(
        self,
        session_id: str,
        index: int,
        status: str = "PENDING",
        token_usage: int = 0,
        pid: Optional[int] = None,
        container_id: Optional[str] = None,
        started: Optional[float] = None,
        ended: Optional[float] = None,
    ) -> str:
        """Insert a new runner row and return its id."""
        rid = uuid.uuid4().hex
        self._conn.execute(
            "INSERT INTO runner (id, session_id, index_, status, token_usage, pid, container_id, started, ended) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (rid, session_id, index, status, token_usage, pid, container_id, started, ended),
        )
        return rid

    def commit(self) -> None:
        """Explicitly commit the current transaction."""
        self._conn.commit()

    @contextmanager
    def transaction(self):
        """Context manager for batching multiple writes in one transaction.

        Usage:
            with store.transaction():
                store.add_runner(...)
                store.update_runner(...)
        """
        self._conn.execute("BEGIN")
        try:
            yield
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    def close(self) -> None:
        """Close the underlying SQLite connection.

        Any uncommitted writes are committed before closing so that
        context-manager usage does not silently drop data.
        """
        if self._closed:
            return
        self._closed = True
        try:
            self._conn.commit()
        except Exception:
            pass
        try:
            self._conn.close()
        except Exception:
            pass

    # Context-manager support so callers don't leak file descriptors.
    def __enter__(self) -> "SQLiteStateStore":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is None:
            try:
                self._conn.commit()
            except Exception:
                pass
        else:
            try:
                self._conn.rollback()
            except Exception:
                pass
        self.close()
