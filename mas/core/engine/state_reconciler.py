"""
State Reconciler (proj-YYYYMMDD-NNN roadmap, Sprint 2 / P2)

Makes Claude-Code manual-mode projects first-class in the queryable event store.

In manual mode, SharedStateManager logs state writes / phase transitions / decisions to
the flat, rotating mas/audit.log — NOT to agent_events. So manual projects are invisible
to `mas rollup`, `mas events`, and cross-project metrics. This reconciler reads the
durable per-project shared_state.yaml (the source of truth that does NOT rotate) and
synthesizes the canonical lifecycle/decision events into agent_events for any project
that is missing them.

Design:
  - EVENT-IDEMPOTENT: each canonical event has a deterministic reconcile_key. Existing
    native and reconciled events are mapped to the same keys, so later state additions
    are appended without replaying older events.
  - LOSSLESS-DIRECTIONAL: we never delete or mutate existing events; we only add missing
    canonical ones. Native events (from `mas init`/`mas close`) always win — we only fill
    gaps.
  - Reads shared_state.yaml, not audit.log: the log rotates at 5 MB and is lossy; the
    per-project state file is durable.

Canonical events synthesized (taxonomy names from foundation/event_types.yaml):
  project_initialized · phase_transition · decision_recorded · project_closed
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import yaml

from core.db import _get_connection
from core.utils.log_helpers import append_event

from core.paths import mas_root
ROOT = mas_root()
PROJECTS_DIR = ROOT / "projects"

_ACTOR = "master_orchestrator"


def _decision_key(decision: object) -> str:
    if isinstance(decision, dict):
        decision_id = decision.get("decision_id") or decision.get("id")
        if decision_id:
            return f"decision_recorded:{decision_id}"
    encoded = json.dumps(
        decision, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]
    return f"decision_recorded:sha256-{digest}"


def _existing_reconcile_keys(conn, project_id: str) -> set[str]:
    """Map both native and reconciled lifecycle events to canonical event keys."""
    rows = conn.execute(
        "SELECT action_type, intent, payload FROM agent_events WHERE project_id=?",
        (project_id,),
    ).fetchall()
    keys: set[str] = set()
    for row in rows:
        action_type = row[0]
        intent = str(row[1] or "")
        try:
            payload = json.loads(row[2] or "{}")
        except Exception:
            payload = {}
        payload = payload.get("params", {}).get("inputs", payload)
        explicit = payload.get("reconcile_key")
        if explicit:
            keys.add(str(explicit))
            continue
        if action_type == "project_initialized":
            keys.add("project_initialized")
        elif action_type == "phase_transition":
            phase = (
                payload.get("from_phase")
                or payload.get("completed_phase")
                or payload.get("phase")
            )
            if not phase and intent.lower().startswith("phase completed:"):
                phase = intent.split(":", 1)[1].split("(", 1)[0].strip()
            if phase:
                keys.add(f"phase_transition:{phase}")
        elif action_type in {"decision_recorded", "decision_made"}:
            decision = payload.get("decision")
            if decision is None:
                decision = {
                    "decision_id": payload.get("decision_id") or payload.get("id")
                }
            keys.add(_decision_key(decision))
        elif action_type == "project_closed":
            keys.add("project_closed")
    return keys


def foreign_owner(state: dict) -> str | None:
    """The owner_machine value when another machine owns the project (topology B), else None."""
    from core.engine.project_handover import OwnerMachineError, assert_owner
    try:
        assert_owner("", state)
    except OwnerMachineError:
        return state["core_identity"]["owner_machine"]
    return None


def describe_owner(project_id: str, owner: str) -> str:
    """Who holds a project another machine has a claim on, in words.

    A project handed over and not yet imported carries a marker value; the reader gets
    the situation and the command, not the marker.
    """
    from core.engine.project_handover import PENDING

    if owner.startswith(PENDING):
        return (f"{project_id}: handed over by machine '{owner[len(PENDING):]}' and waiting for "
                f"an owner; run `mas project import {project_id}` on the machine that takes it.")
    return f"{project_id}: owned by machine '{owner}'; run `mas sync` there."


def _summary_fields(project_id: str, projects_dir: Path) -> dict:
    """The shared memory a repaired close event carries, or why it carries none."""
    from core.utils.config import resolve_project_dir

    path = resolve_project_dir(project_id, projects_root=projects_dir) / "PROJECT_SUMMARY.md"
    try:
        return {"project_summary_path": str(path),
                "project_summary": path.read_text(encoding="utf-8")}
    except (OSError, UnicodeError) as exc:
        return {"project_summary_missing": f"{path} could not be read ({type(exc).__name__})"}


def reconcile_project(project_id: str, state: dict, db_path: Path | None = None,
                      dry_run: bool = False, projects_dir: Path | None = None) -> dict:
    """Synthesize missing canonical events for one project. Returns a summary dict.

    A project owned by another machine gets nothing: its events travel in the handover."""
    if foreign_owner(state):
        return {"project_id": project_id, "added": 0, "kinds": []}
    ci = state.get("core_identity", {}) or {}
    wf = state.get("workflow", {}) or {}
    decisions = (state.get("decisions", {}) or {}).get("decision_log", []) or []

    db_path = Path(db_path or active_db_path())
    existing: set[str] = set()
    if db_path.is_file():  # a dry run creates no store
        with _get_connection(db_path) as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='agent_events'").fetchone():
                existing = _existing_reconcile_keys(conn, project_id)

    planned: list[tuple[str, str, str, dict]] = []

    # 1. project_initialized — only if not natively recorded
    key = "project_initialized"
    if key not in existing and ci.get("created_at"):
        planned.append((
            key,
            "project_initialized",
            f"Project initialized in {wf.get('mode', 'standard')} mode (reconciled)",
            {"reconciled": True, "reconcile_key": key,
             "mode": wf.get("mode", "standard"),
             "created_at": ci.get("created_at")},
        ))

    # 2. phase_transition — one key per completed phase
    for ph in wf.get("completed_phases", []) or []:
        key = f"phase_transition:{ph}"
        if key not in existing:
            planned.append((
                key,
                "phase_transition",
                f"Phase completed: {ph} (reconciled)",
                {"reconciled": True, "reconcile_key": key, "phase": ph},
            ))

    # 3. decision_recorded — one key per decision
    for d in decisions:
        key = _decision_key(d)
        if key not in existing:
            did = d.get("decision_id", "?") if isinstance(d, dict) else "?"
            planned.append((
                key,
                "decision_recorded",
                f"Decision {did} (reconciled)",
                {"reconciled": True, "reconcile_key": key, "decision": d},
            ))

    # 4. project_closed — only if status closed and not natively recorded
    key = "project_closed"
    if ci.get("status") == "closed" and key not in existing:
        summary = _summary_fields(project_id, projects_dir or PROJECTS_DIR)
        planned.append((
            key,
            "project_closed",
            "Project closed (reconciled"
            + ("; no PROJECT_SUMMARY.md)" if "project_summary_missing" in summary else ")"),
            {"reconciled": True, "reconcile_key": key,
             "final_phase": ci.get("current_phase", "closed"), **summary},
        ))

    if not dry_run:
        for _key, action_type, intent, payload in planned:
            append_event(
                project_id=project_id,
                agent_id=_ACTOR,
                action_type=action_type,
                intent=intent,
                result_shape="reconciled_event",
                payload=payload,
                db_path=db_path,
            )

    return {"project_id": project_id, "added": len(planned),
            "kinds": sorted({p[1] for p in planned})}


def active_db_path() -> Path:
    """The configured SQLite store (an explicit path would bypass MAS_SQLITE_FALLBACK_URL)."""
    from core.utils.registry_seed import default_db_path
    return default_db_path()


def migrated_row(project_id: str) -> dict | None:
    """The SQL row of a migrated project (render hash recorded), else None."""
    from core.db import get_shared_state_row
    try:
        row = get_shared_state_row(project_id)
    except Exception:
        return None
    return row if row and row["render_hash"] is not None else None


def render_drift(project_id: str, projects_root: Path = PROJECTS_DIR) -> str | None:
    """Why the rendered files no longer match the row, or None when they match.

    Only a migrated project can drift. A project whose rendered files are all
    absent is not drifting: SQL is the authority and the next write re-renders.
    """
    from core.engine.shared_state_manager import SharedStateManager

    row = migrated_row(project_id)
    if row is None or foreign_owner(row["state"] or {}):
        return None
    sm = SharedStateManager(project_id, projects_root=projects_root)
    if not (sm.state_path.exists() or sm._decision_log_path().exists()):
        return None
    if sm.rendered_hash() == row["render_hash"]:
        return None
    return "shared_state.yaml or decisions/decision_log.yaml differs from the SQL render"


def repair_render(project_id: str, projects_root: Path = PROJECTS_DIR) -> list[Path]:
    """Re-render both files from the row; `_render` keeps the hand-edited copies.

    Returns the saved copies. SQL is the authority, so a hand edit is never
    read back; the copy lets the operator move a wanted change in through MCP
    or `mas state import`.
    """
    from core.engine.shared_state_manager import SharedStateManager

    from core.engine.project_handover import assert_owner, delivered_state

    sm = SharedStateManager(project_id, projects_root=projects_root)
    state = sm.load()
    assert_owner(project_id, delivered_state(sm, state))
    return sm._render(state, sm._version)


def repair_debt(project_id: str, state: dict, db_path: Path | None = None,
                projects_root: Path = PROJECTS_DIR) -> dict:
    """Everything `mas sync` would repair: missing events and render drift."""
    db_path = db_path or active_db_path()
    res = reconcile_project(project_id, state, db_path=db_path, dry_run=True)
    drift = render_drift(project_id, projects_root)
    return {"events": res["added"], "kinds": res["kinds"], "render_drift": drift,
            "total": res["added"] + (1 if drift else 0)}


def _authoritative_state(project_id: str, state_file: str) -> dict | None:
    """SQL state for a migrated project, else the YAML file; None when neither."""
    row = migrated_row(project_id)
    if row is not None:
        return row["state"] or {}
    if not os.path.exists(state_file):
        return None
    try:
        with open(state_file, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except Exception:
        return None


def reconcile_all(db_path: Path | None = None, dry_run: bool = False,
                  projects_dir: Path | None = None) -> dict:
    """Reconcile every project with state (YAML, or a migrated SQL row). Returns a summary."""
    projects_dir = PROJECTS_DIR if projects_dir is None else projects_dir
    from core.utils.config import iter_project_dirs
    results = []
    skipped = []
    for d in iter_project_dirs(projects_root=projects_dir):  # flat + family-nested
        pid = d.name
        state = _authoritative_state(pid, os.path.join(str(d), "shared_state.yaml"))
        if state is None:
            continue
        owner = foreign_owner(state)
        if owner:
            skipped.append({"project_id": pid, "owner": owner})
        results.append(reconcile_project(pid, state, db_path=db_path, dry_run=dry_run,
                                         projects_dir=projects_dir))

    total_added = sum(r.get("added", 0) for r in results)
    touched = [r for r in results if r.get("added", 0) > 0]
    return {
        "projects_scanned": len(results),
        "projects_updated": len(touched),
        "events_added": total_added,
        "dry_run": dry_run,
        "details": touched,
        "skipped": skipped,
    }
