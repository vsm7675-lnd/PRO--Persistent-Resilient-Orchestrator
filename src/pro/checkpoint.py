"""CheckpointManager: snapshot directories with SHA256 integrity manifests."""

import hashlib
import json
import os
import posixpath
import shutil
import time
from typing import Dict, List


class CheckpointError(RuntimeError):
    """Raised when a checkpoint cannot be created or restored safely."""


def _sha256_of_file(path: str) -> str:
    """Return the SHA256 hex digest of the file at path.

    If path is a symlink, hash the *link itself* (i.e. its target) so the
    digest reflects what was actually copied by shutil.copy2.
    """
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(64 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _walk_files(root: str):
    """Yield (abs_path, rel_path) for every regular file under root.

    Symlinks are NOT followed: a symlink under `source_dir` will be recorded
    by its target's identity, which would be platform-dependent. We refuse
    to snapshot symlinks to keep checkpoints reproducible. (See P0-4.)
    """
    for dirpath, _dirs, filenames in os.walk(root, followlinks=False):
        for name in filenames:
            abs_path = os.path.join(dirpath, name)
            # Skip if it's a symlink (os.walk on followlinks=False still
            # yields the link name as if it were a file).
            if os.path.islink(abs_path):
                continue
            rel_path = os.path.relpath(abs_path, root)
            # Normalise Windows backslashes to forward slashes for
            # cross-platform manifest stability.
            rel_path = rel_path.replace(os.sep, "/")
            yield abs_path, rel_path


def _build_manifest(root: str) -> Dict[str, str]:
    """Walk root and return {rel_path: sha256} for every regular file."""
    manifest: Dict[str, str] = {}
    for abs_path, rel_path in _walk_files(root):
        manifest[rel_path] = _sha256_of_file(abs_path)
    return manifest


def _refuse_symlinks(source_dir: str) -> None:
    """Walk source_dir once; raise CheckpointError if any symlink is found."""
    for dirpath, _dirs, filenames in os.walk(source_dir, followlinks=False):
        for name in filenames:
            p = os.path.join(dirpath, name)
            if os.path.islink(p):
                raise CheckpointError(
                    f"refusing to snapshot symlink {p!r}; symlinks are not "
                    f"supported in checkpoints (P0-4)"
                )


class CheckpointManager:
    """Manages versioned checkpoints under a base directory."""

    def __init__(self, base_dir: str) -> None:
        """Use base_dir/.pro/checkpoints as the storage root."""
        self.base_dir = base_dir
        self.checkpoints_root = os.path.join(base_dir, ".pro", "checkpoints")
        os.makedirs(self.checkpoints_root, exist_ok=True)

    def _checkpoint_dir(self, label: str) -> str:
        return os.path.join(self.checkpoints_root, label)

    def create(self, source_dir: str, label: str) -> None:
        """Copy source_dir into the checkpoint and store a SHA256 manifest."""
        if not os.path.isdir(source_dir):
            raise CheckpointError(f"source_dir {source_dir!r} is not a directory")
        if not label or label.strip() == "":
            raise CheckpointError("checkpoint label must be a non-empty string")
        if os.sep in label or "/" in label or "\\" in label:
            raise CheckpointError(f"invalid checkpoint label: {label!r}")
        # Refuse to snapshot symlinks; they make checkpoints non-reproducible.
        _refuse_symlinks(source_dir)
        ck_dir = self._checkpoint_dir(label)
        # Acquire a directory-level lock to prevent TOCTOU races between
        # the existence check and the copytree/write.
        lock_path = os.path.join(self.checkpoints_root, ".create.lock")
        from pro.atomic_fs import _lock_for
        with _lock_for(lock_path):
            if os.path.exists(ck_dir):
                raise CheckpointError(f"checkpoint {label!r} already exists at {ck_dir}")
            # Copy the entire tree into ck_dir/files/. If anything fails
            # mid-copy we must wipe the partial ck_dir so we don't leave
            # half-snapshots on disk.
            files_dir = os.path.join(ck_dir, "files")
            try:
                shutil.copytree(source_dir, files_dir, symlinks=False)
            except Exception:
                if os.path.isdir(ck_dir):
                    shutil.rmtree(ck_dir, ignore_errors=True)
                raise
            try:
                manifest = _build_manifest(files_dir)
                record = {
                    "label": label,
                    "created": time.time(),
                    "source_dir": os.path.abspath(source_dir),
                    "files": manifest,
                }
                manifest_path = os.path.join(ck_dir, "manifest.json")
                tmp = manifest_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(record, f, indent=2, sort_keys=True)
                os.replace(tmp, manifest_path)
            except Exception:
                if os.path.isdir(ck_dir):
                    shutil.rmtree(ck_dir, ignore_errors=True)
                raise

    def _load_manifest(self, label: str) -> dict:
        manifest_path = os.path.join(self._checkpoint_dir(label), "manifest.json")
        if not os.path.isfile(manifest_path):
            raise CheckpointError(f"checkpoint {label!r} does not exist")
        with open(manifest_path, "r", encoding="utf-8") as f:
            return json.load(f)

    def verify(self, label: str) -> bool:
        """Return True if every file in the checkpoint matches its recorded SHA256."""
        try:
            record = self._load_manifest(label)
        except CheckpointError:
            return False
        files_dir = os.path.join(self._checkpoint_dir(label), "files")
        if not os.path.isdir(files_dir):
            return False
        expected: Dict[str, str] = record.get("files", {})
        for rel_path, expected_hash in expected.items():
            abs_path = os.path.join(files_dir, rel_path)
            # Symlinks are forbidden in the snapshot, but a defensive
            # check here catches a manual tampering case.
            if os.path.islink(abs_path) or not os.path.isfile(abs_path):
                return False
            if _sha256_of_file(abs_path) != expected_hash:
                return False
        # No extra files slipped in that aren't in the manifest
        actual = {rel: _sha256_of_file(p) for p, rel in _walk_files(files_dir)}
        if set(actual.keys()) != set(expected.keys()):
            return False
        return True

    def restore(self, label: str, target_dir: str) -> None:
        """Restore the checkpoint into target_dir after verifying integrity."""
        if not self.verify(label):
            raise CheckpointError(
                f"checkpoint {label!r} failed integrity check; refusing to restore"
            )
        ck_files = os.path.join(self._checkpoint_dir(label), "files")
        # Wipe target_dir (but never its parent) before restoring.
        # Defensive: refuse to follow a symlink so we don't destroy
        # an unintended host directory.
        if os.path.islink(target_dir):
            raise CheckpointError(
                f"refusing to restore into symlink {target_dir!r}"
            )
        if os.path.isdir(target_dir):
            shutil.rmtree(target_dir)
        os.makedirs(target_dir, exist_ok=True)
        for dirpath, _dirs, filenames in os.walk(ck_files, followlinks=False):
            rel_dir = os.path.relpath(dirpath, ck_files)
            dest_dir = (
                os.path.join(target_dir, rel_dir) if rel_dir != "." else target_dir
            )
            os.makedirs(dest_dir, exist_ok=True)
            for name in filenames:
                src = os.path.join(dirpath, name)
                # Defensive: never follow a symlink that may have been
                # planted into the snapshot post-verify.
                if os.path.islink(src):
                    raise CheckpointError(
                        f"refusing to follow symlink {src!r} during restore"
                    )
                dst = os.path.join(dest_dir, name)
                shutil.copy2(src, dst)

    def list(self) -> List[dict]:
        """Return one summary dict per available checkpoint, newest first."""
        out: List[dict] = []
        if not os.path.isdir(self.checkpoints_root):
            return out
        for entry in sorted(os.listdir(self.checkpoints_root)):
            ck_dir = os.path.join(self.checkpoints_root, entry)
            manifest_path = os.path.join(ck_dir, "manifest.json")
            if not os.path.isfile(manifest_path):
                continue
            try:
                with open(manifest_path, "r", encoding="utf-8") as f:
                    record = json.load(f)
            except (OSError, json.JSONDecodeError):
                continue
            out.append(
                {
                    "label": record.get("label", entry),
                    "created": record.get("created"),
                    "file_count": len(record.get("files", {})),
                    "source_dir": record.get("source_dir"),
                }
            )
        out.sort(key=lambda d: d.get("created") or 0.0, reverse=True)
        return out
