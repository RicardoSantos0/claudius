"""
MAS Lifecycle Guard

Evaluates lifecycle invariants from mas/policies/lifecycle_invariants.yaml
before phase transitions, project close, and spawn requests.
Blocks actions that violate hard invariants; warns on soft ones.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml


def _find_repo_root() -> Path:
    # Repo root in a clone, or the $MAS_HOME workspace root when pip-installed.
    from core.paths import repo_root
    return repo_root()


@dataclass
class GuardResult:
    passed: bool
    violations: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        return not self.passed


class LifecycleGuard:
    """Checks lifecycle invariants and artifact contracts before key MAS actions."""

    _INVARIANTS_REL = Path("mas") / "policies" / "lifecycle_invariants.yaml"
    _CONTRACTS_REL = Path("mas") / "policies" / "artifact_contracts.yaml"

    def __init__(self) -> None:
        self._repo_root = _find_repo_root()
        self._invariants = self._load_invariants()
        self._contracts = self._load_contracts()

    def _load_invariants(self) -> list[dict]:
        path = self._repo_root / self._INVARIANTS_REL
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
        return data.get("invariants", [])

    def _load_contracts(self) -> dict:
        path = self._repo_root / self._CONTRACTS_REL
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
        return data.get("phases", {})

    def check_phase_artifacts(self, phase: str, project_dir: Path) -> GuardResult:
        """Check that required artifacts exist for the given phase."""
        contract = self._contracts.get(phase, {})
        required = contract.get("required", [])
        violations = []
        for artifact in required:
            if not (project_dir / artifact).exists():
                violations.append({
                    "invariant": f"artifact-contract:{phase}",
                    "missing": artifact,
                    "severity": "block",
                })
        return GuardResult(passed=len(violations) == 0, violations=violations)

    def check_close(self, project_dir: Path, shared_state: dict) -> GuardResult:
        """Run close-specific invariants against current state."""
        violations = []
        warnings = []

        # no-close-with-open-handoffs
        workflow = shared_state.get("workflow", {})
        pending = list(workflow.get("pending_assignments", []) or [])
        for handoff in workflow.get("handoff_history", []) or []:
            acceptance = handoff.get("acceptance", {})
            status = acceptance.get("status") if isinstance(acceptance, dict) else handoff.get("status")
            if status == "pending":
                pending.append(handoff)
        if pending:
            violations.append({
                "invariant": "no-close-with-open-handoffs",
                "detail": f"{len(pending)} pending assignment(s)",
                "severity": "block",
            })

        trace_result = check_standard_handoff_trace(shared_state)
        violations.extend(trace_result.violations)
        warnings.extend(trace_result.warnings)

        # no-close-with-open-questions
        #
        # decisions.open_questions is append-only, so a resolution is recorded as a NEW
        # entry carrying `closes: <id>` rather than by mutating the original. Counting the
        # list length therefore warned on every project that ever raised a question, no
        # matter how thoroughly they were answered, which trains a reader to ignore the
        # warning. Count only what is genuinely unresolved.
        open_q = shared_state.get("decisions", {}).get("open_questions", []) or []
        closed_ids = {
            str(q.get("closes")) for q in open_q
            if isinstance(q, dict) and q.get("closes")
        }
        unresolved = [
            q for q in open_q
            if isinstance(q, dict)
            and str(q.get("status", "open")).lower() == "open"
            and str(q.get("id", "")) not in closed_ids
        ]
        # A non-dict entry is a bare question string with no way to record a resolution,
        # so it counts as unresolved.
        unresolved += [q for q in open_q if not isinstance(q, dict)]
        if unresolved:
            ids = ", ".join(str(q.get("id", "?")) for q in unresolved if isinstance(q, dict))
            warnings.append({
                "invariant": "no-close-with-open-questions",
                "detail": (f"{len(unresolved)} unresolved question(s) of {len(open_q)} "
                           f"recorded entries" + (f": {ids}" if ids else "")),
                "severity": "warn",
            })

        # required closed-phase artifacts
        artifact_result = self.check_phase_artifacts("closed", project_dir)
        violations.extend(artifact_result.violations)

        return GuardResult(
            passed=len(violations) == 0,
            violations=violations,
            warnings=warnings,
        )

    def check_spawn(self, project_dir: Path) -> GuardResult:
        """Verify gap certificate exists before spawn."""
        cert_path = project_dir / "governance" / "gap_certificate.yaml"
        if not cert_path.exists():
            return GuardResult(
                passed=False,
                violations=[{
                    "invariant": "no-spawn-without-gap-certification",
                    "missing": "governance/gap_certificate.yaml",
                    "severity": "block",
                }],
            )
        return GuardResult(passed=True)


# ---------------------------------------------------------------------------
# Standard-mode trace integrity
# ---------------------------------------------------------------------------

def _project_mode(shared_state: dict) -> str:
    workflow = shared_state.get("workflow", {}) or {}
    core_identity = shared_state.get("core_identity", {}) or {}
    return str(workflow.get("mode") or core_identity.get("mode") or "standard")


def _handoff_status(handoff: dict) -> str:
    """Read acceptance from either handoff schema.

    handoff_history holds two shapes, because HandoffEngine writes a compact wire format
    to save tokens (`acc`/`ph`/`from`/`to`, see HandoffEngine._COMPACT_MAP) while other
    writers store the expanded keys. This read only the expanded ones, so a compact entry
    always looked unaccepted and a project with a genuine accepted intake handoff was
    blocked from closing.
    """
    acceptance = handoff.get("acceptance", {})
    if isinstance(acceptance, dict) and acceptance.get("status"):
        return str(acceptance["status"])
    return str(handoff.get("status") or handoff.get("acc") or "")


def _is_accepted_inquirer_intake_handoff(handoff: dict) -> bool:
    if _handoff_status(handoff) != "accepted":
        return False
    if (handoff.get("phase") or handoff.get("ph")) != "intake":
        return False
    return "inquirer_agent" in {
        str(handoff.get("from_agent") or handoff.get("from") or ""),
        str(handoff.get("to_agent") or handoff.get("to") or ""),
    }


def check_standard_handoff_trace(shared_state: dict) -> GuardResult:
    """Require a real handoff trace for standard MAS projects.

    Lite mode intentionally remains flexible. Standard mode is the governed
    multi-phase workflow, so closing or post-intake operation without any
    handoff evidence is treated as a blocking governance gap.
    """
    if _project_mode(shared_state) != "standard":
        return GuardResult(passed=True)

    workflow = shared_state.get("workflow", {}) or {}
    history = workflow.get("handoff_history", []) or []
    violations: list[dict[str, Any]] = []

    if not history:
        violations.append({
            "invariant": "standard-project-requires-handoffs",
            "detail": (
                "standard MAS projects must record governed handoffs; use "
                "mas prompt/mas ingest or mas run instead of direct state edits"
            ),
            "severity": "block",
        })

    if not any(_is_accepted_inquirer_intake_handoff(h) for h in history):
        violations.append({
            "invariant": "standard-project-requires-inquirer-intake",
            "detail": (
                "standard MAS intake must include an accepted inquirer_agent "
                "handoff before later phase completion or closure"
            ),
            "severity": "block",
        })

    return GuardResult(passed=not violations, violations=violations)


def check_standard_intake_advance(phase: str, mode: str, acting_agent: str) -> GuardResult:
    """Block standard-mode intake advancement by anyone except inquirer_agent."""
    if mode != "standard" or phase != "intake":
        return GuardResult(passed=True)
    if acting_agent == "inquirer_agent":
        return GuardResult(passed=True)
    return GuardResult(
        passed=False,
        violations=[{
            "invariant": "standard-intake-requires-inquirer",
            "detail": (
                f"acting_agent={acting_agent}; standard intake must be ingested "
                "as inquirer_agent"
            ),
            "severity": "block",
        }],
    )


# ---------------------------------------------------------------------------
# Proposal 3a — max_handoffs_per_phase policy
# ---------------------------------------------------------------------------

def check_handoff_count(phase: str, handoff_count: int) -> dict:
    """Evaluate whether the handoff count for *phase* is within policy limits.

    Returns a dict with keys ``status`` (``"ok"``, ``"warn"``, or ``"flag"``)
    and ``message``.
    """
    if handoff_count <= 4:
        return {"status": "ok", "message": ""}
    if handoff_count <= 6:
        return {
            "status": "warn",
            "message": (
                f"Handoff count {handoff_count} exceeds 2x ideal for phase {phase}. "
                "Review necessity."
            ),
        }
    return {
        "status": "flag",
        "message": (
            f"Handoff count {handoff_count} exceeds 3x ideal for phase {phase}. "
            "Governance flag raised — Master acknowledgement required before phase close."
        ),
    }


# ---------------------------------------------------------------------------
# Proposal 3b — stale handoff auto-expire
# ---------------------------------------------------------------------------

def expire_stale_handoffs(
    pending_handoffs: list[dict],
    phase_closing: str,
) -> tuple[list[dict], list[dict]]:
    """Split *pending_handoffs* into those that remain pending and those auto-expired.

    A handoff is auto-expired when its ``status`` is ``"pending"`` and its
    ``phase`` matches *phase_closing*.  Auto-expired entries receive:
      - ``status: "auto_expired"``
      - ``expired_at: <ISO 8601 UTC timestamp>``
      - ``reason: "auto_expired_on_phase_close"``
    """
    now = datetime.now(timezone.utc).isoformat()
    still_pending: list[dict] = []
    auto_expired: list[dict] = []

    for handoff in pending_handoffs:
        if handoff.get("status") == "pending" and handoff.get("phase") == phase_closing:
            expired = dict(handoff)
            expired["status"] = "auto_expired"
            expired["expired_at"] = now
            expired["reason"] = "auto_expired_on_phase_close"
            auto_expired.append(expired)
        else:
            still_pending.append(handoff)

    return still_pending, auto_expired


# ---------------------------------------------------------------------------
# prop-002 — stale delegation: pending handoffs nobody answered
# ---------------------------------------------------------------------------

STALE_DELEGATION_DAYS = 14
_DECISION_TIME_KEYS = ("recorded_at", "timestamp", "decided_at", "created_at", "date")


def _parse_time(value: object) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _pending_status(handoff: dict) -> str:
    acceptance = handoff.get("acceptance")
    if isinstance(acceptance, dict):
        return str(acceptance.get("status") or "")
    return str(handoff.get("acc") or handoff.get("status") or "")


def stale_delegations(
    state: dict,
    now: datetime | None = None,
    max_age_days: int = STALE_DELEGATION_DAYS,
) -> list[dict]:
    """Pending handoffs older than `max_age_days` or older than the latest decision.

    Each entry carries the handoff id, recipient, task text, age in days and the
    number of decisions recorded since the handoff was created.
    """
    now = now or datetime.now(timezone.utc)
    decision_times = []
    for decision in (state.get("decisions", {}) or {}).get("decision_log", []) or []:
        if isinstance(decision, dict):
            for key in _DECISION_TIME_KEYS:
                parsed = _parse_time(decision.get(key))
                if parsed:
                    decision_times.append(parsed)
                    break
    latest_decision = max(decision_times, default=None)
    stale: list[dict] = []
    for handoff in (state.get("workflow", {}) or {}).get("handoff_history", []) or []:
        if _pending_status(handoff) != "pending":
            continue
        created = _parse_time(handoff.get("timestamp") or handoff.get("ts"))
        if created is None:
            continue
        age_days = (now - created).days
        since = sum(1 for t in decision_times if t > created)
        if age_days > max_age_days or (latest_decision and latest_decision > created):
            stale.append({
                "handoff_id": handoff.get("handoff_id") or handoff.get("id"),
                "to_agent": handoff.get("to_agent") or handoff.get("to"),
                "task": handoff.get("task_description") or handoff.get("task") or "",
                "age_days": age_days,
                "decisions_since": since,
            })
    return stale


def format_stale_delegation_block(stale: list[dict]) -> list[str]:
    """Plain-text lines for `mas resume`, `mas status` and CHECKPOINT.md."""
    if not stale:
        return []
    lines = [f"Stale delegation ({len(stale)} pending handoff(s) older than "
             f"{STALE_DELEGATION_DAYS} days or than the latest decision):"]
    for entry in stale:
        lines.append(
            f"  {entry['handoff_id']} to {entry['to_agent']}, {entry['age_days']} days old, "
            f"{entry['decisions_since']} decision(s) since: {entry['task']}"
        )
    lines.append("Complete, expire (`mas pending <project> --expire-older-than <days>`) "
                 "or re-delegate each one.")
    return lines


CADENCE_MAX_DAYS = 60
CADENCE_MAX_HANDOFFS = 150


def cadence_overdue(state: dict, now: datetime | None = None) -> dict | None:
    """prop-005: an active project past 60 days or 150 handoffs with no evaluation.

    An evaluation exists when performance metrics or quality findings are recorded or
    any handoff went to evaluator_agent. Returns days, handoffs and the crossed
    limits, or None when the project is within cadence, closed or already evaluated.
    """
    ci = state.get("core_identity", {}) or {}
    if str(ci.get("status") or "active") != "active":
        return None
    evaluation = state.get("evaluation", {}) or {}
    history = (state.get("workflow", {}) or {}).get("handoff_history", []) or []
    if evaluation.get("performance_metrics") or evaluation.get("quality_findings"):
        return None
    from core.engine.agent_ids import normalize_agent_id

    if any(normalize_agent_id(h.get("to_agent") or h.get("to")) == "evaluator_agent"
           for h in history):
        return None
    created = _parse_time(ci.get("created_at"))
    days = ((now or datetime.now(timezone.utc)) - created).days if created else 0
    crossed = []
    if days > CADENCE_MAX_DAYS:
        crossed.append(f"over {CADENCE_MAX_DAYS} days")
    if len(history) > CADENCE_MAX_HANDOFFS:
        crossed.append(f"over {CADENCE_MAX_HANDOFFS} handoffs")
    if not crossed:
        return None
    return {"days": days, "handoffs": len(history), "crossed": crossed}


def format_cadence_line(overdue: dict | None) -> list[str]:
    """Plain-text line for `mas status`; empty when within cadence."""
    if not overdue:
        return []
    return [f"Cadence: {overdue['days']} days and {overdue['handoffs']} handoffs without an "
            f"evaluation ({' and '.join(overdue['crossed'])}); run an interim evaluation "
            "and trainer pass."]


TRUST_REVIEW_MIN_HANDOFFS = 25
TRUST_REVIEW_MIN_SHARE = 0.20


def _trust_review_rule() -> dict:
    """The thresholds of `trust_tier_policy.trust_review`; the constants are the fallback."""
    try:
        path = _find_repo_root() / "mas" / "policies" / "trust_tier_policy.yaml"
        with open(path, encoding="utf-8") as f:
            return (yaml.safe_load(f) or {}).get("trust_tier_policy", {}).get("trust_review", {}) or {}
    except Exception:
        return {}


def _registry_tiers() -> dict[str, str]:
    from core.engine.capability_registry import CapabilityRegistry

    return {a.get("agent_id"): str(a.get("trust_tier") or "")
            for a in CapabilityRegistry().list_agents() if a.get("agent_id")}


def _settled_trust_reviews(state: dict) -> set[str]:
    settled: set[str] = set()
    for decision in (state.get("decisions", {}) or {}).get("decision_log", []) or []:
        if not isinstance(decision, dict):
            continue
        related = decision.get("related_to") or []
        for item in [related] if isinstance(related, str) else related:
            if isinstance(item, str) and item.startswith("trust-review:"):
                settled.add(item.split(":", 1)[1])
    return settled


def trust_review_due(state: dict, tiers: dict[str, str] | None = None) -> list[dict]:
    """prop-019: provisional (T3) agents that carry a large part of a project's handoffs.

    An agent is due when it received more than 25 handoffs, or more than 20% of the
    project's handoffs once the project has the evidence floor for handoffs of
    `metrics_engine` (a share of three handoffs is no evidence). The tier comes from the
    registry. A decision whose `related_to` holds `trust-review:<agent_id>` settles it.
    It reports only: no tier changes and nothing is blocked (proj-YYYYMMDD-NNN d-010).
    """
    from core.engine.metrics_engine import EVIDENCE_FLOOR_HANDOFFS

    rule = _trust_review_rule()
    min_handoffs = int(rule.get("min_handoffs", TRUST_REVIEW_MIN_HANDOFFS))
    min_share = float(rule.get("min_share", TRUST_REVIEW_MIN_SHARE))
    history = (state.get("workflow", {}) or {}).get("handoff_history", []) or []
    total = len(history)
    counts: dict[str, int] = {}
    for handoff in history:
        agent = handoff.get("to_agent") or handoff.get("to")
        if agent:
            counts[agent] = counts.get(agent, 0) + 1
    tiers = _registry_tiers() if tiers is None else tiers
    settled = _settled_trust_reviews(state)
    due = []
    for agent, count in sorted(counts.items()):
        if not str(tiers.get(agent, "")).startswith("T3") or agent in settled:
            continue
        share = count / total
        if count > min_handoffs or (total >= EVIDENCE_FLOOR_HANDOFFS and share > min_share):
            due.append({"agent_id": agent, "handoffs": count, "total": total,
                        "share": round(share, 2)})
    return due


def format_trust_review_lines(due: list[dict]) -> list[str]:
    return [
        f"Trust review due: {d['agent_id']} (provisional) received {d['handoffs']} of "
        f"{d['total']} handoffs ({round(d['share'] * 100)}%). Record a decision with "
        f"related_to trust-review:{d['agent_id']} once the human has ruled."
        for d in due
    ]


def select_expirable_handoffs(
    handoffs: list[dict],
    older_than_days: int,
    now: datetime | None = None,
) -> list[dict]:
    """Pending handoffs older than `older_than_days`; accepted and completed ones never match."""
    now = now or datetime.now(timezone.utc)
    chosen = []
    for handoff in handoffs:
        if _pending_status(handoff) != "pending":
            continue
        created = _parse_time(handoff.get("timestamp") or handoff.get("ts"))
        if created is not None and (now - created).days >= older_than_days:
            chosen.append(handoff)
    return chosen


# ---------------------------------------------------------------------------
# G1 — execution-entry task-board gate
# (proj-YYYYMMDD-NNN-mas-manual-loop-guardrails)
# ---------------------------------------------------------------------------

def check_execution_entry(
    task_board_data: dict | None,
    *,
    mode: str = "standard",
) -> GuardResult:
    """Guard the transition into the *execution* phase.

    A project must have a materialized task board (>= 1 task) before it enters
    execution — the gap that let proj-YYYYMMDD-NNN cross into execution with an
    empty board. In standard mode an empty board blocks; in lite mode it warns
    only. Pure function (no filesystem) so callers may attempt
    ``TaskBoard.sync_from_execution_plan()`` first and re-check.
    """
    tasks = (task_board_data or {}).get("tasks") or []
    if tasks:
        return GuardResult(passed=True)

    entry = {
        "invariant": "no-execution-without-task-board",
        "detail": (
            "task board has no tasks; populate it (or sync from the execution "
            "plan) before entering execution"
        ),
        "severity": "block",
    }
    if mode == "lite":
        entry["severity"] = "warn"
        return GuardResult(passed=True, warnings=[entry])
    return GuardResult(passed=False, violations=[entry])


# ---------------------------------------------------------------------------
# prop-20261130-001-003 — no execution without an approved plan
# ---------------------------------------------------------------------------

PLAN_APPROVAL_KEYS = ("approval_status", "approval_decision", "approval_date")


def find_plan_file(project_dir: Path) -> Path | None:
    """The execution plan the gate reads: planning/ first, then the legacy execution/."""
    for rel in (Path("planning"), Path("execution")):
        candidate = project_dir / rel / "execution_plan.yaml"
        if candidate.exists():
            return candidate
    return None


def decision_ids_in(shared_state: dict | None, project_dir: Path) -> set[str]:
    """Every decision id of the project: the state, plus decisions/decision_log.yaml.

    A migrated project keeps its log in state and renders the file from it; a project that
    is not migrated has only the file and the state copy. Both are read, so either source
    is enough.
    """
    from core.engine.consistency_check import _decision_ids, _load_yaml

    ids = {str(i) for i in _decision_ids((shared_state or {}).get("decisions", {}))}
    ids |= {str(i) for i in _decision_ids(_load_yaml(project_dir / "decisions" / "decision_log.yaml"))}
    return ids


def project_decision_ids(project_id: str, projects_root: Path | None = None) -> set[str]:
    """`decision_ids_in` for a project named by id; a project with no state yields the file only."""
    from core.engine.shared_state_manager import SharedStateManager

    sm = SharedStateManager(project_id, projects_root=projects_root)
    state = sm.load() if sm.exists() else None
    return decision_ids_in(state, sm.project_dir)


def check_plan_approval(
    project_dir: Path, mode: str, shared_state: dict | None = None
) -> GuardResult:
    """Standard mode enters execution only on a plan that is approved by a recorded decision."""
    if mode == "lite":
        return GuardResult(passed=True)
    invariant = "no-execution-without-approved-plan"

    def refuse(detail: str) -> GuardResult:
        return GuardResult(passed=False, violations=[
            {"invariant": invariant, "detail": detail, "severity": "block"}])

    plan_path = find_plan_file(project_dir)
    if plan_path is None:
        return refuse("no planning/execution_plan.yaml; write the plan, then approve it with "
                      "`mas approve-plan <project> --decision d-NNN`")
    try:
        plan = yaml.safe_load(plan_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        return refuse(f"{plan_path.name} cannot be read: {exc}")
    if not isinstance(plan, dict):
        return refuse(f"{plan_path.name} is not a mapping")
    status = str(plan.get("approval_status") or "").strip()
    if status != "approved":
        return refuse(f"the execution plan reads approval_status '{status or 'absent'}', not "
                      "'approved'; the master approves it with "
                      "`mas approve-plan <project> --decision d-NNN`")
    decision = str(plan.get("approval_decision") or "").strip()
    if not decision:
        return refuse("the execution plan is approved but names no approval_decision")
    if decision not in decision_ids_in(shared_state, project_dir):
        return refuse(f"approval_decision {decision} is not in the decision log of this project")
    return GuardResult(passed=True)


def _top_level_lines(lines: list[str], key: str) -> list[int]:
    return [i for i, line in enumerate(lines) if re.match(rf"{re.escape(key)}[ \t]*:", line)]


_QUOTED = re.compile(r"""\s*(?:"(?:[^"\\]|\\.)*"|'(?:[^']|'')*')""")


def _replace_value(line: str, value: str) -> str:
    """The line with its value replaced; the spacing, the comment after it and the line ending stay."""
    cr = "\r" if line.endswith("\r") else ""
    body = line[: len(line) - len(cr)]
    colon = body.index(":") + 1
    rest = body[colon:]
    lead = rest[: len(rest) - len(rest.lstrip(" \t"))] or " "
    quoted = _QUOTED.match(rest)
    if quoted:
        tail = rest[quoted.end():]
    else:
        hash_at = re.search(r"[ \t]+#", rest)
        tail = rest[hash_at.start():] if hash_at else ""
    return f"{body[:colon]}{lead}{value}{tail}{cr}"


def approve_plan(
    project_dir: Path, decision_id: str, known_decisions: set[str], today: str | None = None
) -> Path:
    """Write approval_status, approval_decision and approval_date into the plan file.

    Every other byte stays, including comments and line endings. Refuses (ValueError, file
    untouched) an unknown decision, a missing plan, a key that occurs twice at the top level,
    and any edit that would change another key. An absent key is appended at the end.
    """
    if decision_id not in known_decisions:
        raise ValueError(f"decision {decision_id} is not in the decision log of this project")
    path = find_plan_file(project_dir)
    if path is None:
        raise ValueError("no execution_plan.yaml in planning/ or execution/")
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
        bom = "\ufeff" if text.startswith("\ufeff") else ""
        text = text[len(bom):]
        before = yaml.safe_load(text)
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ValueError(f"{path.name} cannot be read as YAML: {' '.join(str(exc).split())}") from exc
    if not isinstance(before, dict):
        raise ValueError(f"{path.name} is not a mapping")
    eol = "\r\n" if "\r\n" in text else "\n"
    lines = text.split("\n")
    values = {"approval_status": "approved", "approval_decision": decision_id,
              "approval_date": today or datetime.now(timezone.utc).date().isoformat()}
    appended: list[str] = []
    for key, value in values.items():
        found = _top_level_lines(lines, key)
        if len(found) > 1:
            raise ValueError(f"{key} occurs {len(found)} times in {path.name}; keep one and retry")
        if found:
            lines[found[0]] = _replace_value(lines[found[0]], value)
        else:
            appended.append(f"{key}: {value}")
    out = "\n".join(lines)
    if appended:
        out += ("" if out.endswith("\n") or not out else eol) + eol.join(appended) + eol
    after = yaml.safe_load(out)
    expected = {**before, **{k: v for k, v in values.items()}}
    if not isinstance(after, dict) or {k: str(v) for k, v in after.items()} != {
        k: str(v) for k, v in expected.items()
    }:
        raise ValueError(f"{path.name} cannot be edited safely; approve it by hand")
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes((bom + out).encode("utf-8"))
    os.replace(tmp, path)
    return path


def check_intake_complete(mode: str, project_dir: Path,
                          shared_state: dict | None) -> GuardResult:
    """Refuse to leave or close from intake while a required intake field is missing."""
    from core.engine.intake_checker import NONE_ANSWERS, missing_intake_fields

    missing = missing_intake_fields(mode, shared_state or {}, project_dir)
    if not missing:
        return GuardResult(passed=True)
    hint = ("Record each in project_definition (scope lists: scope.inclusions and "
            "scope.exclusions), in project_definition.clarified_specification, or under "
            "'specification:' in intake/clarified_spec.yaml")
    none_ok = [name for name in missing if name in NONE_ANSWERS]
    if none_ok:
        hint += f"; write 'none' where there is nothing to state for {', '.join(none_ok)}"
    finding = f"missing intake fields: {', '.join(missing)}"
    return GuardResult(passed=False, violations=[{
        "invariant": "intake-fields-incomplete",
        "finding": finding,
        "hint": hint,
        "detail": f"{finding}. {hint}",
        "severity": "block",
    }])


def intake_close_findings(shared_state: dict, project_dir: Path) -> list:
    """The intake gate as close preflight findings, for a project still in intake."""
    from core.engine.close_preflight import Finding

    if (shared_state.get("core_identity") or {}).get("current_phase") != "intake":
        return []
    gate = check_intake_complete(_project_mode(shared_state), project_dir, shared_state)
    return [Finding(v["invariant"], v["finding"], v["hint"]) for v in gate.violations]


def check_phase_transition(
    *,
    phase: str,
    target_phase: str,
    mode: str,
    project_dir: Path,
    task_board_data: dict | None = None,
    shared_state: dict | None = None,
    check_artifacts: bool = True,
) -> GuardResult:
    """Apply the shared exit-artifact, intake, plan-approval and execution-entry contract.

    The autonomous loop writes a phase's documents after it advances, so it passes
    check_artifacts=False; every other rule is the same for both paths.
    """
    if check_artifacts:
        artifact_result = LifecycleGuard().check_phase_artifacts(phase, project_dir)
        violations = list(artifact_result.violations)
        warnings = list(artifact_result.warnings)
    else:
        violations, warnings = [], []
    if phase == "intake":
        violations.extend(check_intake_complete(mode, project_dir, shared_state).violations)
    if target_phase == "execution":
        for result in (
            check_plan_approval(project_dir, mode, shared_state),
            check_execution_entry(task_board_data, mode=mode),
        ):
            violations.extend(result.violations)
            warnings.extend(result.warnings)
    return GuardResult(
        passed=not violations,
        violations=violations,
        warnings=warnings,
    )
