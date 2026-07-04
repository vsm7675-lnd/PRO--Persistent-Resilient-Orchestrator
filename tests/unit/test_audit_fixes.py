"""Regression tests for the production-audit fixes (P0-1, P0-2, P0-3, P0-10, P1-1)."""

import sqlite3

import pytest

from pro.atomic_fs import atomic_append, safe_read

# --- atomic_append ---------------------------------------------------------


def test_atomic_append_creates_file(tmp_path):
    p = tmp_path / "log.txt"
    atomic_append(str(p), "hello\n")
    assert safe_read(str(p)) == "hello\n"


def test_atomic_append_concatenates_under_lock(tmp_path):
    """Two appends in sequence should both land, in order."""
    p = tmp_path / "log.txt"
    atomic_append(str(p), "first\n")
    atomic_append(str(p), "second\n")
    assert safe_read(str(p)) == "first\nsecond\n"


def test_atomic_append_concurrent_no_loss(tmp_path):
    """Many concurrent appends should all land, no bytes lost.

    The previous read-modify-write implementation could lose data when
    two writers interleaved (P0-1). atomic_append uses the kernel's
    append syscall under a per-file lock, so no window exists.
    """
    import threading

    p = tmp_path / "concurrent.txt"
    n_writers = 20
    n_writes = 50
    errors = []

    def writer(i):
        try:
            for _ in range(n_writes):
                atomic_append(str(p), f"w{i}\n")
        except Exception as e:  # pragma: no cover - debug aid
            errors.append(e)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(n_writers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, f"concurrent appends raised: {errors}"
    raw = safe_read(str(p))
    assert raw.count("\n") == n_writers * n_writes
    # And every line belongs to a known writer
    for line in raw.splitlines():
        assert line.startswith("w") and line[1:].isdigit()


# --- manifest regex (P1-1) -------------------------------------------------


def test_manifest_parses_plain_dash_separator(tmp_path):
    """The CLI template uses plain `--- |` (no colons); the parser must accept it."""
    from pro.manifest import Manifest

    p = tmp_path / "manifest.md"
    p.write_text(
        "---\n"
        "project: x\n"
        "version: 1\n"
        "---\n"
        "\n"
        "| INDEX | DESCRIPTION | STATUS | RUNNER | VERIFICATION |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| 0 | first | PENDING |  |  |\n"
        "| 1 | second | PENDING |  |  |\n",
        encoding="utf-8",
    )
    m = Manifest(str(p))
    assert len(m.rows) == 2
    assert m.get_next_pending() == (0, "first")


def test_manifest_parses_aligned_separator(tmp_path):
    """The colon-aligned form `| :--- | :---: | ---: |` must still parse."""
    from pro.manifest import Manifest

    p = tmp_path / "manifest.md"
    p.write_text(
        "---\nproject: x\nversion: 1\n---\n\n"
        "| INDEX | DESCRIPTION | STATUS | RUNNER | VERIFICATION |\n"
        "| :--- | :---: | ---: | :--- | :--- |\n"
        "| 0 | only | PENDING |  |  |\n",
        encoding="utf-8",
    )
    m = Manifest(str(p))
    assert len(m.rows) == 1
    assert m.get_next_pending() == (0, "only")


# --- manifest reload-then-write (P0-3) ------------------------------------


def test_update_status_picks_up_concurrent_change(tmp_path):
    """Two Manifest instances on the same file must merge under the lock."""
    from pro.manifest import Manifest

    p = tmp_path / "manifest.md"
    p.write_text(
        "---\nproject: x\nversion: 1\n---\n\n"
        "| INDEX | DESCRIPTION | STATUS | RUNNER | VERIFICATION |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| 0 | first | PENDING |  |  |\n"
        "| 1 | second | PENDING |  |  |\n",
        encoding="utf-8",
    )
    a = Manifest(str(p))
    b = Manifest(str(p))
    a.update_status(0, "EXECUTING", runner="r-a", verification="starting")
    # b updates row 1, but reloads first to pick up a's change
    b.update_status(1, "EXECUTING", runner="r-b", verification="starting")
    merged = Manifest(str(p))
    assert merged.get_by_index(0)["STATUS"] == "EXECUTING"
    assert merged.get_by_index(1)["STATUS"] == "EXECUTING"


# --- database case-insensitive columns (P0-10) -----------------------------


def test_update_runner_case_insensitive_column(tmp_path):
    """`STATUS` (uppercase) must be accepted just like `status`."""
    from pro.database import SQLiteStateStore

    store = SQLiteStateStore(str(tmp_path / "case.db"))
    try:
        sid = store.create_session("m.md")
        rid = store.add_runner(sid, index=0, status="PENDING")
        store.update_runner(rid, STATUS="EXECUTING")
        runners = store.list_runners(sid)
        assert runners[0]["status"] == "EXECUTING"
    finally:
        store.close()


def test_update_runner_unknown_column_raises(tmp_path):
    """An unknown column must raise ValueError, not be silently dropped."""
    from pro.database import SQLiteStateStore

    store = SQLiteStateStore(str(tmp_path / "unk.db"))
    try:
        sid = store.create_session("m.md")
        rid = store.add_runner(sid, index=0, status="PENDING")
        with pytest.raises(ValueError):
            store.update_runner(rid, definitely_not_a_column=1)
    finally:
        store.close()


def test_state_store_context_manager(tmp_path):
    """SQLiteStateStore supports `with` blocks and closes on exit."""
    from pro.database import SQLiteStateStore

    p = str(tmp_path / "ctx.db")
    with SQLiteStateStore(p) as store:
        store.create_session("m.md")
    # After exit the store is closed; a subsequent op should fail.
    with pytest.raises(sqlite3.ProgrammingError):
        store.create_session("m.md")
