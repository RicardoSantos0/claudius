"""Topology B: one owner machine per project, moved by handover and import (prop-031 B).

Each machine keeps its own SQLite database and `mas/data/episodic.db*` does not
sync, so a project's SQL state and events must travel in the synced project
folder. `core_identity.owner_machine` names the one machine allowed to write.

- `handover` (run on the owner) releases ownership and writes
  `<project>/handover/handover.json`: the state row, the render hash and every
  event of the project. The owner field then reads `handover:<machine>`, so the
  releasing machine is refused too until someone imports.
- `import_handover` (run on the receiving machine) inserts the missing events by
  a deterministic key, replaces the state, takes ownership and renders the
  files, all in one SQL transaction. It is idempotent: a second run is a no-op.
- A project with no `owner_machine` is unowned and writes everywhere, as before.

Machine identity: `MAS_MACHINE_ID` in the environment, else the hostname. It is
read at run time and never written to a file Syncthing carries; only the owner
value in the project state (which names a machine, not a secret) syncs.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import platform
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import yaml

from core.adapters.sqlite_shared_state import StateCommitError

PENDING = "handover:"
JOURNAL_DIR = "handover"
JOURNAL_NAME = "handover.json"
JOURNAL_FORMAT = 1
HANDED_OVER = "project_handed_over"
IMPORTED = "project_handover_imported"


class OwnerMachineError(StateCommitError):
    """A write was refused because this machine does not own the project."""


class HandoverError(RuntimeError):
    """A handover or import cannot proceed (stale journal, conflict copy, bad file)."""


def machine_id() -> str:
    """This machine's name: MAS_MACHINE_ID, else the hostname."""
    return (os.environ.get("MAS_MACHINE_ID") or platform.node() or "unknown").strip()


def _same(a: str | None, b: str | None) -> bool:
    return bool(a) and bool(b) and a.strip().casefold() == b.strip().casefold()


def assert_owner(project_id: str, state: dict) -> None:
    """Refuse (OwnerMachineError) a write on a machine that does not own the project."""
    owner = (state.get("core_identity") or {}).get("owner_machine")
    if not owner or _same(owner, machine_id()):
        return
    if owner.startswith(PENDING):
        raise OwnerMachineError(
            f"{project_id} was handed over by {owner[len(PENDING):]} and is waiting for an "
            f"owner: run `mas project import {project_id}` on the machine that takes it.")
    raise OwnerMachineError(
        f"{project_id} is owned by machine '{owner}', not '{machine_id()}': run "
        f"`mas project handover {project_id}` on '{owner}', then "
        f"`mas project import {project_id}` here.")


def _journal_path(sm) -> Path:
    return sm.project_dir / JOURNAL_DIR / JOURNAL_NAME


def _store_path() -> Path:
    from core.engine.state_reconciler import active_db_path
    return active_db_path()


def _require_sqlite(sm) -> None:
    if sm._is_postgres():
        raise HandoverError("topology B (one SQLite database per machine) does not apply "
                            "to a PostgreSQL store")


def event_key(row: dict) -> str:
    """Deterministic identity of an event: its content without the local row id."""
    fields = [row.get(k) for k in ("agent_id", "action_type", "timestamp", "intent",
                                   "result_shape", "payload", "dispatch_id")]
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode("utf-8")).hexdigest()


_EVENT_COLUMNS = ("agent_id", "action_type", "timestamp", "intent", "result_shape",
                  "payload", "dispatch_id")


def _read_events(project_id: str) -> list[dict]:
    path = _store_path()
    if not path.exists():
        return []
    with closing(sqlite3.connect(path)) as conn:
        try:
            rows = conn.execute(
                f"SELECT {', '.join(_EVENT_COLUMNS)} FROM agent_events "
                "WHERE project_id = ? ORDER BY id", (project_id,)).fetchall()
        except sqlite3.OperationalError:
            return []
    return [dict(zip(_EVENT_COLUMNS, row)) for row in rows]


def _event_kwargs(action_type: str, intent: str, payload: dict) -> dict:
    return {"agent_id": "master_orchestrator", "action_type": action_type,
            "intent": intent, "result_shape": "", "payload": payload}


def handover(project_id: str, projects_root: Path | None = None) -> dict:
    """Release ownership and write the journal. Re-running rewrites the same journal."""
    from core.engine.event_recorder import EventRecorder
    from core.engine.shared_state_manager import SharedStateManager
    from core.engine.state_reconciler import migrated_row

    sm = SharedStateManager(project_id, projects_root=projects_root)
    if not sm.exists():
        raise ValueError(f"no shared state found for project '{project_id}'")
    _require_sqlite(sm)
    if migrated_row(project_id) is None:
        raise HandoverError(
            f"{project_id} is not migrated to SQL authority: run "
            f"`mas state import --from-yaml {project_id}` first, so no file-only change is lost.")
    me = machine_id()
    state = sm.load()
    identity = state.setdefault("core_identity", {})
    owner = identity.get("owner_machine")
    released = f"{PENDING}{me}"
    status = "journal_rewritten"
    if owner != released:
        if owner and not _same(owner, me):
            assert_owner(project_id, state)
        identity["owner_machine"] = released
        identity["handover_count"] = int(identity.get("handover_count") or 0) + 1
        identity["updated_at"] = datetime.now(timezone.utc).isoformat()
        payload = {"from_machine": me, "handover_count": identity["handover_count"]}
        intent = f"Project handed over by {me}"
        sm.enforce_owner = False
        carried = sm._save(state, _event_kwargs(HANDED_OVER, intent, payload))
        if not carried:
            EventRecorder().record_simple(
                project_id, "master_orchestrator", HANDED_OVER, intent, payload=payload)
        status = "handed_over"
    journal = {
        "format": JOURNAL_FORMAT,
        "project_id": project_id,
        "from_machine": me,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "handover_count": int(identity["handover_count"]),
        "state_version": sm._version or 0,
        "render_hash": sm.rendered_hash(),
        "state": state,
        "events": _read_events(project_id),
    }
    path = _journal_path(sm)
    try:
        on_disk = int(json.loads(path.read_text(encoding="utf-8"))["handover_count"])
    except (OSError, ValueError, KeyError, TypeError):
        on_disk = 0
    if on_disk > journal["handover_count"]:
        raise HandoverError(
            f"the journal on disk is handover {on_disk}, newer than this machine's "
            f"{journal['handover_count']}: run `mas project import {project_id}` instead")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(journal, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)
    return {"project_id": project_id, "status": status, "from_machine": me,
            "handover_count": journal["handover_count"], "events": len(journal["events"]),
            "journal": str(path)}


def _load_journal(sm, project_id: str) -> dict:
    path = _journal_path(sm)
    conflicts = sorted(path.parent.glob("*sync-conflict*")) if path.parent.is_dir() else []
    if conflicts:
        raise HandoverError(
            "Syncthing conflict copy beside the journal: " + ", ".join(c.name for c in conflicts)
            + ". Keep the right file as handover.json (the one with the higher "
            "handover_count), delete the copies, then import again.")
    if not path.is_file():
        raise ValueError(f"no handover journal for '{project_id}' at {path}: "
                         f"run `mas project handover {project_id}` on the owner machine first")
    try:
        journal = json.loads(path.read_text(encoding="utf-8"))
        assert journal["format"] == JOURNAL_FORMAT and journal["project_id"] == project_id
        assert isinstance(journal["state"], dict) and isinstance(journal["events"], list)
    except (ValueError, KeyError, AssertionError) as exc:
        raise HandoverError(f"unreadable handover journal {path}: {exc!r}") from exc
    return journal


def _rendered_owner(sm) -> tuple[str | None, int]:
    """Owner and handover count named by the rendered shared_state.yaml Syncthing delivered."""
    try:
        rendered = yaml.safe_load(sm.state_path.read_text(encoding="utf-8")) or {}
        identity = rendered.get("core_identity") or {}
        return identity.get("owner_machine"), int(identity.get("handover_count") or 0)
    except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError):
        return None, 0


def _imported_elsewhere(sm, count: int, me: str) -> tuple[str, int] | None:
    owner, theirs = _rendered_owner(sm)
    if owner and not owner.startswith(PENDING) and not _same(owner, me) and theirs >= count:
        return owner, theirs
    return None


def delivered_state(sm, state: dict) -> dict:
    """`state`, but naming the machine that imported it when this one released the project.

    This machine's row still reads `handover:<me>` after the other machine imported;
    the rendered file Syncthing delivered names the real owner, which refusals should cite."""
    identity = state.get("core_identity") or {}
    owner = identity.get("owner_machine") or ""
    if owner.startswith(PENDING):
        found = _imported_elsewhere(sm, int(identity.get("handover_count") or 0), machine_id())
        if found:
            return {**state, "core_identity": {**identity, "owner_machine": found[0]}}
    return state


def _refuse_if_reclaimed(sm, project_id: str, count: int, me: str) -> None:
    found = _imported_elsewhere(sm, count, me)
    if found:
        raise HandoverError(
            f"{project_id} was imported by machine '{found[0]}' (handover {found[1]}): run "
            f"`mas project handover {project_id}` on '{found[0]}' before importing it here.")


def import_handover(project_id: str, projects_root: Path | None = None) -> dict:
    """Take ownership from the journal: events, state and render in one commit."""
    from core.db import commit_shared_state
    from core.engine.shared_state_manager import SharedStateManager
    from core.engine.state_reconciler import migrated_row
    from core.utils.log_helpers import _INSERT_EVENT_SQL

    sm = SharedStateManager(project_id, projects_root=projects_root)
    _require_sqlite(sm)
    journal = _load_journal(sm, project_id)
    sm._assert_store_clear()
    me = machine_id()
    jstate = journal["state"]
    jidentity = jstate.get("core_identity") or {}
    count = int(jidentity.get("handover_count") or 0)
    row = migrated_row(project_id)
    known_hashes = {journal.get("render_hash")}
    if row:
        local = row["state"].get("core_identity") or {}
        local_count = int(local.get("handover_count") or 0)
        local_owner = local.get("owner_machine")
        if local_count > count:
            raise HandoverError(
                f"stale journal: this machine is at handover {local_count}, the journal at {count}")
        _refuse_if_reclaimed(sm, project_id, count, me)
        if local_count == count:
            if _same(local_owner, me):
                return {"project_id": project_id, "status": "already_imported",
                        "events_added": 0, "handover_count": count}
            if local_owner != jidentity.get("owner_machine"):
                raise HandoverError(
                    f"this machine holds handover {count} with owner '{local_owner}', "
                    f"the journal names '{jidentity.get('owner_machine')}': resolve by hand")
        known_hashes.add(row["render_hash"])

    have = {event_key(e) for e in _read_events(project_id)}
    missing = [e for e in journal["events"] if event_key(e) not in have]

    new_state = copy.deepcopy(jstate)
    new_state["core_identity"]["owner_machine"] = me
    new_state.setdefault("_meta", {})["storage_authority"] = "sql"

    def insert_missing(conn) -> None:
        seen = {event_key(dict(zip(_EVENT_COLUMNS, r))) for r in conn.execute(
            f"SELECT {', '.join(_EVENT_COLUMNS)} FROM agent_events WHERE project_id = ?",
            (project_id,))}
        for e in missing:
            if event_key(e) not in seen:
                conn.execute(_INSERT_EVENT_SQL, (
                    project_id, e["agent_id"], e["action_type"], e["timestamp"], e["intent"],
                    e["result_shape"], e["payload"], e["dispatch_id"]))

    payload = {"from_machine": journal.get("from_machine"), "to_machine": me,
               "handover_count": count, "events_added": len(missing)}
    disk = sm.rendered_hash()
    version = commit_shared_state(
        project_id, new_state,
        _event_kwargs(IMPORTED, f"Handover imported by {me}", payload),
        adopt=True, extra=insert_missing)
    sm._version = version
    # Files equal to what the owner rendered (journal hash) or this machine last rendered
    # are not hand edits, so no copy is made; any other difference is kept as a copy.
    sm._render_hash = None if disk in known_hashes else ""
    copies = sm._render(new_state, version)
    return {"project_id": project_id, "status": "imported", "from_machine": payload["from_machine"],
            "handover_count": count, "version": version, "events_added": len(missing),
            "copies": [c.name for c in copies]}


def format_report(report: dict) -> str:
    """Plain-text summary shared by the CLI and the MCP tool."""
    pid, status = report["project_id"], report["status"]
    if status in ("handed_over", "journal_rewritten"):
        verb = "Handed over" if status == "handed_over" else "Journal rewritten for"
        return (f"{verb} {pid} (handover {report['handover_count']}, {report['events']} "
                f"event(s)). Journal: {report['journal']}\n"
                f"Let Syncthing deliver the project folder, then run "
                f"`mas project import {pid}` on the receiving machine.")
    if status == "already_imported":
        return f"{pid}: handover {report['handover_count']} already imported; nothing added."
    lines = [f"Imported {pid} from {report['from_machine']} (handover {report['handover_count']}): "
             f"{report['events_added']} event(s) added; this machine now owns the project."]
    lines.extend(f"  existing file kept as {name}" for name in report["copies"])
    return "\n".join(lines)
