"""Keep the registry tables in step with their source files (prop-032).

The `agents` and `mas_agents` rows are projections of `registry_canonical.yaml`,
`registry_index.yaml` and the agent files. `ensure_projected()` hashes those
sources and compares the hash with the one recorded in the last
`registry_reprojected` event. Equal hashes write nothing at all, which keeps the
check out of the Syncthing swap loop of 24 November. A different hash takes an
online backup, re-projects in one transaction and records one event; a malformed
source keeps the last projection and warns.
"""

from __future__ import annotations

import hashlib
import json
import logging
import warnings
from datetime import datetime, timezone
from pathlib import Path

from core.paths import mas_root, repo_root

logger = logging.getLogger(__name__)

EVENT_TYPE = "registry_reprojected"
KEEP_BACKUPS = 5  # newest pre-reproject backups kept; pre-import backups are never pruned
UNCHANGED, REPROJECTED, KEPT, REFUSED ="unchanged", "reprojected", "kept", "refused"


def source_files(
    canonical: Path | None = None,
    index: Path | None = None,
    agents_dir: Path | None = None,
) -> list[Path]:
    canonical = canonical or mas_root() / "roster" / "registry_canonical.yaml"
    index = index or mas_root() / "roster" / "registry_index.yaml"
    agents_dir = agents_dir or repo_root() / "agents"
    agents = sorted(p for p in agents_dir.glob("*.md") if not p.name.startswith("_"))
    return [canonical, index, *agents]


def source_hash(files: list[Path]) -> str:
    digest = hashlib.sha256()
    for path in files:
        digest.update(path.name.encode("utf-8"))
        digest.update(path.read_bytes() if path.is_file() else b"<absent>")
    return digest.hexdigest()


def recorded_hash(conn) -> str | None:
    """Hash in the latest registry_reprojected event, None if there is none."""
    try:
        row = conn.execute(
            "SELECT payload FROM agent_events WHERE action_type = ? ORDER BY id DESC LIMIT 1",
            (EVENT_TYPE,),
        ).fetchone()
        return json.loads(row[0])["params"]["inputs"]["source_hash"] if row else None
    except Exception:
        return None


def _agent_file_profiles(agents_dir: Path) -> list[tuple[str, str, str]]:
    from core.utils.registry_seed import _parse_frontmatter

    out = []
    for path in sorted(agents_dir.glob("*.md")):
        if path.name.startswith("_"):
            continue
        fm, _ = _parse_frontmatter(path.read_text(encoding="utf-8"))
        out.append((path.stem, fm.get("model", ""), fm.get("model_profile", "auto")))
    return out


def ensure_projected(
    db_path: Path | None = None,
    canonical: Path | None = None,
    index: Path | None = None,
    agents_dir: Path | None = None,
) -> str:
    """Re-project the registry tables if their sources changed.

    Returns UNCHANGED (nothing written), REPROJECTED, KEPT (a source is
    malformed, last projection stays) or REFUSED (a conflict copy exists).
    """
    from core.engine import store_guard
    from core.engine.capability_registry import CapabilityRegistry
    from core.utils.log_helpers import _get_connection, init_db, make_log_entry
    from tools import roster_sync

    db_path = db_path or store_guard.configured_db_path()
    if db_path is None:  # PostgreSQL: not projected from here
        return UNCHANGED
    files = source_files(canonical, index, agents_dir)
    current = source_hash(files)
    if db_path.is_file():
        with _get_connection(db_path) as conn:
            if recorded_hash(conn) == current:
                return UNCHANGED

    try:
        store_guard.assert_no_conflicts(db_path)
    except store_guard.StoreConflictError as exc:
        warnings.warn(f"registry projection skipped: {exc}")
        return REFUSED

    try:
        rows = roster_sync.agent_rows(files[0])
        registry = CapabilityRegistry(registry_path=files[1])
        registry.load_registry()
        profiles = _agent_file_profiles(files[2].parent) if len(files) > 2 else []
    except Exception as exc:
        warnings.warn(f"registry projection kept the last good projection: {exc}")
        return KEPT

    if db_path.is_file():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        backups = db_path.parent / "backups"
        store_guard.online_backup(db_path, backups / f"episodic-pre-reproject-{stamp}.db")
        for old in sorted(backups.glob("episodic-pre-reproject-*.db"))[:-KEEP_BACKUPS]:
            old.unlink(missing_ok=True)
    init_db(db_path)
    with _get_connection(db_path) as conn:  # commits on success, rolls back on error
        roster_sync.upsert_agents(conn, rows)
        updated = registry.sync_db_capabilities(conn=conn)
        for agent_id, model, profile in profiles:
            conn.execute(
                "UPDATE mas_agents SET model = ?, model_profile = ? WHERE agent_id = ?",
                (model, profile, agent_id),
            )
        entry = make_log_entry(
            agent_id="registry_projection", action_type=EVENT_TYPE,
            intent="re-project registry tables after a source change",
            inputs={"source_hash": current, "agents": len(rows), "capability_rows": updated},
        )
        conn.execute(
            "INSERT INTO agent_events (project_id, agent_id, action_type, timestamp, intent,"
            " result_shape, payload) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("system", "registry_projection", EVENT_TYPE, datetime.now(timezone.utc).isoformat(),
             entry["params"]["intent"], "", json.dumps(entry)),
        )
    logger.info("registry re-projected: %d agents", len(rows))
    return REPROJECTED
