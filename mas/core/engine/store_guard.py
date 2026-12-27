"""Interim guard against Syncthing conflict copies of the runtime store.

On 24 November two machines swapped the live database four times. Until the
store is no longer file-synced (prop-031), every write path refuses while a
conflict copy or sync temporary sits beside the database or the audit log. The
guard only detects and explains; it never merges, repairs or deletes.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path


class StoreConflictError(RuntimeError):
    """Raised when a write is refused because conflict copies exist."""


MERGE_STEPS = (
    "1. Back up the live database and every copy outside the synced folder.",
    "2. Take the union of events by (project, agent, action, timestamp).",
    "3. Keep the state row that matches the project's shared_state.yaml.",
    "4. Run PRAGMA integrity_check on the merged database.",
    "5. Run `mas registry seed`, then move the copies out of the synced folder.",
)


def configured_db_path() -> Path | None:
    """The configured SQLite database path, or None for another backend."""
    from core.db import _resolved_db_url, _resolved_sqlite_path

    if not _resolved_db_url().startswith("sqlite:///"):
        return None
    return _resolved_sqlite_path()


def default_audit_path() -> Path:
    """The log the default logger writes, which MAS_AUDIT_LOG may have moved."""
    from core.engine.audit_logger import AuditLogger

    return AuditLogger().log_path


def _matches(folder: Path, patterns: list[str]) -> list[Path]:
    found: set[Path] = set()
    if folder.is_dir():
        for pattern in patterns:
            found.update(folder.glob(pattern))
    return sorted(found)


def find_conflict_copies(
    db_path: Path | None = None, audit_path: Path | None = None
) -> list[Path]:
    """Conflict copies and sync temporaries beside the database and audit log.

    Covers `<stem>.sync-conflict-*` (with their -wal and -shm files, which share
    the prefix), `~syncthing~*` temporaries, and `<audit stem>.sync-conflict-*`.
    """
    found: list[Path] = []
    if db_path is not None:
        db_path = Path(db_path)
        found += _matches(db_path.parent, [
            f"{db_path.stem}.sync-conflict-*",
            f"{db_path.name}.sync-conflict-*",
            "~syncthing~*",
        ])
    if audit_path is not None:
        audit_path = Path(audit_path)
        found += _matches(audit_path.parent, [f"{audit_path.stem}.sync-conflict-*"])
    return sorted(set(found))


def conflict_message(copies: list[Path]) -> str:
    names = "\n".join(f"  - {c}" for c in copies)
    steps = "\n".join(f"  {s}" for s in MERGE_STEPS)
    return (
        f"Write refused: {len(copies)} Syncthing conflict copy/temporary file(s) "
        f"sit beside the runtime store:\n{names}\nMerge before writing again:\n{steps}"
    )


def assert_no_conflicts(
    db_path: Path | None = None, audit_path: Path | None = None
) -> None:
    """Refuse (StoreConflictError) while a conflict copy exists.

    With no db_path the configured database is used; an explicit db_path checks
    that folder only. The audit log is checked when audit_path is given.
    """
    if db_path is None:
        db_path = configured_db_path()
    copies = find_conflict_copies(db_path, audit_path)
    if copies:
        raise StoreConflictError(conflict_message(copies))


def online_backup(db_path: Path, dest: Path) -> Path:
    """Consistent copy of a live SQLite database via the backup API.

    Returns dest after a PRAGMA quick_check; raises RuntimeError if it fails.
    """
    db_path, dest = Path(db_path), Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    source = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    target = sqlite3.connect(str(dest))
    try:
        source.backup(target)
        result = target.execute("PRAGMA quick_check").fetchone()[0]
    finally:
        target.close()
        source.close()
    if result != "ok":
        raise RuntimeError(f"backup quick_check failed: {result}")
    return dest
