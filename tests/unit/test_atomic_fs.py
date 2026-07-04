"""Tests for pro.atomic_fs."""

import os
import threading

import pytest

from pro.atomic_fs import atomic_write, safe_read


def test_atomic_write_and_read_roundtrip(tmp_path):
    """Writing content and reading it back should return identical content."""
    filepath = str(tmp_path / "data.txt")
    content = "hello, atomic world!\n第二行 unicode"
    atomic_write(filepath, content)
    assert safe_read(filepath) == content


def test_concurrent_writes_do_not_corrupt_file(tmp_path):
    """Concurrent writers should not corrupt the final file content."""
    filepath = str(tmp_path / "concurrent.txt")
    n_writers = 10
    n_repeats = 50

    def writer(i: int) -> None:
        for _ in range(n_repeats):
            atomic_write(filepath, f"writer-{i}\n")

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(n_writers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    result = safe_read(filepath)
    # Result must be one of the valid writer payloads (no interleaving / corruption).
    assert result in {f"writer-{i}\n" for i in range(n_writers)}


def test_safe_read_nonexistent_file_raises(tmp_path):
    """Reading a non-existent file should raise FileNotFoundError."""
    filepath = str(tmp_path / "does_not_exist.txt")
    assert not os.path.exists(filepath)
    with pytest.raises(FileNotFoundError):
        safe_read(filepath)
