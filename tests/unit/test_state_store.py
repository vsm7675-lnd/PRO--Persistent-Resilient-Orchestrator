"""Tests for the abstract StateStore interface contract (exercised via SQLite impl)."""

import pytest

from pro.database import SQLiteStateStore
from pro.state_store import StateStore


def test_state_store_is_abstract():
    """StateStore cannot be instantiated directly; it defines the interface."""
    with pytest.raises(TypeError):
        StateStore()  # type: ignore[abstract]


def test_sqlite_implements_state_store():
    """SQLiteStateStore is a concrete subclass of StateStore."""
    assert issubclass(SQLiteStateStore, StateStore)


def test_create_and_get_session(tmp_path):
    """create_session returns an id; get_session returns a plain dict with that id."""
    store = SQLiteStateStore(str(tmp_path / "s.db"))
    try:
        sid = store.create_session("input/manifest.md")
        assert isinstance(sid, str) and sid
        session = store.get_session(sid)
        assert isinstance(session, dict)
        assert session["id"] == sid
        assert session["status"] == "ACTIVE"
        assert session["manifest_path"] == "input/manifest.md"
    finally:
        store.close()


def test_list_runners_returns_plain_dicts(tmp_path):
    """list_runners returns plain dicts with expected keys for each runner."""
    store = SQLiteStateStore(str(tmp_path / "s.db"))
    try:
        sid = store.create_session("input/manifest.md")
        rid_a = store.add_runner(sid, index=0, status="PENDING")
        rid_b = store.add_runner(sid, index=1, status="EXECUTING")
        runners = store.list_runners(sid)
        assert isinstance(runners, list)
        assert len(runners) == 2
        ids = [r["id"] for r in runners]
        assert rid_a in ids and rid_b in ids
        for r in runners:
            assert isinstance(r, dict)
            assert {
                "id",
                "session_id",
                "index",
                "status",
                "token_usage",
                "pid",
                "started",
                "ended",
            } <= set(r.keys())
            assert r["session_id"] == sid
        # Ordered by index
        assert runners[0]["index"] == 0
        assert runners[1]["index"] == 1
    finally:
        store.close()
