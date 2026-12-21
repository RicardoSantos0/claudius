"""Import projects into SQL authority (prop-030 items 2 and 5).

`import_projects` takes each project that still has YAML authority (no render
hash on its `shared_states` row) and migrates it through
`SharedStateManager.adopt_sql_authority()`: the row becomes the authority and
`shared_state.yaml` and `decisions/decision_log.yaml` are rendered from it.

- It covers every folder with a `shared_state.yaml`, active or closed, flat
  (`projects/<id>/`) or in a family folder (`projects/<family>/<id>/`). Folders
  without one are skipped and reported, never errors.
- It is idempotent: a migrated project is reported and left alone, so a second
  run adds nothing (no row change, no event, no backup).
- One online backup of the SQLite store is taken before the first write.
- Decisions that exist only in `decisions/decision_log.yaml` are merged into
  the state first, so SQL holds every decision before the file is re-rendered.
- On PostgreSQL there is no file backup (`mas.core.engine.store_guard.online_backup`
  covers SQLite only): take a `pg_dump` first. The PostgreSQL path of
  `adopt_sql_authority` has not run against a live server.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import yaml

from core.engine.state_reconciler import migrated_row, render_drift

PROJECT_PREFIX = "proj-"
EVENT_TYPE = "state_imported"


def discover(projects_root: Path) -> tuple[list[Path], list[str]]:
    """Project folders that hold a shared_state.yaml (flat and family-nested).

    Returns (folders, skipped) where skipped names the folders that hold none.
    """
    projects_root = Path(projects_root)
    found: list[Path] = []
    skipped: list[str] = []
    for child in sorted(projects_root.iterdir()) if projects_root.is_dir() else []:
        if not child.is_dir():
            continue
        if child.name.startswith(PROJECT_PREFIX):
            candidates = [child]
        else:
            candidates = [s for s in sorted(child.iterdir())
                          if s.is_dir() and s.name.startswith(PROJECT_PREFIX)]
            if not candidates:
                skipped.append(child.name)
        for folder in candidates:
            if (folder / "shared_state.yaml").is_file():
                found.append(folder)
            else:
                skipped.append(folder.relative_to(projects_root).as_posix())
    return found, skipped


def authority_status(projects_root: Path) -> dict:
    """Migration and render state of every project, for `mas doctor`."""
    folders, skipped = discover(projects_root)
    out: dict = {"migrated": 0, "unmigrated": [], "drifted": [], "skipped": skipped}
    for folder in folders:
        if migrated_row(folder.name) is None:
            out["unmigrated"].append(folder.name)
            continue
        out["migrated"] += 1
        if render_drift(folder.name, projects_root):
            out["drifted"].append(folder.name)
    return out


def owner_summary(projects_root: Path) -> dict:
    """This machine's id and how many projects it owns, others own, wait for an owner, or have none."""
    from core.engine.project_handover import PENDING, machine_id

    me = machine_id()
    out = {"machine": me, "mine": 0, "others": 0, "waiting": 0, "unowned": 0}
    folders, _ = discover(projects_root)
    for folder in folders:
        row = migrated_row(folder.name)
        if row is not None:
            state = row["state"] or {}
        else:
            try:
                state = yaml.safe_load((folder / "shared_state.yaml").read_text(encoding="utf-8")) or {}
            except (OSError, yaml.YAMLError):
                continue
        owner = str((state.get("core_identity") or {}).get("owner_machine") or "").strip()
        if not owner:
            out["unowned"] += 1
        elif owner.startswith(PENDING):
            out["waiting"] += 1
        elif owner.casefold() == me.casefold():
            out["mine"] += 1
        else:
            out["others"] += 1
    return out


def _decision_file_entries(path: Path) -> list:
    """Entries of decisions/decision_log.yaml: a flat list, or a legacy dict shape."""
    if not path.exists():
        return []
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    if isinstance(loaded, list):
        return loaded
    if isinstance(loaded, dict):
        nested = loaded.get("decision_log")
        holder = nested if isinstance(nested, dict) else loaded
        return holder.get("entries") or []
    return []


def _merge_file_decisions(sm) -> int:
    """Add decisions found only in the decision file to the state file. Returns the count."""
    from core.engine.shared_state_manager import _atomic_dump_yaml, _decision_ident

    state = yaml.safe_load(sm.state_path.read_text(encoding="utf-8"))
    if not isinstance(state, dict):
        raise ValueError("shared_state.yaml is not a mapping")
    log = state.setdefault("decisions", {}).setdefault("decision_log", [])
    known = {_decision_ident(d) for d in log if _decision_ident(d)}
    extra = [d for d in _decision_file_entries(sm._decision_log_path())
             if (_decision_ident(d) not in known if _decision_ident(d) else d not in log)]
    if extra:
        log.extend(extra)
        _atomic_dump_yaml(sm.state_path, state, default_flow_style=False,
                          allow_unicode=True, sort_keys=False)
    return len(extra)


def _backup(backup_dir: Path | None, db_path: Path | None) -> str | None:
    """One online backup before the first write; None when there is nothing to copy."""
    from core.engine.store_guard import configured_db_path, online_backup

    db_path = db_path or configured_db_path()
    if db_path is None or not Path(db_path).exists():
        return None
    folder = Path(backup_dir) if backup_dir else Path(db_path).parent / "backups"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return str(online_backup(db_path, folder / f"{Path(db_path).stem}-pre-import-{stamp}.db"))


def _import_one(folder: Path, projects_root: Path) -> dict:
    from core.db import get_shared_state_row
    from core.engine.event_recorder import EventRecorder
    from core.engine.project_handover import assert_owner
    from core.engine.shared_state_manager import SharedStateManager

    pid = folder.name
    sm = SharedStateManager(pid, projects_root=projects_root)
    # Before the merge: the merge rewrites shared_state.yaml, and a refusal must leave it alone.
    assert_owner(pid, sm.load())
    merged = _merge_file_decisions(sm)
    version = sm.adopt_sql_authority()
    row = get_shared_state_row(pid)
    if not row or row["render_hash"] != sm.rendered_hash():
        raise RuntimeError("rendered files do not match the committed row")
    EventRecorder().record_simple(
        pid, "master_orchestrator", EVENT_TYPE,
        f"State imported into SQL authority (v{version})",
        payload={"version": version, "decisions_merged": merged,
                 "source": "shared_state.yaml"},
    )
    return {"project_id": pid, "status": "imported", "version": version,
            "decisions_merged": merged,
            "copies": [path.name for path in sm.adopted_copies]}


def import_projects(projects_root: Path, project_id: str | None = None,
                    dry_run: bool = False, db_path: Path | None = None,
                    backup_dir: Path | None = None) -> dict:
    """Import one project, or every project with a shared_state.yaml."""
    from core.engine.store_guard import assert_no_conflicts, default_audit_path

    projects_root = Path(projects_root)
    folders, skipped = discover(projects_root)
    if project_id is not None:
        folders = [f for f in folders if f.name == project_id]
        if not folders:
            raise ValueError(f"no shared_state.yaml found for project '{project_id}'")

    results: list[dict] = []
    todo: list[Path] = []
    seen: set[str] = set()
    for folder in folders:
        pid = folder.name
        if pid in seen:
            results.append({"project_id": pid, "status": "error",
                            "detail": f"duplicate project id at {folder}"})
        elif migrated_row(pid) is not None:
            results.append({"project_id": pid, "status": "already_migrated"})
        else:
            todo.append(folder)
        seen.add(pid)

    backup = None
    if todo and not dry_run:
        assert_no_conflicts(db_path, default_audit_path())
        backup = _backup(backup_dir, db_path)
    for folder in todo:
        if dry_run:
            results.append({"project_id": folder.name, "status": "would_import"})
            continue
        try:
            results.append(_import_one(folder, projects_root))
        except Exception as exc:
            results.append({"project_id": folder.name, "status": "error",
                            "detail": f"{type(exc).__name__}: {exc}"})

    def count(status: str) -> int:
        return sum(1 for r in results if r["status"] == status)

    return {
        "dry_run": dry_run,
        "scanned": len(folders),
        "imported": count("imported"),
        "would_import": count("would_import"),
        "already_migrated": count("already_migrated"),
        "errors": count("error"),
        "skipped": skipped,
        "backup": backup,
        "results": results,
    }


def format_report(report: dict) -> str:
    """Plain-text summary shared by the CLI and the MCP tool."""
    verb = "Would import" if report["dry_run"] else "Imported"
    n = report["would_import"] if report["dry_run"] else report["imported"]
    lines = [
        f"{verb} {n} project(s); {report['already_migrated']} already migrated; "
        f"{report['errors']} error(s); {len(report['skipped'])} folder(s) skipped "
        f"(no shared_state.yaml); {report['scanned']} scanned.",
    ]
    if report["backup"]:
        lines.append(f"Backup before import: {report['backup']}")
    for r in report["results"]:
        if r["status"] in ("imported", "would_import", "error"):
            extra = r.get("detail") or (
                f"v{r['version']}, {r['decisions_merged']} decision(s) merged from file"
                if r["status"] == "imported" else "")
            lines.append(f"  {r['status']:<12} {r['project_id']} {extra}".rstrip())
            if r.get("copies"):
                lines.append(f"    decision file differed from the row; kept as {', '.join(r['copies'])}")
    lines.extend(f"  skipped      {name}" for name in report["skipped"])
    return "\n".join(lines)
