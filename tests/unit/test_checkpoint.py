"""Tests for pro.checkpoint."""

import hashlib
import json
import os

import pytest

from pro.checkpoint import CheckpointError, CheckpointManager


def _make_tree(root: str, files: dict) -> None:
    """Create a directory tree under root from a {rel_path: content} mapping."""
    os.makedirs(root, exist_ok=True)
    for rel_path, content in files.items():
        abs_path = os.path.join(root, rel_path)
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        with open(abs_path, "w", encoding="utf-8") as f:
            f.write(content)


def test_create_checkpoint_and_structure(tmp_path):
    """create() should copy the source tree and emit a manifest.json with SHA256 entries."""
    src = tmp_path / "src"
    _make_tree(
        str(src),
        {
            "a.txt": "alpha",
            "sub/b.txt": "beta",
            "sub/deeper/c.txt": "gamma",
        },
    )
    mgr = CheckpointManager(str(tmp_path / "proj"))
    mgr.create(str(src), "snap1")

    ck_dir = tmp_path / "proj" / ".pro" / "checkpoints" / "snap1"
    assert (ck_dir / "manifest.json").is_file()
    assert (ck_dir / "files" / "a.txt").is_file()
    assert (ck_dir / "files" / "sub" / "b.txt").is_file()
    assert (ck_dir / "files" / "sub" / "deeper" / "c.txt").is_file()

    with open(ck_dir / "manifest.json", "r", encoding="utf-8") as f:
        record = json.load(f)
    assert record["label"] == "snap1"
    files = record["files"]
    # Manifest keys are normalised to forward slashes for cross-platform stability.
    assert set(files.keys()) == {
        "a.txt",
        "sub/b.txt",
        "sub/deeper/c.txt",
    }
    # SHA256 of "alpha"
    assert files["a.txt"] == hashlib.sha256(b"alpha").hexdigest()
    # And verify() passes for a freshly-created checkpoint
    assert mgr.verify("snap1") is True


def test_corrupt_file_blocks_restore(tmp_path):
    """Mutating a file inside the checkpoint must make restore() refuse."""
    src = tmp_path / "src"
    _make_tree(str(src), {"a.txt": "alpha", "b.txt": "beta"})
    mgr = CheckpointManager(str(tmp_path / "proj"))
    mgr.create(str(src), "snap")

    # Corrupt a.txt
    target = tmp_path / "proj" / ".pro" / "checkpoints" / "snap" / "files" / "a.txt"
    with open(target, "w", encoding="utf-8") as f:
        f.write("CORRUPTED")

    assert mgr.verify("snap") is False
    target_dir = str(tmp_path / "restore")
    with pytest.raises(CheckpointError):
        mgr.restore("snap", target_dir)
    # Target dir should not have been populated
    assert not os.path.exists(os.path.join(target_dir, "b.txt"))


def test_verify_without_restore(tmp_path):
    """verify() should report integrity without writing to a target directory."""
    src = tmp_path / "src"
    _make_tree(str(src), {"x.txt": "x", "y.txt": "y"})
    mgr = CheckpointManager(str(tmp_path / "proj"))
    mgr.create(str(src), "snap")

    # No target dir touched
    target_dir = str(tmp_path / "never_used")
    assert mgr.verify("snap") is True
    assert not os.path.exists(target_dir)

    # Now corrupt and re-verify
    target = tmp_path / "proj" / ".pro" / "checkpoints" / "snap" / "files" / "x.txt"
    with open(target, "w", encoding="utf-8") as f:
        f.write("XXX")
    assert mgr.verify("snap") is False
    # Still nothing in target_dir
    assert not os.path.exists(target_dir)


def test_list_checkpoints(tmp_path):
    """list() should return summary dicts for every available checkpoint."""
    src = tmp_path / "src"
    _make_tree(str(src), {"only.txt": "1"})
    mgr = CheckpointManager(str(tmp_path / "proj"))
    mgr.create(str(src), "alpha")
    mgr.create(str(src), "beta")

    items = mgr.list()
    assert isinstance(items, list)
    labels = {item["label"] for item in items}
    assert labels == {"alpha", "beta"}
    for item in items:
        assert isinstance(item, dict)
        assert {"label", "created", "file_count", "source_dir"} <= set(item.keys())
        assert item["file_count"] == 1
        assert isinstance(item["created"], (int, float))


def test_restore_rebuilds_target_tree(tmp_path):
    """restore() should rebuild the source tree in the target directory."""
    src = tmp_path / "src"
    _make_tree(
        str(src),
        {"a.txt": "alpha", "sub/b.txt": "beta", "sub/deeper/c.txt": "gamma"},
    )
    mgr = CheckpointManager(str(tmp_path / "proj"))
    mgr.create(str(src), "snap")

    target = tmp_path / "out"
    mgr.restore("snap", str(target))

    assert (target / "a.txt").read_text(encoding="utf-8") == "alpha"
    assert (target / "sub" / "b.txt").read_text(encoding="utf-8") == "beta"
    assert (target / "sub" / "deeper" / "c.txt").read_text(encoding="utf-8") == "gamma"
