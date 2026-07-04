"""Tests for pro.manifest."""

import base64
import os
import pytest
from pro.manifest import Manifest


SAMPLE_MANIFEST = (
    "---\n"
    "project: demo\n"
    "version: 1\n"
    "---\n"
    "\n"
    "| INDEX | DESCRIPTION | STATUS | RUNNER | VERIFICATION |\n"
    "| --- | --- | --- | --- | --- |\n"
    "| 0 | first task | PENDING |  |  |\n"
    "| 1 | second task | PENDING |  |  |\n"
    "| 2 | third task | COMPLETED | agent-a | ok |\n"
)


def _write(path: str, content: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def test_load_and_parse_valid_manifest(tmp_path):
    """A well-formed manifest.md should be parsed into frontmatter, headers, and rows."""
    path = str(tmp_path / "manifest.md")
    _write(path, SAMPLE_MANIFEST)

    m = Manifest(path)

    assert m.frontmatter == {"project": "demo", "version": 1}
    assert m.headers == ["INDEX", "DESCRIPTION", "STATUS", "RUNNER", "VERIFICATION"]
    assert len(m.rows) == 3
    assert m.rows[0]["DESCRIPTION"] == "first task"
    assert m.rows[0]["STATUS"] == "PENDING"
    assert m.rows[2]["STATUS"] == "COMPLETED"
    assert m.rows[2]["RUNNER"] == "agent-a"


def test_update_status_atomic(tmp_path):
    """update_status should persist changes via atomic_write and be readable on reload."""
    path = str(tmp_path / "manifest.md")
    _write(path, SAMPLE_MANIFEST)

    m = Manifest(path)
    m.update_status(0, "EXECUTING", "agent-x", "running")

    # Same instance reflects update
    assert m.get_by_index(0)["STATUS"] == "EXECUTING"
    assert m.get_by_index(0)["RUNNER"] == "agent-x"
    assert m.get_by_index(0)["VERIFICATION"] == "running"

    # New instance reads the persisted file
    m2 = Manifest(path)
    assert m2.get_by_index(0)["STATUS"] == "EXECUTING"
    assert m2.get_by_index(0)["RUNNER"] == "agent-x"


def test_get_next_pending(tmp_path):
    """get_next_pending returns the first PENDING row, skipping non-pending ones."""
    path = str(tmp_path / "manifest.md")
    _write(path, SAMPLE_MANIFEST)

    m = Manifest(path)
    nxt = m.get_next_pending()
    assert nxt is not None
    idx, desc = nxt
    assert idx == 0
    assert desc == "first task"

    # Mark row 0 COMPLETED; next pending should now be row 1
    m.update_status(0, "COMPLETED", "agent-a", "done")
    m2 = Manifest(path)
    nxt2 = m2.get_next_pending()
    assert nxt2 is not None
    assert nxt2[0] == 1
    assert nxt2[1] == "second task"

    # Complete the rest
    m2.update_status(1, "COMPLETED", "agent-b", "done")
    m3 = Manifest(path)
    assert m3.get_next_pending() is None


def test_base64_encoding_for_fields_with_newlines_and_pipes(tmp_path):
    """DESCRIPTION/VERIFICATION containing \\n or | should round-trip via base64."""
    path = str(tmp_path / "manifest.md")
    _write(path, SAMPLE_MANIFEST)

    from pro.atomic_fs import atomic_write
    m = Manifest(path)
    multi_line = "line one\nline two\nline three"
    with_pipes = "option a | option b | option c"
    tricky_desc = "desc with | pipe"
    # Update index 0 with a multi-line verification; update index 1 with a pipey verification.
    m.update_status(0, "EXECUTING", "agent-z", multi_line)
    m.update_status(1, "EXECUTING", "agent-z", with_pipes)
    # Also push a pipey description into index 1 to exercise description encoding.
    m.rows[1]["DESCRIPTION"] = tricky_desc
    atomic_write(m.path, m._serialize())
    # Re-load and verify roundtrip
    m2 = Manifest(path)
    assert m2.get_by_index(0)["VERIFICATION"] == multi_line
    assert m2.get_by_index(1)["VERIFICATION"] == with_pipes
    assert m2.get_by_index(1)["DESCRIPTION"] == tricky_desc

    # On-disk: encoded cells must carry the b64: prefix, decoded value must equal the original
    raw = m2.to_string()
    expected_encoded = {
        "b64:" + base64.b64encode(multi_line.encode("utf-8")).decode("ascii"),
        "b64:" + base64.b64encode(with_pipes.encode("utf-8")).decode("ascii"),
        "b64:" + base64.b64encode("desc with | pipe".encode("utf-8")).decode("ascii"),
    }
    # Collect every data cell (skip header + separator rows)
    data_cells = []
    for line in raw.splitlines():
        if not line.startswith("|"):
            continue
        if line.startswith("| ---"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        data_cells.extend(cells[1:])  # skip INDEX column
    # All three encoded payloads must appear verbatim
    for enc in expected_encoded:
        assert enc in data_cells, f"Expected base64 cell {enc!r} not found on disk"
    # And the raw multi-line / pipe characters must not appear inside any data cell
    for cell in data_cells:
        assert "\n" not in cell
        assert "|" not in cell


def test_invalid_status_rejection(tmp_path):
    """update_status must reject any status outside PENDING/EXECUTING/COMPLETED."""
    path = str(tmp_path / "manifest.md")
    _write(path, SAMPLE_MANIFEST)

    m = Manifest(path)
    with pytest.raises(ValueError):
        m.update_status(0, "DONE", "agent-x", "ok")
    with pytest.raises(ValueError):
        m.update_status(0, "pending", "agent-x", "ok")  # case sensitive
    with pytest.raises(ValueError):
        m.update_status(0, "", "agent-x", "ok")

    # Disk file must be unchanged after rejected updates
    with open(path, "r", encoding="utf-8") as f:
        disk = f.read()
    assert "first task | PENDING" in disk
    assert "DONE" not in disk
