"""
Metrics Engine
Pure scoring functions for project and agent evaluation.
All functions take structured data (dicts/lists from shared state or
task board) and return numeric scores or structured results.

Minimum metrics for v1 (from expert answers):
  - goal_achievement              (0-100)
  - acceptance_criteria_pass_rate (0-100)
  - handoff_acceptance_rate       (0-100)
  - documentation_completeness    (0-100)
  - boundary_violation_count      (integer)

Additional v1 metrics:
  - scope_adherence               (0-100)
  - task_completion_rate          (0-100)
  - decision_quality              (0-100)
  - phase_efficiency              (dict of phase→ratio)

Usage as library:
    from core.engine.metrics_engine import MetricsEngine
    engine = MetricsEngine()
    score = engine.score_goal_achievement(success_criteria, task_outcomes)

Usage as CLI:
    uv run python -m core.engine.metrics_engine score-project --project-id proj-001
    uv run python -m core.engine.metrics_engine score-agent  --project-id proj-001 --agent-id hr_agent
    uv run python -m core.engine.metrics_engine report       --project-id proj-001 [--save]
"""

import sys
import json
import logging
import argparse
import copy
import re
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path

if __package__ in (None, ""):  # run as a file path: make `core` importable
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import yaml  # noqa: E402

from core.engine.agent_ids import normalize_agent_id  # noqa: E402
from core.paths import mas_root, repo_root  # noqa: E402
from core.utils.token_counter import TokenCounter  # noqa: E402

_token_counter = TokenCounter()

ROOT = mas_root()

try:
    from core.db import append_event as _append_event
except Exception:
    _append_event = None  # type: ignore

logger = logging.getLogger(__name__)

# --- evaluation_policy.yaml is the single source of truth for weights/thresholds ---
_EVAL_POLICY_PATH = ROOT / "policies" / "evaluation_policy.yaml"
_POLICY_CACHE: dict | None = None


def _load_eval_policy() -> dict:
    """Load (and cache) evaluation_policy.yaml → evaluation_policy block. {} on failure."""
    global _POLICY_CACHE
    if _POLICY_CACHE is None:
        try:
            with open(_EVAL_POLICY_PATH, encoding="utf-8") as f:
                _POLICY_CACHE = (yaml.safe_load(f) or {}).get("evaluation_policy", {}) or {}
        except Exception:
            _POLICY_CACHE = {}
    return _POLICY_CACHE


def _project_metric_weights() -> dict:
    return _load_eval_policy().get("project_metric_weights", {}) or {}


def _agent_metric_weights() -> dict:
    return _load_eval_policy().get("agent_evaluation", {}).get("metric_weights", {}) or {}


# Thresholds: policy is source of truth; module constants are the documented fallback.
_AGENT_EVAL = _load_eval_policy().get("agent_evaluation", {})
EXEMPLARY_THRESHOLD = float(_AGENT_EVAL.get("exemplary_threshold", 90.0))  # flag exemplary
PROBATION_THRESHOLD = float(_AGENT_EVAL.get("probation_threshold", 60.0))  # recommend probation

# prop-007: version of the governance metric, stated in every report it feeds, so a
# re-scored past project is never compared silently against an earlier score.
_GOVERNANCE = _load_eval_policy().get("governance_compliance", {}) or {}
METRIC_VERSION = int(_GOVERNANCE.get("metric_version", 2))
VIOLATION_PENALTY = float(_GOVERNANCE.get("violation_penalty", 7.5))
WARNING_PENALTY = float(_GOVERNANCE.get("warning_penalty", 2.5))
_FLOOR = _AGENT_EVAL.get("evidence_floor", {}) or {}
EVIDENCE_FLOOR_TASKS = int(_FLOOR.get("tasks", 5))
EVIDENCE_FLOOR_HANDOFFS = int(_FLOOR.get("handoffs", 10))


# ---------------------------------------------------------------------------
# Canonical decision-record fields (p-005)
# ---------------------------------------------------------------------------
# The fields score_decision_quality awards points for, and the single source of
# those names. The scorer below reads this table, and so does the authoring-time
# gate in SharedStateManager.append (plus ResponseParser and the consistency
# check), so a rename here reaches every site instead of leaving the gate and
# the scorer to disagree about what a complete decision record is.
#
# Each entry is (accepted_names, points). An entry scores when ANY of its names
# carries a truthy value, so ("decision_id", "description") is one requirement
# either name satisfies. The first name is the one a report asks an author for.
DECISION_QUALITY_FIELDS: tuple[tuple[tuple[str, ...], int], ...] = (
    (("decision_id", "description"), 2),
    (("rationale",), 20),
    (("alternatives_considered",), 20),
    (("related_to",), 20),
)

# 62 with the table above: the denominator score_decision_quality reports.
DECISION_QUALITY_MAX_POINTS: int = sum(pts for _, pts in DECISION_QUALITY_FIELDS)


def decision_quality_points(decision) -> int:
    """Points score_decision_quality awards one decision record (0 for a non-dict)."""
    if not isinstance(decision, dict):
        return 0
    return sum(
        pts
        for names, pts in DECISION_QUALITY_FIELDS
        if any(decision.get(name) for name in names)
    )


def missing_decision_fields(decision) -> list[str]:
    """Canonical field names a decision record does not carry, in table order.

    A requirement several names satisfy reports its first name, which is the one
    to add. An empty list means the record scores DECISION_QUALITY_MAX_POINTS.
    A non-dict record is missing everything.
    """
    if not isinstance(decision, dict):
        return [names[0] for names, _ in DECISION_QUALITY_FIELDS]
    return [
        names[0]
        for names, _ in DECISION_QUALITY_FIELDS
        if not any(decision.get(name) for name in names)
    ]


def _weighted_average(metric_results: list, weights: dict) -> float:
    """Weighted mean of applicable metric scores. Metrics absent from `weights`
    default to weight 1.0. not_applicable metrics are excluded. Equal-weight
    behaviour is preserved when no weights are configured."""
    applicable = [m for m in metric_results if m.mode != "not_applicable"]
    if not applicable:
        return 0.0
    total_w = 0.0
    acc = 0.0
    for m in applicable:
        w = float(weights.get(m.metric, 1.0))
        acc += m.score * w
        total_w += w
    return acc / total_w if total_w else 0.0


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class MetricResult:
    metric: str
    score: float              # 0-100; -1.0 when mode='not_applicable'
    evidence: str
    findings: str
    exemplary: bool = False   # True if score > EXEMPLARY_THRESHOLD
    breakdown: dict = field(default_factory=dict)  # optional detailed data
    mode: str = "live"        # 'live' | 'not_applicable' (excluded from average)


@dataclass
class AgentEvaluation:
    agent_id: str
    metrics: list             # list[MetricResult]
    overall_score: float
    strengths: list
    issues: list
    recommendations: list
    exemplary: bool = False   # True if overall_score > EXEMPLARY_THRESHOLD
    recommend_probation: bool = False
    evidence_note: str = ""   # "insufficient evidence ..." when below the floor

    def to_dict(self) -> dict:
        return {
            "agent_id": self.agent_id,
            "metrics": [
                {
                    "metric": m.metric,
                    "score": round(m.score, 2),
                    "evidence": m.evidence,
                    "findings": m.findings,
                    "exemplary": m.exemplary,
                }
                for m in self.metrics
            ],
            "overall_score": round(self.overall_score, 2),
            "strengths": self.strengths,
            "issues": self.issues,
            "recommendations": self.recommendations,
            "exemplary": self.exemplary,
            "recommend_probation": self.recommend_probation,
            "evidence_note": self.evidence_note,
        }


@dataclass
class EvaluationReport:
    report_id: str
    project_id: str
    timestamp: str
    evaluator: str
    project_metrics: list         # list[MetricResult]
    agent_evaluations: list       # list[AgentEvaluation]
    systemic_findings: dict
    recommendations: dict
    overall_project_score: float
    # Advisory communication-efficiency dimension (policy weight 0.5; never affects
    # the core score or governance — surfaces token/payload/context efficiency).
    communication_efficiency: dict = field(default_factory=dict)
    metric_version: int = METRIC_VERSION
    # One entry per evaluation_policy.yaml score_caps item: applied or not, with its inputs.
    score_caps: list = field(default_factory=list)
    # prop-015: reliability_verdicts() of the handoff history; no score depends on it.
    reliability_verdicts: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "report_id": self.report_id,
            "metric_version": self.metric_version,
            "project_id": self.project_id,
            "timestamp": self.timestamp,
            "evaluator": self.evaluator,
            "overall_project_score": round(self.overall_project_score, 2),
            "project_metrics": [
                {
                    "metric": m.metric,
                    "score": round(m.score, 2),
                    "evidence": m.evidence,
                    "findings": m.findings,
                    "exemplary": m.exemplary,
                    "mode": m.mode,
                }
                for m in self.project_metrics
            ],
            "agent_evaluations": [a.to_dict() for a in self.agent_evaluations],
            "systemic_findings": self.systemic_findings,
            "recommendations": self.recommendations,
            "communication_efficiency": self.communication_efficiency,
            "score_caps": self.score_caps,
            "reliability_verdicts": self.reliability_verdicts,
        }


# ---------------------------------------------------------------------------
# MetricsEngine
# ---------------------------------------------------------------------------


def _agent(name):
    """The canonical id when a stored name is an agent's; any other value as stored."""
    if not isinstance(name, str):
        return name
    names = _NAMES.get()
    if names is not None and name in names:
        return names[name]
    found = normalize_agent_id(name)
    known = re.fullmatch(r"\w+", found) and (repo_root() / "agents" / f"{found}.md").is_file()
    result = found if known else name
    if names is not None:
        names[name] = result
    return result


# The answers of `_agent` during one scoring call. Looking for the agent file each time cost
# seconds on a long history; nothing is kept after the call, so a new agent file is seen.
_NAMES: ContextVar[dict | None] = ContextVar("mas_agent_names", default=None)


def _names_once(function):
    @wraps(function)
    def run(*args, **kwargs):
        if _NAMES.get() is not None:
            return function(*args, **kwargs)
        token = _NAMES.set({})
        try:
            return function(*args, **kwargs)
        finally:
            _NAMES.reset(token)

    return run


@_names_once
def governance_events(shared_state: dict, project_dir: Path | None = None) -> list[dict]:
    """Bypass-type events the recorded write rejections never saw (prop-007).

    Three sources: `user_authorized_bypass` decisions and `override` lines in the
    project's `logs/dispatch_guard.log` (severity "warning", so honest logging stays
    cheaper than silence); `block` lines in that log and handoffs ingest created
    without an accepted dispatch receipt (severity "violation"). Path errors live in
    `_meta.path_errors` and are not read here.
    """
    from core.engine.dispatch_guard import BYPASS_SOURCE

    events = []
    for d in (shared_state.get("decisions") or {}).get("decision_log") or []:
        if isinstance(d, dict) and d.get("source") == BYPASS_SOURCE:
            events.append({
                "kind": "bypass_decision", "severity": "warning",
                "agent_id": _agent(
                    d.get("made_by") or d.get("agent_id") or "master_orchestrator"),
                "ref": str(d.get("decision_id") or d.get("id") or "")})
    log = project_dir / "logs" / "dispatch_guard.log" if project_dir else None
    if log and log.is_file():
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.split()
            if len(parts) < 3 or parts[1] not in ("block", "override"):
                continue
            agent = next((p[6:] for p in parts if p.startswith("agent=")), "unknown")
            events.append({
                "kind": "guard_" + parts[1],
                "severity": "violation" if parts[1] == "block" else "warning",
                "agent_id": _agent(agent), "ref": parts[0]})
    events.extend(receiptless_ingests(shared_state))
    return events


@_names_once
def receiptless_ingests(shared_state: dict) -> list[dict]:
    """Violation events for handoffs ingest created without an accepted receipt.

    Attributed to the launching agent (`from_agent`, the parent-side master), because
    the missing self-dispatch is the launcher's gap, not the worker's.
    """
    found = []
    for h in (shared_state.get("workflow") or {}).get("handoff_history") or []:
        verification = (h.get("payload") or {}).get("dispatch_verification")
        if isinstance(verification, dict) and not verification.get("accepted"):
            found.append({
                "kind": "receiptless_ingest", "severity": "violation",
                "agent_id": _agent(
                    h.get("from_agent") or h.get("from") or "master_orchestrator"),
                "ref": str(h.get("handoff_id") or h.get("id") or "")})
    return found


# The title manual_loop gave a delegation record before records carried payload.record_kind.
_DELEGATION_RECORD = re.compile(r"\s*Delegated to \S+ \(requested by .+ during .+\)\s*", re.S)


def _is_delegation_record(handoff: dict) -> bool:
    """A delegation record names itself in payload.record_kind; the old title also counts.

    The text alone is not enough: a work item may begin with "Delegated to".
    """
    payload = handoff.get("payload")
    if isinstance(payload, dict) and payload.get("record_kind") == "delegation":
        return True
    return bool(_DELEGATION_RECORD.match(str(handoff.get("task_description") or "")))

@_names_once
def reliability_verdicts(handoff_history: list) -> dict:
    """Reliability rounds as the handoff payloads record them (prop-015); no kit is opened.

    `without_verdict` names the replies with no pass or fail: a record from
    reliability_engineer, or an ingest recorded for it. Delegations are not replies.
    """
    rounds: list[dict] = []
    missing: list[str] = []
    for h in handoff_history:
        replied = _agent(h.get("from_agent")) == "reliability_engineer"
        if not (replied or _agent(h.get("to_agent")) == "reliability_engineer"):
            continue
        payload = h.get("payload") or {}
        verdict = str(payload.get("verdict") or "").lower()
        if verdict in ("pass", "fail"):
            rounds.append({"handoff_id": h.get("handoff_id"), "verdict": verdict,
                           **{k: payload.get(k) for k in ("defects", "rechecked", "kit")}})
        elif not _is_delegation_record(h) and (replied or "dispatch_verification" in payload):
            missing.append(h.get("handoff_id"))
    return {
        "passed": sum(r["verdict"] == "pass" for r in rounds),
        "failed": sum(r["verdict"] == "fail" for r in rounds),
        "without_verdict": missing,
        "kits": sorted({str(r["kit"]) for r in rounds if r["kit"]}),
        "rounds": rounds,
    }


CRITERION_STATUSES = ("met", "partial", "unmet", "superseded")


def criterion_status(criterion: dict) -> str:
    """A criterion's status: met, partial, unmet or superseded.

    Legacy criteria carry only the boolean ``met`` and default to met or unmet;
    supersession is never guessed from it (prop-008).
    """
    status = str(criterion.get("status") or "").strip().lower()
    if status == "superseded_in_part":
        return "partial"
    if status in CRITERION_STATUSES:
        return status
    return "met" if criterion.get("met") is True else "unmet"


def _superseded_line(decision_ids: list[str]) -> str:
    return f" Superseded and excluded: {', '.join(decision_ids)}." if decision_ids else ""


def _superseding_ids(entries: list) -> list[str]:
    """Decision ids behind the superseded or partial criteria, in first-seen order."""
    ids = [str(e["superseded_by"]) for e in entries
           if isinstance(e, dict) and e.get("superseded_by")
           and criterion_status(e) in ("superseded", "partial")]
    return list(dict.fromkeys(ids))


def evaluate_score_caps(project_metrics: list, handoff_history: list) -> list[dict]:
    """Evaluate every policy `score_caps` entry; return one record per entry.

    Each record has id, applied, evaluated, ceiling, finding, reason and inputs. A cap
    that cannot be evaluated says why and is never applied (no cap on a guess).
    TP-007 reads the per-phase score of phase_efficiency for a handoff phase whose name
    is one of the entry's `phase_names`; the lifecycles have no such phase of their own
    (lite: intake, execution, closed), so most projects record "not evaluated".
    """
    records = []
    for cap in _load_eval_policy().get("score_caps", []) or []:
        rec = {"id": cap.get("id"), "applied": False, "evaluated": False,
               "ceiling": cap.get("overall_score_ceiling"), "finding": cap.get("finding"),
               "reason": "", "inputs": {}}
        if cap.get("id") != "TP-007-verification-efficiency":
            rec["reason"] = "not evaluated: no evaluator for this cap id"
            records.append(rec)
            continue
        names = [str(n).lower() for n in cap.get("phase_names") or ("verification", "test")]
        threshold = float(cap.get("phase_efficiency_below", 75))
        phases = {str(h.get("phase", "")).lower() for h in handoff_history}
        found = sorted(p for p in phases if p in names)
        pe = next((m for m in project_metrics if m.metric == "phase_efficiency"), None)
        scores = (pe.breakdown.get("phase_scores") if pe else None) or {}
        scores = {p: v for p, v in scores.items() if str(p).lower() in names}
        rec["inputs"] = {"phase_names": names, "threshold": threshold,
                         "handoff_phases_found": found, "phase_scores": scores}
        if not scores:
            rec["reason"] = ("not evaluated: no handoff phase is named "
                             f"{' or '.join(names)}; no phase is guessed to be the verification phase")
        else:
            rec["evaluated"] = True
            low = {p: v for p, v in scores.items() if v < threshold}
            rec["applied"] = bool(low)
            rec["reason"] = (f"phase_efficiency {low} below {threshold:g}" if low
                             else f"phase_efficiency {scores} not below {threshold:g}")
        records.append(rec)
    return records


class MetricsEngine:
    """
    Computes evaluation metrics from project and agent data.
    All methods are pure (no I/O) — they take data, return scores.
    """

    # ------------------------------------------------------------------
    # Project-level metrics
    # ------------------------------------------------------------------

    def score_goal_achievement(
        self,
        success_criteria: list,
        completed_task_descriptions: list,
        task_expected_outputs: list[str] | None = None,
        superseded_by: list[str] | None = None,
    ) -> MetricResult:
        """
        Score 0-100 based on how many success criteria are evidenced
        in completed tasks.

        Heuristic: for each success criterion, check if any completed
        task description OR expected_output mentions keywords from that criterion.
        Score = matched / total * 100.
        If no success criteria defined: score = 50 (unknown).
        """
        if not success_criteria:
            return MetricResult(
                metric="goal_achievement",
                score=50.0,
                evidence="No success criteria defined in specification",
                findings="Cannot assess goal achievement without success criteria",
            )

        # Combine descriptions and expected outputs into a single searchable corpus
        all_searchable = list(completed_task_descriptions)
        if task_expected_outputs:
            all_searchable.extend(task_expected_outputs)

        matched = 0
        evidence_parts = []

        for criterion in success_criteria:
            criterion_lower = criterion.lower()
            keywords = [w for w in criterion_lower.split() if len(w) > 4]
            if not keywords:
                keywords = [criterion_lower]

            # Check if any completed task or expected output covers this criterion
            covered = any(
                any(kw in text.lower() for kw in keywords)
                for text in all_searchable
            )
            if covered:
                matched += 1
                evidence_parts.append(f"✓ '{criterion[:60]}'")
            else:
                evidence_parts.append(f"✗ '{criterion[:60]}' — no matching task")

        score = matched / len(success_criteria) * 100.0

        return MetricResult(
            metric="goal_achievement",
            score=score,
            evidence=(f"{matched}/{len(success_criteria)} criteria evidenced in completed tasks"
                      + _superseded_line(superseded_by or [])),
            findings="; ".join(evidence_parts),
            exemplary=score > EXEMPLARY_THRESHOLD,
        )

    def score_acceptance_criteria_pass_rate(
        self,
        total_criteria: int,
        passed_criteria: int,
        superseded_by: list[str] | None = None,
    ) -> MetricResult:
        """Pass rate over the criteria still owed; the caller leaves superseded ones out."""
        if total_criteria == 0:
            return MetricResult(
                metric="acceptance_criteria_pass_rate",
                score=50.0,
                evidence="No acceptance criteria defined",
                findings="Cannot assess pass rate without acceptance criteria",
            )

        score = passed_criteria / total_criteria * 100.0
        return MetricResult(
            metric="acceptance_criteria_pass_rate",
            score=score,
            evidence=f"{passed_criteria}/{total_criteria} acceptance criteria passed",
            findings=(
                f"Pass rate: {score:.1f}%. "
                + ("All criteria met." if score == 100.0
                   else f"{total_criteria - passed_criteria} criteria not met.")
                + _superseded_line(superseded_by or [])
            ),
            exemplary=score > EXEMPLARY_THRESHOLD,
        )

    def score_scope_adherence(
        self,
        planned_task_count: int,
        completed_task_count: int,
        blocked_task_count: int,
        failed_task_count: int,
        over_effort_task_count: int,
    ) -> MetricResult:
        if planned_task_count == 0:
            return MetricResult(
                metric="scope_adherence",
                score=50.0,
                evidence="No tasks planned",
                findings="Cannot assess scope adherence without tasks",
            )

        completion_rate = completed_task_count / planned_task_count * 100.0
        deductions = (blocked_task_count + failed_task_count) * 10
        deductions += over_effort_task_count * 5
        score = max(0.0, completion_rate - deductions)

        findings_parts = [f"Task completion rate: {completion_rate:.1f}%"]
        if blocked_task_count:
            findings_parts.append(f"{blocked_task_count} blocked (−{blocked_task_count * 10}pts)")
        if failed_task_count:
            findings_parts.append(f"{failed_task_count} failed (−{failed_task_count * 10}pts)")
        if over_effort_task_count:
            findings_parts.append(f"{over_effort_task_count} over-effort (−{over_effort_task_count * 5}pts)")

        return MetricResult(
            metric="scope_adherence",
            score=score,
            evidence=f"{completed_task_count}/{planned_task_count} tasks completed",
            findings="; ".join(findings_parts),
            exemplary=score > EXEMPLARY_THRESHOLD,
        )

    def score_documentation_completeness(self, project_dir: Path,
                                         shared_state: dict | None = None) -> MetricResult:
        # ip-drift-002: lite-mode projects (intake → execution → closed) never run the
        # specification/planning phases, so the planning artifacts below cannot exist.
        # Scoring them as "missing" unfairly floors the metric to ~0. In lite mode, only
        # require the artifacts that lite projects actually produce; planning artifacts
        # become recommended (credited if present, not penalized if absent).
        mode = "standard"
        if shared_state:
            mode = (shared_state.get("workflow", {}) or {}).get("mode", "standard")
        if mode == "lite":
            required = [
                # artifact_contracts.yaml requires original_brief.md; older lite projects wrote brief.md
                (("intake/original_brief.md", "intake/brief.md"), "Project brief"),
            ]
        else:
            required = [
                ("intake/clarified_spec.yaml", "Clarified specification"),
                ("planning/product_plan.yaml", "Product plan"),
                # ip-skill-001: the orchestrator phase gate writes planning/execution_plan.yaml;
                # accept it there or at the legacy execution/ path so a correctly-placed plan is
                # not scored as missing.
                (("planning/execution_plan.yaml", "execution/execution_plan.yaml"), "Execution plan"),
            ]
        # ip-005: credit post-planning artifacts (+5 pts each, capped at 20 total)
        # The evaluation run writes evaluation_report.yaml and project_evaluation.yaml
        # (save_report), so they are not credited: a second run on an unchanged project
        # must give the first run's score. PROJECT_SUMMARY.md is written at close, so a
        # project scored before its close may lack it. The scribe writes the phase summary
        # at the project root; execution/ is accepted too.
        recommended = [
            ("review/quality_review.md", "Quality review"),
            (("PROJECT_SUMMARY.md", "project_summary.yaml"), "Project summary"),
            (("execution_phase_summary.yaml", "execution/execution_phase_summary.yaml"),
             "Execution phase summary"),
            ("lessons_learned.yaml", "Lessons learned"),
        ]

        required_present = 0
        recommended_present = 0
        evidence_parts = []

        # project_dir may not exist for DB-backed projects that store state in SQLite only
        if not project_dir.exists():
            return MetricResult(
                metric="documentation_completeness",
                score=50.0,
                evidence="Project directory not found on filesystem (DB-backed project)",
                findings="Cannot assess filesystem documentation for DB-backed projects. Score defaulted to 50.",
            )

        for rel_path, label in required:
            candidates = (rel_path,) if isinstance(rel_path, str) else tuple(rel_path)
            exists = any((project_dir / p).exists() for p in candidates)
            if exists:
                required_present += 1
                evidence_parts.append(f"+ {label}")
            else:
                evidence_parts.append(f"- {label} (required)")

        for rel_path, label in recommended:
            candidates = (rel_path,) if isinstance(rel_path, str) else tuple(rel_path)
            exists = any((project_dir / p).exists() for p in candidates)
            if exists:
                recommended_present += 1
                evidence_parts.append(f"+ {label} (recommended)")

        req_score = required_present / len(required) * 80.0 if required else 80.0
        # +5 pts per recommended doc, capped at 20
        rec_score = min(recommended_present * 5.0, 20.0)
        score = req_score + rec_score

        return MetricResult(
            metric="documentation_completeness",
            score=score,
            evidence=f"{required_present}/{len(required)} required docs present",
            findings="; ".join(evidence_parts),
            exemplary=score > EXEMPLARY_THRESHOLD,
        )

    def score_phase_efficiency(
        self,
        handoff_history: list,
    ) -> MetricResult:
        """
        Measures phase efficiency by penalizing REWORK, not delegation volume.

        Per phase, the handoff budget is ``max(2, distinct task descriptions)``:
        a phase that delegates N distinct tasks is expected to need ~N handoffs
        (the Claude Code manual one-handoff-per-task pattern), or the canonical 2
        (one out, one back) when task descriptions are absent. Only handoffs
        beyond that budget — repeated/rework handoffs for the same task — count
        as 'extra' at -5 pts each. Min: 0.

        A delegation record (payload.record_kind "delegation"; before that, the title
        "Delegated to X (requested by Y during Z)") is the launch of a task, not
        rework of one: it is left out of the count. The
        findings state the rework with and without those records.
        """
        if not handoff_history:
            return MetricResult(
                metric="phase_efficiency",
                score=100.0,
                evidence="No handoffs",
                findings="No handoffs to assess.",
            )

        def rework(records: list) -> tuple[int, dict, list]:
            phases: dict[str, list] = {}
            for h in records:
                phases.setdefault(h.get("phase", "unknown"), []).append(h)
            extra_by_phase, notes = {}, []
            for phase, handoffs in phases.items():
                distinct = len({
                    (h.get("task_description") or "").strip().lower() for h in handoffs
                })
                extra = max(0, len(handoffs) - max(2, distinct))
                extra_by_phase[phase] = extra
                if extra > 0:
                    notes.append(
                        f"{phase}: {len(handoffs)} handoffs, {distinct} distinct "
                        f"task(s) (+{extra} rework)"
                    )
            return sum(extra_by_phase.values()), extra_by_phase, notes

        kept = [h for h in handoff_history if not _is_delegation_record(h)]
        delegations = len(handoff_history) - len(kept)
        total_extra, extra_by_phase, findings_parts = rework(kept)
        with_delegations = rework(handoff_history)[0] if delegations else total_extra

        score = max(0.0, 100.0 - total_extra * 5.0)
        findings = "; ".join(findings_parts) if findings_parts else "All phases efficient."
        if delegations:
            findings += (f" Rework handoffs: {total_extra} without the {delegations} "
                         f"delegation record(s), {with_delegations} with them.")

        return MetricResult(
            metric="phase_efficiency",
            score=round(score, 1),
            evidence=f"phases={len(extra_by_phase)}, rework_handoffs={total_extra}",
            findings=findings,
            breakdown={
                "rework_without_delegations": total_extra,
                "rework_with_delegations": with_delegations,
                "delegation_records": delegations,
                "phase_scores": {p: max(0.0, 100.0 - e * 5.0)
                                 for p, e in extra_by_phase.items()},
            },
        )

    def score_decision_quality(
        self,
        decision_log: list,
    ) -> MetricResult:
        """
        Quality of recorded decisions.
        Base: 50 if no decisions.
        Per decision: the points DECISION_QUALITY_FIELDS awards (+2 documented,
        +20 rationale, +20 alternatives_considered, +20 related_to).
        Score = 50 + average(per_decision_scores) / 2.
        """
        if not decision_log:
            return MetricResult(
                metric="decision_quality",
                score=50.0,
                evidence="No decisions recorded",
                findings="Cannot assess without decision log.",
            )

        total_pts = sum(decision_quality_points(d) for d in decision_log)

        avg = total_pts / len(decision_log)
        score = min(100.0, 50.0 + avg / 2.0)

        return MetricResult(
            metric="decision_quality",
            score=round(score, 1),
            evidence=f"{len(decision_log)} decisions; avg quality={avg:.1f}",
            findings=(
                f"Avg decision quality score: {avg:.1f}/"
                f"{DECISION_QUALITY_MAX_POINTS}. Target: >40."
            ),
            exemplary=score > EXEMPLARY_THRESHOLD,
        )

    # score_global_graph_contribution was retired (P8, proj-YYYYMMDD-NNN): the
    # graph_memory subsystem was removed in proj-008 and cross-project memory now
    # uses the SQL-backed path (episodic.db + agent_graph tables). The metric was
    # orphaned (never invoked) and is gone — no graph-named metric remains.

    def _collect_outcome_evidence(self, shared_state: dict) -> list[str]:
        """Return explicit verification/performance evidence for project outcomes."""
        evidence: list[str] = []

        capability = shared_state.get("capability", {})
        evaluation = shared_state.get("evaluation", {})

        for item in capability.get("verification_results", []) or []:
            if isinstance(item, dict):
                status = item.get("status") or item.get("result") or "recorded"
                target = item.get("target") or item.get("artifact") or item.get("name") or "verification"
                evidence.append(f"verification:{target}:{status}")
            elif item:
                evidence.append(f"verification:{item}")

        for item in evaluation.get("performance_metrics", []) or []:
            if isinstance(item, dict):
                metric = item.get("metric") or item.get("name") or "metric"
                score = item.get("score")
                if score is None:
                    evidence.append(f"performance:{metric}")
                else:
                    evidence.append(f"performance:{metric}:{score}")
            elif item:
                evidence.append(f"performance:{item}")

        # imp-005: acceptance criteria recorded as met *with evidence* are explicit
        # outcome evidence. This is the documented shape (mas/AGENTS.md):
        #   sm.append(..., "acceptance_criteria", {"criterion": ..., "met": True, "evidence": ...})
        # An entry without a non-empty `evidence` does NOT count (forces real evidence).
        project_definition = shared_state.get("project_definition", {})
        for ac in project_definition.get("acceptance_criteria", []) or []:
            if not isinstance(ac, dict) or ac.get("met") is not True:
                continue
            ev = str(ac.get("evidence") or "").strip()
            if ev:
                crit = str(ac.get("criterion") or ac.get("description") or "acceptance")[:60]
                evidence.append(f"acceptance:{crit}:{ev[:80]}")

        return evidence

    def _evidence_required_metric(
        self,
        metric: str,
        evidence_sources: list[str],
        reason: str,
    ) -> MetricResult:
        """Return a not_applicable metric when outcome evidence is missing."""
        evidence = "; ".join(evidence_sources[:5]) if evidence_sources else "No explicit outcome evidence recorded"
        return MetricResult(
            metric=metric,
            score=0.0,
            evidence=evidence,
            findings=reason,
            mode="not_applicable",
        )


    # ------------------------------------------------------------------
    # Agent-level metrics
    # ------------------------------------------------------------------

    @_names_once
    def score_task_completion_rate(
        self,
        agent_id: str,
        all_tasks: list,
    ) -> MetricResult:
        """For a given agent: completed / assigned * 100."""
        # A task with no assigned_to belongs to its proposed_agent.
        agent_id = _agent(agent_id)
        assigned = [t for t in all_tasks
                    if _agent(t.get("assigned_to") or t.get("proposed_agent")) == agent_id]
        if not assigned:
            # prop-013-004: a vacuous 100 here inflated exemplary flags for every
            # agent on boards that track work via handoffs (assigned_to: null).
            return MetricResult(
                metric="task_completion_rate",
                score=-1.0,
                evidence=f"No tasks assigned to {agent_id}",
                findings="Agent was not assigned any tasks in this project — "
                         "metric excluded from the average (score via handoff evidence instead).",
                mode="not_applicable",
            )

        completed = [t for t in assigned if t.get("status") == "completed"]
        score = len(completed) / len(assigned) * 100.0

        return MetricResult(
            metric="task_completion_rate",
            score=score,
            evidence=f"{len(completed)}/{len(assigned)} assigned tasks completed",
            findings=(
                f"Completion rate: {score:.1f}%. "
                + (f"{len(assigned) - len(completed)} incomplete tasks." if len(completed) < len(assigned) else "All tasks completed.")
            ),
            exemplary=score > EXEMPLARY_THRESHOLD,
        )

    @_names_once
    def score_handoff_quality(
        self,
        agent_id: str,
        handoff_history: list,
    ) -> MetricResult:
        """First-acceptance rate for handoffs FROM this agent."""
        agent_id = _agent(agent_id)
        outgoing = [h for h in handoff_history if _agent(h.get("from_agent")) == agent_id]
        if not outgoing:
            return MetricResult(
                metric="handoff_quality",
                score=100.0,
                evidence=f"No outgoing handoffs from {agent_id}",
                findings="Agent produced no handoffs in this project",
            )

        # Real handoffs use nested acceptance.status; test fixtures may use flat status
        accepted = [
            h for h in outgoing
            if h.get("acceptance", {}).get("status") in ("accepted", "completed")
            or h.get("status") in ("accepted", "completed")
        ]
        score = len(accepted) / len(outgoing) * 100.0

        return MetricResult(
            metric="handoff_quality",
            score=score,
            evidence=f"{len(accepted)}/{len(outgoing)} outgoing handoffs accepted",
            findings=f"First-acceptance rate: {score:.1f}%",
            exemplary=score > EXEMPLARY_THRESHOLD,
        )

    @_names_once
    def score_boundary_adherence(
        self,
        agent_id: str,
        governance_violations: list,
        events: list | None = None,
    ) -> MetricResult:
        """0 violations = 100. Each violation = -20 pts, each warning = -5. Minimum: 0.

        `events` are the bypass-type events of `governance_events`, counted for the
        agent they are attributed to alongside its recorded write rejections.
        """
        agent_id = _agent(agent_id)
        count = len([v for v in governance_violations if _agent(v.get("agent_id")) == agent_id])
        mine = [e for e in events or [] if _agent(e.get("agent_id")) == agent_id]
        hard = sum(1 for e in mine if e["severity"] == "violation")
        count += hard
        warnings = len(mine) - hard
        score = max(0.0, 100.0 - count * 20.0 - warnings * 5.0)

        findings = (
            f"{count} boundary violation(s) recorded." if count > 0 else "No boundary violations."
        )
        if warnings:
            findings += f" {warnings} bypass warning(s)."

        return MetricResult(
            metric="boundary_adherence",
            score=score,
            evidence=f"{count} violations for {agent_id}",
            findings=findings,
            exemplary=(count == 0 and warnings == 0 and score > EXEMPLARY_THRESHOLD),
        )

    # ------------------------------------------------------------------
    # Communication efficiency metrics
    # ------------------------------------------------------------------

    @_names_once
    def score_token_efficiency(
        self,
        handoff_history: list,
        phase_count: int,
    ) -> MetricResult:
        """Tokens per phase. Lower is better. 100 if <500/phase, 0 at 5000/phase."""
        if not handoff_history or phase_count == 0:
            return MetricResult(
                metric="token_efficiency",
                score=-1.0,
                evidence="No handoff history or phases",
                findings="Cannot compute — no data. Metric excluded from the average.",
                mode="not_applicable",
            )

        tokens_by_agent: dict[str, int] = {}
        tokens_by_phase: dict[str, int] = {}
        total = 0

        for h in handoff_history:
            tok = h.get("token_usage") or h.get("tok")
            if isinstance(tok, dict):
                t = tok.get("total_tokens", 0) or 0
            elif isinstance(tok, list) and len(tok) >= 3:
                t = tok[2]
            else:
                payload = h.get("payload") or h.get("p") or {}
                t = _token_counter.count_dict(payload)

            agent = _agent(h.get("from_agent") or h.get("from", "unknown"))
            phase = h.get("phase") or h.get("ph", "unknown")
            tokens_by_agent[agent] = tokens_by_agent.get(agent, 0) + t
            tokens_by_phase[phase] = tokens_by_phase.get(phase, 0) + t
            total += t

        if total == 0:
            # prop-013-003: zero recorded tokens is a data-collection gap, not a
            # perfect score — manual-mode projects often carry no token accounting.
            return MetricResult(
                metric="token_efficiency",
                score=-1.0,
                evidence=f"total=0, phases={phase_count}",
                findings="No token data recorded — metric excluded from the average.",
                mode="not_applicable",
            )

        avg_per_phase = total / phase_count
        score = max(0.0, min(100.0, 100.0 - (avg_per_phase - 500) / 45.0))

        findings = (
            f"Total tokens: {total}. Avg per phase: {avg_per_phase:.0f}. "
            f"Top consumer: {max(tokens_by_agent, key=tokens_by_agent.get, default='none')}."
        )

        return MetricResult(
            metric="token_efficiency",
            score=round(score, 1),
            evidence=f"total={total}, phases={phase_count}, avg_per_phase={avg_per_phase:.0f}",
            findings=findings,
            breakdown={
                "total_tokens": total,
                "avg_per_phase": round(avg_per_phase, 1),
                "by_agent": tokens_by_agent,
                "by_phase": tokens_by_phase,
            },
        )

    def score_payload_density(
        self,
        handoff_history: list,
    ) -> MetricResult:
        """Wire-protocol compliance across all handoff payloads.

        prop-013-005: the canonical definition is output_linter.check_wire_compliance
        (presence of ``_v`` and ``s``) over every payload in the handoff history —
        the summary-length heuristic previously used here disagreed with the
        evaluator's manual count (3% vs 81.8% on the same project).
        """
        if not handoff_history:
            return MetricResult(
                metric="payload_density",
                score=-1.0,
                evidence="No handoff history",
                findings="Cannot compute — no data. Metric excluded from the average.",
                mode="not_applicable",
            )

        from core.engine.output_linter import check_wire_compliance

        compliant = 0
        partial = 0
        total = 0
        acc = 0.0
        for h in handoff_history:
            payload = h.get("payload") or h.get("p") or {}
            if not isinstance(payload, dict):
                payload = {}
            unit, _ = check_wire_compliance(payload)
            acc += unit
            total += 1
            if unit >= 1.0:
                compliant += 1
            elif unit > 0.0:
                partial += 1

        rate = acc / total if total > 0 else 0.0
        score = rate * 100.0

        return MetricResult(
            metric="payload_density",
            score=round(score, 1),
            evidence=f"compliant={compliant}, partial={partial}, total={total}",
            findings=(
                f"{rate:.0%} wire format compliance ({compliant}/{total} fully compliant payloads; "
                f"canonical measure: output_linter _v/s check). "
                + ("Target: >90%." if rate < 0.9 else "Target met.")
            ),
        )

    def score_context_injection_efficiency(
        self,
        prompt_token_counts: list,
        total_prompt_tokens: int,
    ) -> MetricResult:
        """Injected context tokens vs total. 100 if <20%, 0 if >80%."""
        if total_prompt_tokens == 0 or not prompt_token_counts:
            return MetricResult(
                metric="context_injection_efficiency",
                score=-1.0,
                evidence="No prompt token data",
                findings="Cannot compute — no data. Metric excluded from the average.",
                mode="not_applicable",
            )

        context_tokens = sum(prompt_token_counts)
        ratio = context_tokens / total_prompt_tokens
        score = max(0.0, min(100.0, 100.0 - (ratio - 0.2) / 0.006))

        return MetricResult(
            metric="context_injection_efficiency",
            score=round(score, 1),
            evidence=f"context={context_tokens}, total={total_prompt_tokens}, ratio={ratio:.2f}",
            findings=(
                f"Context injection is {ratio:.0%} of total prompt tokens. "
                + ("Within target (<20%)." if ratio < 0.2 else f"Above target — reduce by {context_tokens - int(total_prompt_tokens * 0.2)} tokens.")
            ),
        )

    def score_consultation_overhead(
        self,
        consultation_data: list,
        decisions_made: int,
    ) -> MetricResult:
        """Consultation tokens per decision. 100 if <200/decision, 0 at 3000."""
        if not consultation_data or decisions_made == 0:
            return MetricResult(
                metric="consultation_overhead",
                score=0.0,
                evidence="No consultation data or decisions",
                findings="Cannot compute — no data.",
            )

        total = sum(
            _token_counter.count(r.get("response_text", ""))
            for r in consultation_data
            if isinstance(r, dict)
        )
        avg = total / decisions_made
        score = max(0.0, min(100.0, 100.0 - (avg - 200) / 28.0))

        return MetricResult(
            metric="consultation_overhead",
            score=round(score, 1),
            evidence=f"total_consultation_tokens={total}, decisions={decisions_made}, avg={avg:.0f}",
            findings=(
                f"Avg {avg:.0f} consultation tokens per decision. "
                + ("Within target." if avg < 200 else "Above target — enforce wire format for consultants.")
            ),
        )

    @_names_once
    def score_governance_compliance(
        self,
        governance_violations: list,
        events: list | None = None,
        path_errors: int = 0,
    ) -> MetricResult:
        """
        Measures adherence to MAS governance rules (metric version METRIC_VERSION).
        100 minus 7.5 per violation and 2.5 per warning, minimum 0. Violations are
        recorded write rejections plus `block` log lines and receipt-less ingests;
        warnings are bypass decisions and guard overrides. `path_errors` is reported,
        never scored.
        """
        events = events or []
        violations = list(governance_violations or [])
        hard = [e for e in events if e["severity"] == "violation"]
        count = len(violations) + len(hard)
        warnings = len(events) - len(hard)
        score = max(0.0, 100.0 - count * VIOLATION_PENALTY - warnings * WARNING_PENALTY)

        by_agent: dict[str, int] = {}
        for v in violations + hard:
            a = _agent(v.get("agent_id", "unknown")) if isinstance(v, dict) else "unknown"
            by_agent[a] = by_agent.get(a, 0) + 1
        if count == 0:
            findings = "No governance violations."
        else:
            parts = [f"{a}: {n}" for a, n in sorted(by_agent.items())]
            findings = f"{count} violation(s) — {', '.join(parts)}"
        if warnings:
            findings += f"; {warnings} bypass warning(s)"
        if path_errors:
            findings += f"; {path_errors} path error(s) not scored"

        by_kind: dict[str, int] = {}
        for e in events:
            by_kind[e["kind"]] = by_kind.get(e["kind"], 0) + 1
        return MetricResult(
            metric="governance_compliance",
            score=round(score, 1),
            evidence=f"{count} governance_violations recorded"
            + (f", {warnings} warning(s), metric v{METRIC_VERSION}" if events else ""),
            findings=findings,
            exemplary=(count == 0 and warnings == 0),
            breakdown={"metric_version": METRIC_VERSION, "violations": count,
                       "warnings": warnings, "events_by_kind": by_kind,
                       "path_errors": path_errors},
        )

    def score_record_integrity(
        self,
        handoff_history: list,
    ) -> MetricResult:
        """
        Measures governance trail hygiene. Retroactive handoffs lower the score.
        Score = 100 - (retroactive_ratio * 200), capped [0, 100].
        """
        total = len(handoff_history)
        if total == 0:
            return MetricResult(
                metric="record_integrity",
                score=100.0,
                evidence="No handoffs recorded",
                findings="No handoffs to assess.",
            )

        retroactive = sum(
            1 for h in handoff_history
            if h.get("payload", {}).get("retroactive") is True
        )
        ratio = retroactive / total
        score = max(0.0, min(100.0, 100.0 - ratio * 200.0))

        if retroactive == 0:
            findings = "All handoffs recorded in real-time. Perfect governance trail."
        else:
            findings = (
                f"{retroactive}/{total} handoffs ({ratio*100:.0f}%) recorded retroactively. "
                "Retroactive records are honest corrections, not violations."
            )

        return MetricResult(
            metric="record_integrity",
            score=round(score, 1),
            evidence=f"total_handoffs={total}, retroactive={retroactive}, ratio={ratio:.2f}",
            findings=findings,
            exemplary=retroactive == 0,
            breakdown={"total": total, "retroactive": retroactive, "live": total - retroactive},
        )

    def score_test_drift_detection(
        self,
        changed_files: list | None = None,
        coverage_mappings: dict | None = None,
    ) -> MetricResult:
        """Detect implementation changes that lack paired test updates.

        prop-TP-042 / proj-YYYYMMDD-NNN. The evaluator passes a list of paths
        (typically from ``git diff --name-only <range>``). The metric scores
        the proportion of implementation files that have at least one paired
        test edit.

        Scoring:
        - ``changed_files`` empty / None -> ``mode='not_applicable'``
          (excluded from the project average; the metric had no signal).
        - All changed files are docs / changelog / config -> 100
          (nothing to drift).
        - Otherwise: ``(impl files with a paired test edit) / (impl files) * 100``.

        A "paired test edit" is satisfied for an impl file P when any other
        path in the changed set is under ``tests/`` (or starts with
        ``test_``/ends with ``_test.py``) AND mentions P's module basename.
        Test files themselves do not count as impl files.
        """
        files = list(changed_files or [])
        if not files:
            return MetricResult(
                metric="test_drift_detection",
                score=-1.0,
                evidence="No changed-file context provided",
                findings="Evaluator did not supply a changed-files list — metric "
                         "marked not_applicable and excluded from the average.",
                mode="not_applicable",
            )

        def _norm(p: str) -> str:
            return p.replace("\\", "/")

        files = [_norm(p) for p in files]
        normalized_mappings: dict[str, list[str]] = {}
        for impl, mapped_tests in (coverage_mappings or {}).items():
            values = mapped_tests if isinstance(mapped_tests, list) else [mapped_tests]
            normalized_mappings[_norm(str(impl))] = [
                _norm(str(test_path)) for test_path in values if test_path
            ]

        # --- classify ---
        DOC_SUFFIXES = (".md", ".rst", ".txt")
        DOC_PREFIXES = ("docs/",)
        CONFIG_SUFFIXES = (".yaml", ".yml", ".toml", ".cfg", ".ini", ".json")

        def is_doc(p: str) -> bool:
            return p.endswith(DOC_SUFFIXES) or any(
                p.startswith(pre) for pre in DOC_PREFIXES
            ) or p.upper().endswith("CHANGELOG.MD")

        def is_test(p: str) -> bool:
            if "/tests/" in p or p.startswith("tests/"):
                return True
            base = p.rsplit("/", 1)[-1]
            return base.startswith("test_") or base.endswith("_test.py")

        def is_config_only(p: str) -> bool:
            # Treat top-level config / policy files as drift-irrelevant.
            return p.endswith(CONFIG_SUFFIXES)

        impl_files = [
            p for p in files
            if p.endswith(".py") and not is_test(p) and not is_doc(p)
        ]
        test_files = [p for p in files if is_test(p)]

        if not impl_files:
            return MetricResult(
                metric="test_drift_detection",
                score=100.0,
                evidence=f"changed_files={len(files)}, impl_files=0",
                findings="No implementation files changed — nothing to drift.",
                exemplary=True,
                breakdown={
                    "total": len(files),
                    "impl": 0,
                    "tests": len(test_files),
                    "explicitly_mapped": [],
                },
            )

        def _module_basename(p: str) -> str:
            return p.rsplit("/", 1)[-1].rsplit(".", 1)[0]

        paired_count = 0
        unpaired: list[str] = []
        explicitly_mapped: list[str] = []
        changed_test_files = set(test_files)
        for impl in impl_files:
            base = _module_basename(impl)
            mapping_satisfied = any(
                mapped_test in changed_test_files
                for mapped_test in normalized_mappings.get(impl, [])
            )
            if mapping_satisfied:
                paired_count += 1
                explicitly_mapped.append(impl)
            elif any(base in t for t in test_files):
                paired_count += 1
            else:
                unpaired.append(impl)

        score = (paired_count / len(impl_files)) * 100.0

        if not unpaired:
            findings = (
                f"All {len(impl_files)} impl file(s) have paired test edits — "
                "no drift detected."
            )
        else:
            findings = (
                f"{paired_count}/{len(impl_files)} impl file(s) paired with test "
                f"edits; {len(unpaired)} unpaired: {unpaired[:5]}"
                + ("..." if len(unpaired) > 5 else "")
            )

        return MetricResult(
            metric="test_drift_detection",
            score=round(score, 1),
            evidence=(
                f"impl={len(impl_files)}, tests={len(test_files)}, "
                f"paired={paired_count}, unpaired={len(unpaired)}"
            ),
            findings=findings,
            exemplary=score == 100.0,
            breakdown={
                "impl_files": impl_files,
                "test_files": test_files,
                "paired": paired_count,
                "explicitly_mapped": explicitly_mapped,
                "unpaired": unpaired,
            },
        )

    # ------------------------------------------------------------------
    # Aggregate scoring
    # ------------------------------------------------------------------

    def aggregate_project_score(self, metric_results: list) -> float:
        """Weighted average of applicable project metric scores, using the weights in
        evaluation_policy.yaml → project_metric_weights (outcome metrics weighted higher
        than process metrics). Metrics with mode='not_applicable' are excluded; metrics
        with no configured weight default to 1.0 (so an empty policy = equal-weight)."""
        return _weighted_average(metric_results, _project_metric_weights())

    def aggregate_agent_score(self, metric_results: list) -> float:
        """Weighted average of applicable agent metric scores, using
        evaluation_policy.yaml → agent_evaluation.metric_weights."""
        return _weighted_average(metric_results, _agent_metric_weights())

    # ------------------------------------------------------------------
    # Full report construction
    # ------------------------------------------------------------------

    @_names_once
    def evaluate_project(
        self,
        project_id: str,
        shared_state: dict,
        project_dir: Path,
        task_board_data: dict,
    ) -> list:
        """Compute all project-level metrics. Returns list[MetricResult]."""
        shared_state, task_board_data, _ = _reconcile_evaluation_inputs(
            shared_state, project_dir, task_board_data
        )
        pd_data = shared_state.get("project_definition", {})
        wf = shared_state.get("workflow", {})
        decisions = shared_state.get("decisions", {})

        success_criteria = pd_data.get("success_criteria") or []
        if isinstance(success_criteria, str):
            success_criteria = [success_criteria]
        # Normalize dict entries (e.g. {"criterion": "..."}) to plain strings
        superseding = _superseding_ids(success_criteria)
        success_criteria = [
            (c.get("remainder") or c.get("criterion", "")) if isinstance(c, dict) else c
            for c in success_criteria
            if c and not (isinstance(c, dict) and criterion_status(c) == "superseded")
        ]
        success_criteria = [c for c in success_criteria if c]

        handoff_history = wf.get("handoff_history", [])
        decision_log = decisions.get("decision_log", [])

        meta = shared_state.get("_meta", {})
        governance_violations = meta.get("governance_violations", []) or []

        tasks = task_board_data.get("tasks", [])
        planned = len(tasks)
        completed = sum(1 for t in tasks if t["status"] == "completed")
        blocked = sum(1 for t in tasks if t["status"] == "blocked")
        failed = sum(1 for t in tasks if t["status"] == "failed")
        over_effort = sum(1 for t in tasks if t.get("over_effort"))

        completed_descs = [t["description"] for t in tasks if t["status"] == "completed"]
        # ip-006: also collect expected_outputs for richer goal-achievement matching
        task_outputs: list[str] = []
        for t in tasks:
            if t.get("status") == "completed":
                eo = t.get("expected_outputs") or []
                if isinstance(eo, list):
                    task_outputs.extend(str(x) for x in eo)
                elif eo:
                    task_outputs.append(str(eo))
        outcome_evidence = self._collect_outcome_evidence(shared_state)

        # Read ACs directly from shared state (most accurate; avoids stale filesystem reads)
        ac_list = pd_data.get("acceptance_criteria") or []
        # prop-008: superseded criteria leave the denominator; a partial one is
        # scored on its remainder, which passes while the criterion's met flag is true.
        ac_superseded = _superseding_ids(ac_list)
        ac_active = [ac for ac in ac_list if criterion_status(ac) != "superseded"]
        total_ac = len(ac_active)
        passed_ac = sum(1 for ac in ac_active if criterion_status(ac) == "met"
                        or (criterion_status(ac) == "partial" and ac.get("met") is True))
        superseding = list(dict.fromkeys(superseding + ac_superseded))

        # Fallback: estimate from filesystem product_plan.yaml if shared state has no ACs
        if total_ac == 0:
            plan_path = project_dir / "planning" / "product_plan.yaml"
            if plan_path.exists():
                with open(plan_path, encoding="utf-8") as f:
                    plan = yaml.safe_load(f)
                must_haves = plan.get("requirements", {}).get("must_have", [])
                for req in must_haves:
                    criteria = req.get("acceptance_criteria") or []
                    total_ac += len(criteria)
                if planned > 0 and completed == planned:
                    passed_ac = total_ac
                elif planned > 0:
                    passed_ac = int(total_ac * (completed / planned))

        metrics = []
        if success_criteria and not outcome_evidence:
            metrics.append(self._evidence_required_metric(
                "goal_achievement",
                outcome_evidence,
                "Marked not_applicable until explicit verification or performance evidence is recorded.",
            ))
        else:
            metrics.append(self.score_goal_achievement(
                success_criteria, completed_descs, task_outputs, superseded_by=superseding))

        if total_ac > 0 and not outcome_evidence:
            metrics.append(self._evidence_required_metric(
                "acceptance_criteria_pass_rate",
                outcome_evidence,
                "Marked not_applicable until acceptance criteria are backed by explicit verification evidence.",
            ))
        else:
            metrics.append(self.score_acceptance_criteria_pass_rate(
                total_ac, passed_ac, superseded_by=superseding))

        # prop-TP-042: test_drift_detection — opt-in via shared_state.
        # When evaluator (or master) populates
        # ``evaluation.test_drift_context.changed_files``, the metric scores
        # paired test edits. Without that context the metric is excluded
        # from the average (mode='not_applicable').
        td_ctx = (
            shared_state.get("evaluation", {})
            .get("test_drift_context", {}) or {}
        )
        changed_files = td_ctx.get("changed_files") or []
        coverage_mappings = td_ctx.get("coverage_mappings") or {}

        metrics.extend([
            self.score_scope_adherence(planned, completed, blocked, failed, over_effort),
            self.score_documentation_completeness(project_dir, shared_state),
            self.score_phase_efficiency(handoff_history),
            self.score_decision_quality(decision_log),
            self.score_governance_compliance(
                governance_violations, governance_events(shared_state, project_dir),
                len(meta.get("path_errors") or [])),
            self.score_record_integrity(handoff_history),
            self.score_test_drift_detection(changed_files, coverage_mappings),
        ])

        return metrics

    @_names_once
    def evaluate_agent(
        self,
        agent_id: str,
        shared_state: dict,
        task_board_data: dict,
        apply_floor: bool = True,
        project_dir: Path | None = None,
    ) -> "AgentEvaluation":
        """Compute all agent-level metrics for one agent.

        prop-007: handoff_quality is not applicable in manual mode (the default; a
        state whose `_meta.execution_mode` is "autonomous" keeps it). By default
        (`apply_floor`), an agent below EVIDENCE_FLOOR_TASKS board tasks and
        EVIDENCE_FLOOR_HANDOFFS handoffs gets "insufficient evidence" and neither
        the exemplary nor the probation flag. An agent with fewer than two applicable
        metrics gets neither flag whatever the floor, because one metric is no evidence.
        """
        agent_id = _agent(agent_id)
        wf = shared_state.get("workflow", {})
        meta = shared_state.get("_meta", {})

        handoff_history = wf.get("handoff_history", [])
        violations = meta.get("governance_violations", [])
        tasks = task_board_data.get("tasks", [])

        handoffs = self.score_handoff_quality(agent_id, handoff_history)
        if meta.get("execution_mode") != "autonomous":
            handoffs = MetricResult(
                metric="handoff_quality", score=-1.0, mode="not_applicable",
                evidence="Not applicable in claude_code_manual mode",
                findings="Manual-mode handoffs are created by ingest; acceptance says nothing "
                         "about the agent. Excluded from the average.")
        metrics = [
            self.score_task_completion_rate(agent_id, tasks),
            handoffs,
            self.score_boundary_adherence(
                agent_id, violations, governance_events(shared_state, project_dir)),
        ]

        overall = self.aggregate_agent_score(metrics)
        live = [m for m in metrics if m.mode != "not_applicable"]

        strengths = [m.metric for m in live if m.score >= 80.0]
        issues = [m.metric for m in live if m.score < 60.0]

        recommendations = []
        for m in live:
            if m.score < 60.0:
                recommendations.append(f"Improve {m.metric}: {m.findings}")
        if overall > EXEMPLARY_THRESHOLD:
            recommendations.append("Consider promoting to T0_core or using as reference implementation")

        exemplary = overall > EXEMPLARY_THRESHOLD
        probation = overall < PROBATION_THRESHOLD
        note = ""
        n_tasks = sum(1 for t in tasks
                      if _agent(t.get("assigned_to") or t.get("proposed_agent")) == agent_id)
        n_handoffs = sum(1 for h in handoff_history
                         if agent_id in (_agent(h.get("from_agent")), _agent(h.get("to_agent"))))
        if len(live) < 2:
            note = (f"insufficient evidence: {len(live)} applicable metric(s); "
                    "a flag needs at least 2")
        elif apply_floor and n_tasks < EVIDENCE_FLOOR_TASKS and n_handoffs < EVIDENCE_FLOOR_HANDOFFS:
            note = (f"insufficient evidence: {n_tasks} board task(s) and {n_handoffs} handoff(s); "
                    f"a flag needs {EVIDENCE_FLOOR_TASKS} tasks or {EVIDENCE_FLOOR_HANDOFFS} handoffs")
        if note:
            exemplary = probation = False
            recommendations = [r for r in recommendations if not r.startswith("Consider promoting")]

        return AgentEvaluation(
            agent_id=agent_id,
            metrics=metrics,
            overall_score=overall,
            strengths=strengths,
            issues=issues,
            recommendations=recommendations,
            exemplary=exemplary,
            recommend_probation=probation,
            evidence_note=note,
        )

    def produce_report(
        self,
        project_id: str,
        shared_state: dict,
        project_dir: Path,
        task_board_data: dict,
        agents_to_evaluate: list,
    ) -> "EvaluationReport":
        """Produce a full EvaluationReport."""
        shared_state, task_board_data, _ = _reconcile_evaluation_inputs(
            shared_state, project_dir, task_board_data
        )
        now = datetime.now(timezone.utc).isoformat()
        seq = now.replace(":", "").replace("-", "").replace(".", "")[:14]
        report_id = f"eval-{project_id}-{seq}"

        project_metrics = self.evaluate_project(project_id, shared_state, project_dir, task_board_data)
        overall_project = self.aggregate_project_score(project_metrics)
        caps = evaluate_score_caps(
            project_metrics, (shared_state.get("workflow") or {}).get("handoff_history") or [])
        blocking = []
        for cap in caps:
            cap["inputs"]["overall_before_caps"] = round(overall_project, 2)
            if cap["applied"]:
                overall_project = min(overall_project, float(cap["ceiling"]))
                blocking.append(f"{cap['id']}: overall capped at {cap['ceiling']} ({cap['reason']})")

        agent_evals = [
            self.evaluate_agent(agent_id, shared_state, task_board_data,
                                apply_floor=True, project_dir=project_dir)
            for agent_id in dict.fromkeys(map(_agent, agents_to_evaluate))  # one row each
        ]

        total_violations = len(shared_state.get("_meta", {}).get("governance_violations", []))
        exemplary_agents = [a.agent_id for a in agent_evals if a.exemplary]
        probation_agents = [a.agent_id for a in agent_evals if a.recommend_probation]
        tasks = task_board_data.get("tasks", [])
        blocked_tasks = [t for t in tasks if t["status"] == "blocked"]
        over_effort_tasks = [t for t in tasks if t.get("over_effort")]

        bottlenecks = []
        if blocked_tasks:
            bottlenecks.append(
                f"{len(blocked_tasks)} task(s) blocked: "
                + ", ".join(t["task_id"] for t in blocked_tasks)
            )
        if over_effort_tasks:
            bottlenecks.append(
                f"{len(over_effort_tasks)} over-effort task(s): "
                + ", ".join(t["task_id"] for t in over_effort_tasks)
            )

        comms = self.compute_communication_efficiency(shared_state)

        actionable_metrics = [
            m for m in project_metrics
            if m.mode != "not_applicable" and m.score < 70.0
        ]

        return EvaluationReport(
            reliability_verdicts=reliability_verdicts(
                (shared_state.get("workflow") or {}).get("handoff_history") or []),
            report_id=report_id,
            project_id=project_id,
            timestamp=now,
            evaluator="evaluator_agent",
            project_metrics=project_metrics,
            agent_evaluations=agent_evals,
            overall_project_score=overall_project,
            systemic_findings={
                "bottlenecks": bottlenecks,
                "drift_detected": [],
                "pattern_issues": [],
                "total_violations": total_violations,
                "blocking_findings": blocking,
            },
            recommendations={
                "improvement_areas": [m.metric for m in actionable_metrics],
                "priority_ranking": sorted(
                    [m.metric for m in actionable_metrics],
                    key=lambda x: next(m.score for m in actionable_metrics if m.metric == x),
                ),
                "suggested_actions": (
                    [f"Flag {a} for probation review" for a in probation_agents]
                    + [f"Use {a} as exemplary reference" for a in exemplary_agents]
                ),
            },
            communication_efficiency=comms,
            score_caps=caps,
        )

    def compute_communication_efficiency(self, shared_state: dict) -> dict:
        """Advisory communication-efficiency dimension (policy weight 0.5).

        Surfaces token/payload/context/consultation efficiency in the report. ADVISORY
        ONLY — never folded into overall_project_score and never a governance signal
        (per evaluation_policy.yaml → communication_efficiency). Low scores are the
        signal that training_engine turns into communication_waste proposals."""
        wf = shared_state.get("workflow", {}) or {}
        consultation = shared_state.get("consultation", {}) or {}
        handoff_history = wf.get("handoff_history", []) or []
        phase_count = max(1, len(wf.get("completed_phases", []) or []))
        consultation_responses = consultation.get("consultation_responses", []) or []
        decisions_made = len((shared_state.get("decisions", {}) or {}).get("decision_log", []) or [])
        prompt_context_counts: list[int] = []
        total_prompt_estimates = 0
        project_id = (
            shared_state.get("core_identity", {}) or {}
        ).get("project_id")
        if project_id:
            try:
                from core.db import query_events

                rows = query_events(
                    project_id=project_id,
                    action_type="prompt_estimated",
                    limit=100,
                )
                for row in rows:
                    payload = json.loads(row.get("payload") or "{}")
                    payload = payload.get("params", {}).get("inputs", payload)
                    components = payload.get("components", {}) or {}
                    context_tokens = sum(
                        int(components.get(name, 0) or 0)
                        for name in ("state", "memory", "skills", "runtime")
                    )
                    total = int(payload.get("total_estimated_tokens", 0) or 0)
                    if total > 0:
                        prompt_context_counts.append(context_tokens)
                        total_prompt_estimates += total
            except Exception:
                prompt_context_counts = []
                total_prompt_estimates = 0

        metrics = [
            self.score_token_efficiency(handoff_history, phase_count),
            self.score_payload_density(handoff_history),
            self.score_context_injection_efficiency(
                prompt_context_counts, total_prompt_estimates
            ),
            self.score_consultation_overhead(consultation_responses, decisions_made),
        ]
        applicable = [m for m in metrics if m.mode != "not_applicable"]
        dim_score = round(sum(m.score for m in applicable) / len(applicable), 1) if applicable else None
        low_threshold = float(
            _load_eval_policy().get("communication_efficiency", {}).get("low_score_threshold", 65)
        )
        return {
            "weight": 0.5,
            "advisory": True,
            "dimension_score": dim_score,
            "below_threshold": (dim_score is not None and dim_score < low_threshold),
            "metrics": [
                {"metric": m.metric, "score": round(m.score, 1), "findings": m.findings}
                for m in metrics
            ],
            "note": "Advisory only — not included in overall_project_score or governance.",
        }

    def save_report(
        self,
        report: "EvaluationReport",
        project_dir: Path,
    ) -> Path:
        """Write the evaluation report to disk and log the evaluation event to the DB."""
        eval_dir = project_dir / "evaluation"
        eval_dir.mkdir(parents=True, exist_ok=True)
        path = eval_dir / "evaluation_report.yaml"
        report_dict = report.to_dict()
        with open(path, "w", encoding="utf-8") as f:
            yaml.dump(report_dict, f, default_flow_style=False, allow_unicode=True, sort_keys=False)
        # ip-skill-002: the orchestrator phase gate's evaluation exit artifact is
        # project_evaluation.yaml. Emit it alongside the engine's evaluation_report.yaml (identical
        # content) so operators never have to hand-write it. evaluation_report.yaml is retained for
        # the training engine and existing readers.
        canonical_path = eval_dir / "project_evaluation.yaml"
        with open(canonical_path, "w", encoding="utf-8") as f:
            yaml.dump(report_dict, f, default_flow_style=False, allow_unicode=True, sort_keys=False)
        if _append_event is not None:
            try:
                _append_event(
                    project_id=report.project_id,
                    agent_id="evaluator_agent",
                    action_type="evaluation_completed",
                    intent=f"Evaluation complete: overall score {report.overall_project_score:.1f}",
                    result_shape="evaluation_report",
                    payload={
                        "overall_score": report.overall_project_score,
                        "report_path": str(path),
                        "agent_scores": {a.agent_id: a.overall_score
                                         for a in report.agent_evaluations},
                    },
                )
            except Exception as exc:
                logger.debug("report DB logging failed (non-blocking): %s", exc)
        return path


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="metrics_engine",
        description="Metrics Engine CLI — score projects and agents",
    )
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("score-project", help="Score project-level metrics")
    sp.add_argument("--project-id", required=True)

    sa = sub.add_parser("score-agent", help="Score a single agent")
    sa.add_argument("--project-id", required=True)
    sa.add_argument("--agent-id", required=True)

    sr = sub.add_parser("report", help="Produce a full evaluation report")
    sr.add_argument("--project-id", required=True)
    sr.add_argument("--agents", default=None,
                    help="Comma-separated agent IDs (default: all active)")
    sr.add_argument("--save", action="store_true",
                    help="Write report to disk")

    return p


def _reconcile_evaluation_inputs(
    shared_state: dict,
    project_dir: Path,
    task_board_data: dict,
) -> tuple[dict, dict, dict]:
    """Reconcile an approved execution plan before any evaluation scoring."""
    plan_path = project_dir / "planning" / "execution_plan.yaml"
    if not plan_path.exists():
        return shared_state, task_board_data, {
            "milestones_added": [], "tasks_added": [], "progress_preserved": []
        }
    with plan_path.open(encoding="utf-8") as handle:
        plan = yaml.safe_load(handle) or {}
    from core.engine.task_board import reconcile_plan_with_shared_state

    baseline = copy.deepcopy(shared_state)
    execution = baseline.setdefault("execution", {})
    for field_name, id_keys in (
        ("milestones", ("milestone_id", "id")),
        ("tasks", ("task_id", "id")),
    ):
        current = execution.get(field_name, []) or []
        board_items = (task_board_data or {}).get(field_name, []) or []
        by_id = {
            next((item.get(key) for key in id_keys if item.get(key)), None): item
            for item in current
            if isinstance(item, dict)
        }
        for item in board_items:
            if not isinstance(item, dict):
                continue
            item_id = next((item.get(key) for key in id_keys if item.get(key)), None)
            if item_id:
                by_id[item_id] = {**by_id.get(item_id, {}), **item}
        execution[field_name] = [item for key, item in by_id.items() if key]

    reconciled, report = reconcile_plan_with_shared_state(plan, baseline)
    execution = reconciled.get("execution", {})
    board = {
        "tasks": execution.get("tasks", []),
        "milestones": execution.get("milestones", []),
    }
    return reconciled, board, report


def _load_project_data(project_id: str):
    """Load shared state and task board data for a project."""
    from core.engine.shared_state_manager import SharedStateManager

    sm = SharedStateManager(project_id)
    state = sm.load()
    project_dir = sm.project_dir  # already layout-resolved (flat or family-nested)

    board_path = project_dir / "execution" / "task_board.yaml"
    if board_path.exists():
        with open(board_path, encoding="utf-8") as f:
            board_data = yaml.safe_load(f) or {}
    else:
        board_data = {"tasks": [], "milestones": []}

    reconciled, board_data, report = _reconcile_evaluation_inputs(
        state, project_dir, board_data
    )
    if reconciled != state:
        # Evaluation CLI owns this lifecycle gate. Persist the atomically
        # reconciled document rather than append partial records through ACL.
        sm._save(reconciled)

    return reconciled, project_dir, board_data


def main_cli(args=None) -> int:
    # Ensure Unicode output (checkmarks etc.) doesn't crash on Windows cp1252
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    p = _build_parser()
    ns = p.parse_args(args)
    engine = MetricsEngine()

    if ns.command == "score-project":
        state, project_dir, board_data = _load_project_data(ns.project_id)
        metrics = engine.evaluate_project(
            ns.project_id, state, project_dir, board_data
        )
        print(f"\nProject metrics for {ns.project_id}:")
        for m in metrics:
            star = " *" if m.exemplary else ""
            print(f"  {m.metric:40} {m.score:6.1f}{star}")
            print(f"    {m.findings}")
        avg = engine.aggregate_project_score(metrics)
        print(f"\n  Overall project score: {avg:.1f}")
        return 0

    if ns.command == "score-agent":
        state, agent_dir, board_data = _load_project_data(ns.project_id)
        result = engine.evaluate_agent(ns.agent_id, state, board_data,
                                       apply_floor=True, project_dir=agent_dir)
        print(f"\nAgent evaluation: {ns.agent_id}")
        for m in result.metrics:
            star = " *" if m.exemplary else ""
            print(f"  {m.metric:40} {m.score:6.1f}{star}")
        print(f"\n  Overall score   : {result.overall_score:.1f}")
        print(f"  Strengths       : {', '.join(result.strengths) or 'none'}")
        print(f"  Issues          : {', '.join(result.issues) or 'none'}")
        print(f"  Exemplary       : {result.exemplary}")
        if result.evidence_note:
            print(f"  Evidence        : {result.evidence_note}")
        print(f"  Probation risk  : {result.recommend_probation}")
        return 0

    if ns.command == "report":
        state, project_dir, board_data = _load_project_data(ns.project_id)

        if ns.agents:
            agents = [a.strip() for a in ns.agents.split(",")]
        else:
            wf = state.get("workflow", {})
            agents = list({
                h.get("from_agent") for h in wf.get("handoff_history", [])
                if h.get("from_agent") != "system"
            })

        report = engine.produce_report(
            ns.project_id, state, project_dir, board_data, agents
        )

        print(f"\nEvaluation Report: {report.report_id}")
        print(f"Overall project score: {report.overall_project_score:.1f}")
        print("\nProject metrics:")
        for m in report.project_metrics:
            star = " *" if m.exemplary else ""
            print(f"  {m.metric:40} {m.score:6.1f}{star}")
        print("\nAgent evaluations:")
        for ae in report.agent_evaluations:
            flag = " [EXEMPLARY]" if ae.exemplary else ""
            flag += " [PROBATION RISK]" if ae.recommend_probation else ""
            print(f"  {ae.agent_id:30} {ae.overall_score:6.1f}{flag}")

        if ns.save:
            path = engine.save_report(report, project_dir)
            print(f"\n[ok] Report saved: {path}")
        return 0

    p.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main_cli())
