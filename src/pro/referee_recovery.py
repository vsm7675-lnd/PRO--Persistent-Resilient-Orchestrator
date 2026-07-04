"""RefereeRecovery: crash-proof session resume.

A recovered referee:
- Detects a stale pidfile via psutil.pid_exists().
- Loads the last manifest and finds the last COMPLETED index.
- Returns a resume state pointing at the next PENDING index.

If the manifest is corrupt or the resume is ambiguous, raises
HumanInterventionRequired so a human can decide.
"""

import os
from typing import Any, Dict, Optional

import psutil
import yaml

from pro.manifest import Manifest


class HumanInterventionRequired(RuntimeError):
    """Raised when auto-recovery cannot safely decide what to do next."""

    def __init__(self, reason: str, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.details = details or {}


def _pidfile_is_stale(pidfile: str) -> bool:
    """Return True if the pidfile points at a process that is no longer alive."""
    if not os.path.exists(pidfile):
        return False
    try:
        with open(pidfile, "r", encoding="utf-8") as f:
            raw = f.read().strip()
        pid = int(raw)
    except (OSError, ValueError):
        return True
    try:
        return not psutil.pid_exists(pid)
    except Exception:
        return True


def _validate_manifest_on_disk(manifest_path: str) -> None:
    """Raise HumanInterventionRequired if the manifest is missing or malformed."""
    if not os.path.isfile(manifest_path):
        raise HumanInterventionRequired(
            f"manifest file {manifest_path!r} is missing",
            details={"manifest_path": manifest_path, "issue": "missing"},
        )
    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            text = f.read()
    except OSError as e:
        raise HumanInterventionRequired(
            f"manifest file {manifest_path!r} is unreadable: {e}",
            details={"manifest_path": manifest_path, "issue": "unreadable"},
        )
    if not text.startswith("---\n"):
        raise HumanInterventionRequired(
            f"manifest {manifest_path!r} is missing YAML frontmatter",
            details={"manifest_path": manifest_path, "issue": "no_frontmatter"},
        )
    end = text.find("\n---\n", 4)
    if end == -1:
        raise HumanInterventionRequired(
            f"manifest {manifest_path!r} has unterminated YAML frontmatter",
            details={"manifest_path": manifest_path, "issue": "unterminated_frontmatter"},
        )
    fm_text = text[4:end]
    try:
        parsed = yaml.safe_load(fm_text)
    except yaml.YAMLError as e:
        raise HumanInterventionRequired(
            f"manifest {manifest_path!r} has invalid YAML: {e}",
            details={"manifest_path": manifest_path, "issue": "yaml_error"},
        )
    if not isinstance(parsed, dict):
        raise HumanInterventionRequired(
            f"manifest {manifest_path!r} frontmatter is not a mapping",
            details={"manifest_path": manifest_path, "issue": "frontmatter_not_mapping"},
        )
    body = text[end + 5 :].strip()
    if "|" not in body:
        raise HumanInterventionRequired(
            f"manifest {manifest_path!r} body has no markdown table",
            details={"manifest_path": manifest_path, "issue": "no_table"},
        )


class RefereeRecovery:
    """Recover a referee session from disk + the WAL state store."""

    def __init__(self) -> None:
        pass

    def recover(
        self,
        pidfile: str,
        db_path: str,
        manifest_path: str,
    ) -> Dict[str, Any]:
        """Return a resume state if recovery is safe; raise if not."""
        pidfile_present = os.path.exists(pidfile)

        # 1) Active pidfile -> nothing to do.
        if pidfile_present and not _pidfile_is_stale(pidfile):
            return {
                "action": "no_action",
                "manifest_path": manifest_path,
                "db_path": db_path,
                "pidfile": pidfile,
                "next_index": None,
                "last_completed_index": None,
                "reason": "active pidfile; another referee is running",
            }

        # 2/3) Stale or missing pidfile -> recover. Clean up the stale
        # pidfile so future runs aren't confused.
        if pidfile_present:
            try:
                os.unlink(pidfile)
            except OSError:
                pass

        # 4) Validate manifest on disk.
        _validate_manifest_on_disk(manifest_path)

        # 5) Walk the manifest rows from the top. `last_completed` tracks
        # the last index that finished cleanly. We stop on the first row
        # that is PENDING / EXECUTING (resume point) and surface anything
        # else (e.g. a HUMAN_INTERVENTION_REQUIRED row) for the human.
        manifest = Manifest(manifest_path)
        last_completed: Optional[int] = None
        for i, row in enumerate(manifest.rows):
            status = (row.get("STATUS") or "").upper()
            if status == "COMPLETED":
                last_completed = i
            elif status in ("PENDING", "EXECUTING"):
                break
            else:
                return {
                    "action": "manual",
                    "manifest_path": manifest_path,
                    "db_path": db_path,
                    "pidfile": pidfile,
                    "next_index": i,
                    "last_completed_index": last_completed,
                    "reason": (
                        f"row {i} has status {status!r} which is not "
                        f"PENDING/EXECUTING/COMPLETED; requires manual review"
                    ),
                }

        # 6) Load complementary state from the WAL store if it exists.
        runner_rows: list = []
        if os.path.isfile(db_path):
            try:
                from pro.database import SQLiteStateStore
                with SQLiteStateStore(db_path) as store:
                    for sid in [
                        r["id"]
                        for r in store._conn.execute(
                            "SELECT id FROM session ORDER BY created DESC"
                        ).fetchall()
                    ]:
                        runner_rows.extend(store.list_runners(sid))
            except Exception:
                # If the DB is corrupt or locked, we still have the manifest.
                pass

        # 7) Build the resume state.
        nxt = manifest.get_next_pending()
        next_index = nxt[0] if nxt is not None else None
        if next_index is None:
            return {
                "action": "resume",
                "manifest_path": manifest_path,
                "db_path": db_path,
                "pidfile": pidfile,
                "next_index": None,
                "last_completed_index": last_completed,
                "runner_rows": runner_rows,
                "reason": "all rows completed; nothing to resume",
            }
        if pidfile_present and last_completed is None:
            reason = (
                "stale pidfile detected; no completed work; "
                f"resuming from index {next_index}"
            )
        elif pidfile_present:
            reason = (
                f"resuming from index {next_index} "
                f"(last completed = {last_completed})"
            )
        else:
            reason = (
                f"no pidfile; resuming from index {next_index} "
                f"(last completed = {last_completed})"
            )
        return {
            "action": "resume",
            "manifest_path": manifest_path,
            "db_path": db_path,
            "pidfile": pidfile,
            "next_index": next_index,
            "last_completed_index": last_completed,
            "runner_rows": runner_rows,
            "reason": reason,
        }


