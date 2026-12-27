"""Close preflight and governed handoff completion (prop-016, observation 29).

`mas close` asks this module whether a project may close. The conditions are
pending handoffs, open questions older than 30 days with no disposition,
released units without an approvals row, a missing ``memory_routing.yaml``, the
repair debt that `mas sync` would repair and acceptance criteria that are
missing, or neither superseded nor met with evidence. A project under SQL
authority is refused on every condition; a YAML-authority project is refused
only for pending handoffs and warned about the rest, as for repair debt before
(T06).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from core.engine.handoff_engine import _emit
from core.engine.metrics_engine import criterion_status
from core.engine.shared_state_manager import _acceptance_label

STALE_QUESTION_DAYS = 30
_QUESTION_DATES = ("raised_at", "recorded_at", "raised", "created_at", "date")
_RESOLVED = {"resolved", "closed"}


@dataclass(frozen=True)
class Finding:
    condition: str
    detail: str
    hint: str
    blocking: bool = True


def _status(handoff: dict) -> str:
    acceptance = handoff.get("acceptance")
    if isinstance(acceptance, dict) and acceptance.get("status"):
        return str(acceptance["status"])
    return str(handoff.get("acc") or handoff.get("status") or "")


def _hid(handoff: dict) -> str:
    return str(handoff.get("handoff_id") or handoff.get("id") or "")


def _parse(value) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def stale_open_questions(state: dict, now: datetime | None = None,
                         days: int = STALE_QUESTION_DAYS) -> list[dict]:
    """Unresolved questions older than `days`, oldest first.

    `decisions.open_questions` is append-only, so a question is resolved by its
    own status or by a later entry that names it in `closes` or `resolves`. A
    question with no date of its own is aged from the project's creation.
    """
    now = now or datetime.now(timezone.utc)
    questions = (state.get("decisions") or {}).get("open_questions") or []
    answered = {str(q.get(key)) for q in questions if isinstance(q, dict)
                for key in ("closes", "resolves") if q.get(key)}
    created = _parse((state.get("core_identity") or {}).get("created_at"))
    cutoff = now - timedelta(days=days)
    stale = []
    for q in questions:
        entry = q if isinstance(q, dict) else {"question": str(q)}
        qid = str(entry.get("id") or entry.get("question_id") or "?")
        if str(entry.get("status", "open")).lower() in _RESOLVED or qid in answered:
            continue
        raised = next((d for d in map(_parse, (entry.get(k) for k in _QUESTION_DATES)) if d),
                      created)
        if raised and raised < cutoff:
            stale.append({"id": qid, "age_days": (now - raised).days, "raised": raised,
                          "question": str(entry.get("question") or entry.get("detail") or "")})
    return sorted(stale, key=lambda s: s["raised"])


def _units_without_approval(project_dir: Path, state: dict) -> list[str]:
    from core.engine.task_board import load_units

    units = load_units(project_dir / "execution" / "task_board.yaml")
    approved = {str(row.get("unit")) for row in
                (state.get("decisions") or {}).get("approvals") or [] if isinstance(row, dict)}
    return [str(u["unit_id"]) for u in units
            if u.get("stage") == "released" and str(u["unit_id"]) not in approved]


def _memory_routing_problem(project_dir: Path) -> str | None:
    path = next((p for p in (project_dir / "memory_routing.yaml",
                             project_dir / "governance" / "memory_routing.yaml")
                 if p.exists()), None)
    if path is None:
        return "no memory_routing.yaml"
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        return f"an unreadable {path.name} ({exc})"
    if not isinstance(data, dict) or not isinstance(data.get("routing"), list):
        return f"a {path.name} with no `routing` list"
    return None


def _open_reason(entry) -> str | None:
    """Why a criterion still holds the close; None when superseded or met with evidence.

    A partial criterion is judged by its remainder, which passes while `met` is true (prop-008).
    """
    if not isinstance(entry, dict):
        return "not marked"
    status = criterion_status(entry)
    if status == "superseded":
        return None
    if status == "partial" and entry.get("met") is not True:
        return status
    if status == "unmet":
        said = str(entry.get("status") or "").strip().lower() == "unmet"
        return "not met" if said or entry.get("met") is False else "not marked"
    evidence = entry.get("evidence")
    if isinstance(evidence, str):
        evidence = evidence.strip()
    return None if evidence else "no evidence"


def _acceptance_finding(project_id: str, state: dict, blocking: bool) -> Finding | None:
    definition = state.get("project_definition")
    criteria = definition.get("acceptance_criteria") if isinstance(definition, dict) else None
    force = "`--force --decision <id>`"
    if not criteria:
        return Finding(
            "acceptance_criteria", "no acceptance criteria",
            "Add one per success criterion, marked, with `uv run python "
            f"mas/core/engine/shared_state_manager.py append --project-id {project_id} "
            "--section project_definition --field acceptance_criteria --agent "
            "master_orchestrator --value-json "
            """'{"criterion": "<text>", "met": true, "evidence": "<text>"}'` """
            f"(MCP: mas_state_append), or close with {force}.", blocking)
    entries = criteria if isinstance(criteria, list) else [criteria]
    found = []
    for number, entry in enumerate(entries, 1):
        reason = _open_reason(entry)
        if reason:
            name = _acceptance_label({"criterion": entry} if isinstance(entry, str) else entry)
            name = " ".join(str(name or "").split()) or f"#{number}"
            found.append(f"{name if len(name) <= 40 else name[:37] + '...'} {reason}")
    if not found:
        return None
    return Finding(
        "acceptance_criteria",
        f"{len(found)} open acceptance criterion(s) of {len(entries)} ({'; '.join(found)})",
        "Mark each met with evidence (`uv run python mas/core/engine/shared_state_manager.py "
        f"mark-acceptance-met --project-id {project_id} --criterion-id <id> --agent "
        "master_orchestrator --evidence <text>`) or retire it (`mas decide "
        f"{project_id} --supersedes-acceptance <id>` with --value, --rationale and --source), "
        f"or close with {force}. <id> is the entry's id, or its text up to the first ':'. "
        "Marking settles a `partial` entry. It does not change an entry whose own status is "
        "`unmet` (retire the entry or force), and a plain-text entry, or one with neither id nor text, takes neither way (force).",
        blocking)


def run_preflight(project_id: str, state: dict, project_dir: Path, projects_root: Path,
                  now: datetime | None = None) -> list[Finding]:
    """Every reason the project should not close yet; empty means it may close."""
    from core.engine.state_reconciler import migrated_row, repair_debt

    sql = migrated_row(project_id) is not None
    findings = []

    pending = [_hid(h) for h in (state.get("workflow") or {}).get("handoff_history") or []
               if _status(h) == "pending"]
    if pending:
        findings.append(Finding(
            "pending_handoffs", f"{len(pending)} pending handoff(s) ({', '.join(pending)})",
            "Accept, reject, expire or `mas handoff-complete` each one."))

    old = stale_open_questions(state, now)
    if old:
        findings.append(Finding(
            "open_questions",
            f"{len(old)} open question(s) older than {STALE_QUESTION_DAYS} days with no "
            f"disposition ({', '.join(q['id'] for q in old)})",
            "Resolve each with an entry that names it in `closes`.", sql))

    unapproved = _units_without_approval(project_dir, state)
    if unapproved:
        findings.append(Finding(
            "approvals", f"released unit(s) without an approvals row ({', '.join(unapproved)})",
            "Record each approval through `mas ingest` with an `approvals` payload.", sql))

    problem = _memory_routing_problem(project_dir)
    if problem:
        findings.append(Finding(
            "memory_routing", problem,
            "Copy mas/templates/memory_routing_template.yaml to the project folder and "
            "route each provider-local lesson.", sql))

    try:
        debt = repair_debt(project_id, state, projects_root=projects_root)
    except Exception as exc:
        findings.append(Finding(
            "repair_debt", f"a failing repair-debt check ({exc})",
            "Fix the store, then close again.", sql))
    else:
        if debt["total"]:
            what = []
            if debt["events"]:
                what.append(f"{debt['events']} missing event(s) {debt['kinds']}")
            if debt["render_drift"]:
                what.append(debt["render_drift"])
            findings.append(Finding(
                "repair_debt", f"repair debt ({'; '.join(what)})",
                f"Run `mas sync {project_id}` and close again.", sql))

    criteria = _acceptance_finding(project_id, state, sql)
    if criteria:
        findings.append(criteria)
    return findings


def has_decision(state: dict, decision_id: str) -> bool:
    log = (state.get("decisions") or {}).get("decision_log") or []
    return any(isinstance(d, dict) and decision_id in (d.get("decision_id"), d.get("id"))
               for d in log)


def complete_handoff(sm, handoff_id: str, reason: str, by_handoff: str = "",
                     decision: str = "") -> str:
    """Complete one pending handoff with a link (answering handoff or decision) and a reason.

    Only a pending record changes. When a ledger id appears twice (observation
    29: id 074 is both accepted and pending), the one pending record is the
    target and the others are left as they are; `HandoffEngine.complete` cannot
    do this because it reads the first record with the id. Two pending records
    with one id are ambiguous and refused. Raises ValueError with the reason.
    """
    if bool(by_handoff) == bool(decision):
        raise ValueError("give exactly one of --by-handoff or --decision")
    if not reason.strip():
        raise ValueError("a reason is required")
    with sm.staged():
        state = sm.load()
        history = (state.get("workflow") or {}).get("handoff_history") or []
        matches = [h for h in history if _hid(h) == handoff_id]
        if not matches:
            raise ValueError(f"handoff {handoff_id} not found")
        pending = [h for h in matches if _status(h) == "pending"]
        if not pending:
            raise ValueError(f"handoff {handoff_id} is {_status(matches[0]) or 'unknown'}, "
                             "not pending; left untouched")
        if len(pending) > 1:
            raise ValueError(f"{len(pending)} pending records share id {handoff_id}; ambiguous")
        if by_handoff and (by_handoff == handoff_id or not any(_hid(h) == by_handoff for h in history)):
            raise ValueError(f"answering handoff {by_handoff} not found or the same handoff")
        if decision and not has_decision(state, decision):
            raise ValueError(f"decision {decision} not found in the decision log")

        record, now = pending[0], datetime.now(timezone.utc).isoformat()
        if isinstance(record.get("acceptance"), dict):
            record["acceptance"].update({"status": "completed", "completed_at": now})
        else:
            record["acc"] = "completed"
        link = {"completed_by_handoff": by_handoff} if by_handoff else {"completed_by_decision": decision}
        record.update(link, completion_reason=reason.strip())
        sm._save(state)
        _emit(sm, "system", "handoff_completed",
              f"{handoff_id} completed by {by_handoff or decision}",
              payload={"handoff_id": handoff_id, "reason": reason.strip(), **link})
    return f"{handoff_id} completed by {by_handoff or decision}: {reason.strip()}"
