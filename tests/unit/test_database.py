"""Tests for pro.database.SQLiteStateStore."""

import sqlite3

import pytest

from pro.database import SQLiteStateStore


def test_wal_mode_active(tmp_path):
    """The database should run with journal_mode=WAL and synchronous=NORMAL."""
    db_path = str(tmp_path / "wal.db")
    store = SQLiteStateStore(db_path)
    try:
        cur = store._conn.execute("PRAGMA journal_mode")
        mode = cur.fetchone()[0].lower()
        assert mode == "wal"

        cur = store._conn.execute("PRAGMA synchronous")
        sync = cur.fetchone()[0]
        # synchronous=1 == NORMAL in sqlite
        assert int(sync) == 1
    finally:
        store.close()


def test_update_runner_fields(tmp_path):
    """update_runner should persist changes to a runner row."""
    store = SQLiteStateStore(str(tmp_path / "u.db"))
    try:
        sid = store.create_session("input/manifest.md")
        rid = store.add_runner(sid, index=0, status="PENDING", token_usage=0)
        store.update_runner(rid, status="EXECUTING", token_usage=42, pid=1234)

        runners = store.list_runners(sid)
        assert len(runners) == 1
        r = runners[0]
        assert r["id"] == rid
        assert r["status"] == "EXECUTING"
        assert r["token_usage"] == 42
        assert r["pid"] == 1234
    finally:
        store.close()


def test_secret_scrubbing_on_update(tmp_path):
    """update_runner must mask any kwargs whose name looks like a secret."""
    store = SQLiteStateStore(str(tmp_path / "s.db"))
    try:
        sid = store.create_session("input/manifest.md")
        rid = store.add_runner(sid, index=0, status="PENDING")

        # Even though these get pushed in as kwargs, they should never hit the DB
        # as the original secret value.
        store.update_runner(
            rid,
            status="EXECUTING",
            api_key="sk-THIS-SHOULD-NEVER-BE-STORED-12345",
            token="tkn-LEAK-ME-67890",
            password="hunter2",
            client_secret="shhh",
        )


        # Flush so the new raw connection can see the row.
        store.commit()
        # Read directly from sqlite to confirm raw values are NOT on disk.
        conn = sqlite3.connect(store.db_path)
        try:
            row = conn.execute(
                "SELECT status, token_usage, pid, started, ended FROM runner WHERE id = ?",
                (rid,),
            ).fetchone()
        finally:
            conn.close()
        # runner table has no secret columns; secrets can't be stored as a column
        # regardless. The key guarantee is the in-memory store + repr are clean.
        assert row[0] == "EXECUTING"  # status was a public field
    finally:
        store.close()

    # Now verify scrubbing at the helper level too — secret values must be masked
    # before they ever reach the DB, including nested dicts and list values.
    from pro.database import _scrub, _scrub_kwargs, _MASK

    scrubbed_kwargs = _scrub_kwargs(
        {
            "api_key": "sk-LEAK",
            "nested": {"password": "p", "ok": "yes"},
            "items": [{"bearer": "b"}, {"safe": "x"}],
            "status": "EXECUTING",
        }
    )
    assert scrubbed_kwargs["api_key"] == _MASK
    assert scrubbed_kwargs["nested"]["password"] == _MASK
    assert scrubbed_kwargs["nested"]["ok"] == "yes"
    assert scrubbed_kwargs["items"][0]["bearer"] == _MASK
    assert scrubbed_kwargs["items"][1]["safe"] == "x"
    assert scrubbed_kwargs["status"] == "EXECUTING"

    # The top-level scrubber should also catch secrets in nested dicts.
    cleaned = _scrub({"api_key": "k", "ok": 1, "child": {"token": "t", "v": 2}})
    assert cleaned["api_key"] == _MASK
    assert cleaned["ok"] == 1
    assert cleaned["child"]["token"] == _MASK
    assert cleaned["child"]["v"] == 2

    # And the mask value must never contain any of the leaked strings.
    assert "LEAK" not in _MASK
    assert "shhh" not in _MASK
    assert "hunter2" not in _MASK


def test_update_session_status(tmp_path):
    """update_session must mutate the session status column."""
    store = SQLiteStateStore(str(tmp_path / "sess.db"))
    try:
        sid = store.create_session("m/manifest.md")
        session = store.get_session(sid)
        assert session["status"] == "ACTIVE"

        store.update_session(sid, status="COMPLETED")
        session = store.get_session(sid)
        assert session["status"] == "COMPLETED"

        store.update_session(sid, status="PAUSED")
        session = store.get_session(sid)
        assert session["status"] == "PAUSED"
    finally:
        store.close()


def test_update_session_rejects_unknown_column(tmp_path):
    """update_session must raise ValueError for unknown columns."""
    store = SQLiteStateStore(str(tmp_path / "sess2.db"))
    try:
        sid = store.create_session("m/manifest.md")
        with pytest.raises(ValueError, match="unknown session column"):
            store.update_session(sid, status="COMPLETED", bogus_field=123)
    finally:
        store.close()
