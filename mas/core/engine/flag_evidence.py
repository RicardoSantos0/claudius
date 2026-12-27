"""The evidence that withdraws or keeps an agent probation flag (prop-007).

Five checks, each a query over a project's recorded state, so a later evaluation cites
this output instead of the flagged agent's own argument. Read-only: nothing here writes.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.engine.close_preflight import _hid, _parse, _status, _units_without_approval
from core.engine.metrics_engine import (
    _agent, _load_eval_policy, governance_events, receiptless_ingests)
from core.engine.task_board import load_units

STALE_HANDOFF_DAYS = 60


def _record_time(record: dict):
    return record.get("timestamp") or record.get("recorded_at") or record.get("created_at")


@dataclass(frozen=True)
class Check:
    name: str
    passed: bool
    detail: str


def run_flag_evidence(state: dict, project_dir: Path, agent: str = "master_orchestrator",
                      now: datetime | None = None) -> list[Check]:
    """The five withdrawal checks for `agent`'s probation flag, in the order prop-007 lists them."""
    now = now or datetime.now(timezone.utc)
    agent = _agent(agent)  # an alias and the canonical id are one agent, asked or stored
    history = (state.get("workflow") or {}).get("handoff_history") or []
    meta = state.get("_meta") or {}

    unapproved = _units_without_approval(project_dir, state)

    answered = {str(h.get("answers_handoff")) for h in history if h.get("answers_handoff")}
    cutoff = now - timedelta(days=STALE_HANDOFF_DAYS)
    pending = [h for h in history if _status(h) == "pending"]
    answered_open = [_hid(h) for h in pending if _hid(h) in answered]
    stale = [_hid(h) for h in pending
             if (when := _parse(h.get("created_at") or h.get("timestamp"))) and when < cutoff]

    guard = [e for e in governance_events(state, project_dir) if e["kind"].startswith("guard_")]
    uncovered = [e["ref"] for e in receiptless_ingests(state) if e["agent_id"] == agent]
    # Records from before prop-006 made the paths discoverable cannot be repeated, so only
    # records on or after `wrong_path_since` count; undated records count (fail safe).
    since = _parse(_load_eval_policy().get("agent_evaluation", {}).get("withdrawal", {})
                   .get("wrong_path_since"))
    mine = [v for key in ("governance_violations", "path_errors")
            for v in (meta.get(key) or []) if _agent(v.get("agent_id")) == agent]
    wrong = [v for v in mine if not since or not (when := _parse(_record_time(v))) or when >= since]
    earlier = len(mine) - len(wrong)

    def verdict(items: list, what: str) -> str:
        return f"{len(items)} {what} ({', '.join(map(str, items[:8]))})" if items else f"no {what}"

    wrong_detail = verdict([v.get("field_path", "?") for v in wrong], f"wrong-path write(s) by {agent}")
    if earlier:
        wrong_detail += f"; {earlier} earlier record(s) from before {since.date()} left out"

    has_units = bool(load_units(project_dir / "execution" / "task_board.yaml"))
    approvals_detail = (verdict(unapproved, "released unit(s) without an approvals row") if has_units
                        else "no delivery units on the board; approvals cannot be checked until "
                             "the prop-003 item 3 backfill records them")

    return [
        Check("approvals_complete", has_units and not unapproved, approvals_detail),
        Check("pending_handoffs", not (answered_open or stale),
              verdict(answered_open, "pending handoff(s) whose answer exists") + "; "
              + verdict(stale, f"pending handoff(s) older than {STALE_HANDOFF_DAYS} days")),
        Check("dispatch_guard_clean", not guard,
              verdict([e["ref"] for e in guard], "dispatch_guard.log block or override line(s)")),
        Check("releases_covered", not uncovered,
              verdict(uncovered, "parent-side release(s) without an accepted self-dispatch receipt")),
        Check("wrong_path_writes", not wrong, wrong_detail),
    ]


def format_checks(checks: list[Check]) -> str:
    lines = [f"[{'pass' if c.passed else 'FAIL'}] {c.name}: {c.detail}" for c in checks]
    failed = sum(not c.passed for c in checks)
    lines.append("All five checks pass: the flag may be withdrawn." if not failed else
                 f"{failed} of {len(checks)} checks fail: the flag stands.")
    return "\n".join(lines)
