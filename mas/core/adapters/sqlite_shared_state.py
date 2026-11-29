"""
SQLite shared-state adapter: the SQL authority for migrated projects.

A project is migrated when its row carries a render hash (NULL means
unmigrated and keeps the file-first behaviour). A migrated state write is one
transaction: the versioned row and its event commit together.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from core.paths import repo_root


def _normalize_db_path(db_url: str) -> str:
    if db_url.startswith("sqlite:///"):
        raw = db_url.replace("sqlite:///", "", 1)
        # sqlite:////C:/db leaves a slash before a Windows drive; a POSIX
        # absolute path such as /tmp/db keeps its slash.
        if raw.startswith("/") and Path(raw[1:]).is_absolute():
            raw = raw[1:]
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = (repo_root() / candidate).resolve()
        return str(candidate)
    return db_url


def _conn(db_url: str) -> sqlite3.Connection:
    # Closing-connection factory: `with _conn(...)` closes on exit (plain sqlite3
    # only commits) — avoids the ResourceWarning: unclosed database leak (Py 3.13).
    from core.utils.log_helpers import _ClosingConnection
    path = _normalize_db_path(db_url)
    conn = sqlite3.connect(path, factory=_ClosingConnection)
    conn.row_factory = sqlite3.Row
    return conn


class StateCommitError(RuntimeError):
    """A migrated project's state transaction failed; nothing was committed."""


_ROW_COLUMNS = (("version", "INTEGER NOT NULL DEFAULT 0"), ("render_hash", "TEXT"))


def _init(db_url: str) -> None:
    with _conn(db_url) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS shared_states (
                project_id TEXT PRIMARY KEY,
                state TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 0,
                render_hash TEXT
            )
            """
        )
        have = {r["name"] for r in conn.execute("PRAGMA table_info(shared_states)")}
        for name, ddl in _ROW_COLUMNS:
            if name not in have:
                conn.execute(f"ALTER TABLE shared_states ADD COLUMN {name} {ddl}")


def upsert_shared_state(db_url: str, project_id: str, state: dict) -> None:
    """Legacy file-first mirror: updates the state only, never version or hash."""
    _init(db_url)
    with _conn(db_url) as conn:
        conn.execute(
            """
            INSERT INTO shared_states (project_id, state, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(project_id) DO UPDATE
            SET state = excluded.state, updated_at = excluded.updated_at
            """,
            (project_id, json.dumps(state), datetime.now(timezone.utc).isoformat()),
        )


def get_shared_state(db_url: str, project_id: str) -> dict | None:
    row = get_shared_state_row(db_url, project_id)
    return row["state"] if row else None


def get_shared_state_row(db_url: str, project_id: str) -> dict | None:
    """The state with its version and render hash, or None when there is no row."""
    _init(db_url)
    with _conn(db_url) as conn:
        row = conn.execute(
            "SELECT state, version, render_hash FROM shared_states WHERE project_id = ?",
            (project_id,),
        ).fetchone()
    if not row:
        return None
    return {"state": json.loads(row["state"]), "version": row["version"],
            "render_hash": row["render_hash"]}


def commit_state(db_url: str, project_id: str, state: dict,
                 event: dict | list[dict] | None = None,
                 expected_version: int | None = None, adopt: bool = False,
                 extra=None) -> int | None:
    """Commit the state row and its events in one transaction; return the new version.

    ``event`` is one append_event keyword dict or a list of them; ``extra(conn)``
    may write further rows on the same connection before the commit.

    Returns None, writing nothing, for an unmigrated project. ``adopt`` migrates
    the project: it upserts the row and sets an empty render hash. Every failure
    after the project is known to be migrated raises StateCommitError.
    """
    current = None if adopt else get_shared_state_row(db_url, project_id)
    if not adopt and (current is None or current["render_hash"] is None):
        return None
    events = [event] if isinstance(event, dict) else list(event or [])
    if events or extra:
        from core.utils.log_helpers import init_db
        init_db(Path(_normalize_db_path(db_url)))
    conn = _conn(db_url)
    try:
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT version FROM shared_states WHERE project_id = ?", (project_id,)
            ).fetchone()
            version = row["version"] if row else 0
            if expected_version is not None and not adopt and version != expected_version:
                raise StateCommitError(
                    f"state version is {version}, expected {expected_version}: "
                    "another writer committed first; reload and retry"
                )
            conn.execute(
                """
                INSERT INTO shared_states (project_id, state, updated_at, version, render_hash)
                VALUES (?, ?, ?, ?, '')
                ON CONFLICT(project_id) DO UPDATE SET state = excluded.state,
                    updated_at = excluded.updated_at, version = excluded.version,
                    render_hash = COALESCE(shared_states.render_hash, '')
                """,
                (project_id, json.dumps(state),
                 datetime.now(timezone.utc).isoformat(), version + 1),
            )
            if events:
                from core.utils.log_helpers import append_event
                for item in events:
                    append_event(project_id=project_id, conn=conn, **item)
            if extra:
                extra(conn)
            conn.commit()
        except Exception as exc:
            conn.rollback()
            if isinstance(exc, StateCommitError):
                raise
            raise StateCommitError(f"state commit failed: {exc}") from exc
    finally:
        conn.close()
    return version + 1


def record_render_hash(db_url: str, project_id: str, version: int, render_hash: str) -> None:
    """Record the hash of the files rendered from ``version``; a newer version wins."""
    with _conn(db_url) as conn:
        conn.execute(
            "UPDATE shared_states SET render_hash = ? WHERE project_id = ? AND version = ?",
            (render_hash, project_id, version),
        )
