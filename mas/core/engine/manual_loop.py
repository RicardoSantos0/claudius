"""
Manual provider-agnostic loop — shared core (M-c / M-d).

Applies an LLM response (from ANY provider) to governed state: parse the wire
block, record the agent's work as an accepted handoff, then apply the next action
(advance phase / delegate / consult / escalate / wait).

This is the single tested code path behind both surfaces:
  - the `mas ingest` CLI command
  - the MCP server's `mas_ingest` tool

so the manual loop behaves identically whether driven from a terminal or an MCP
client (e.g. Claude Code as one surface over the package).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from core.engine import model_families


@dataclass
class IngestResult:
    """Structured outcome of apply_ingest()."""
    phase_before: str
    phase_after: str
    acting_agent: str
    status: str
    action: str                       # advance_phase | delegate | consult | escalate | wait
    handoff_id: str = ""
    next_agent: str | None = None     # requested next agent (from the response)
    delegated_to: str | None = None   # set when a delegation handoff was created
    delegation_handoff_id: str | None = None
    delegate_error: str | None = None
    completed_handoff_id: str | None = None  # the pending handoff this ingest answered
    closed: bool = False
    decisions: int = 0
    artifacts: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    parse_errors: list[str] = field(default_factory=list)
    knowledge_request: dict | None = None
    dispatch_verification: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    tasks_closed: list[str] = field(default_factory=list)  # from the reply's tasks_completed


_ALL_EVENTS = 10_000_000  # a named dispatch or a replay hides nowhere: search every event


def _event_inputs(row: dict) -> dict:
    try:
        payload = json.loads(row.get("payload") or "{}")
    except (TypeError, ValueError):
        return {}
    return payload.get("params", {}).get("inputs", payload)


def verify_manual_dispatch(
    project_id: str,
    agent_id: str,
    phase: str,
    receipt: dict | None,
) -> dict:
    """Compare a manual execution receipt with the dispatch it names.

    A receipt that names a dispatch id is verified against that dispatch; without
    a receipt the agent's newest selection for the phase is the reference.
    """
    from core.db import query_events

    def _query(**kwargs) -> list[dict]:
        try:
            return query_events(**kwargs)
        except Exception:
            # A legacy/new workspace may not have an initialized event table yet.
            # Treat that as untracked, never as proof of a dispatch.
            return []

    named_id = str((receipt or {}).get("dispatch_id") or "").strip()
    selection = None
    selection_action_id = None
    superseded: set[str] = set()  # a reissue is newer than what it replaces, so it is met first
    # Newest first. A receipt picks the dispatch it names, so a newer one stays
    # unspent; without a receipt the newest selection for the phase is the reference.
    for row in _query(
        project_id=project_id,
        agent_id=agent_id,
        action_type="decision_recorded",
        limit=_ALL_EVENTS if receipt else 100,
    ):
        inputs = _event_inputs(row)
        if inputs.get("decision_type") == "dispatch_superseded":
            superseded.add(str(inputs.get("dispatch_id") or ""))
        candidate = inputs.get("route_selection", {})
        if inputs.get("decision_type") != "execution_route_selection" or not isinstance(
            candidate, dict
        ):
            continue
        if receipt:
            matches = bool(named_id) and (
                str(candidate.get("dispatch_id") or "").lower() == named_id.lower()
            )
        else:
            matches = str(candidate.get("phase") or "") == str(phase or "")
        if matches:
            selection = candidate
            selection_action_id = row.get("action_id") or row.get("id")
            break

    if receipt and not selection:
        return {
            "status": "mismatch",
            "accepted": False,
            "required": False,
            "dispatch_id": named_id or None,
            "evidence": "none",
            "reason": (
                f"dispatch {named_id} not found for {agent_id} in {project_id}"
                if named_id else "receipt names no dispatch id"
            ),
        }
    if not selection:
        return {
            "status": "legacy_untracked",
            "accepted": False,
            "required": False,
            "dispatch_id": None,
            "evidence": "none",
            "reason": "no matching persisted dispatch selection",
        }

    dispatch_id = str(selection.get("dispatch_id") or "")
    required = bool(selection.get("verification_required", False))
    base = {
        "dispatch_id": dispatch_id,
        "required": required,
        "selected_provider": selection.get("provider"),
        "selected_model": selection.get("model"),
        "provider_catalog": selection.get("provider_catalog"),
        "profile": selection.get("profile"),
        "source": selection.get("source"),
        "route_action_id": selection_action_id,
        "stable_prefix_sha256": selection.get("stable_prefix_sha256"),
        "served_handoff_id": selection.get("served_handoff_id"),
    }
    if not receipt:
        return {
            **base,
            "status": "missing" if required else "unverified",
            "accepted": False,
            "evidence": "none",
            "reason": "manual client did not return an execution receipt",
        }

    supplied_id = str(receipt.get("dispatch_id") or "")
    provider = str(
        receipt.get("reported_provider") or receipt.get("provider") or ""
    )
    model = str(receipt.get("reported_model") or receipt.get("model") or "")
    source = str(receipt.get("verification_source") or "client").lower()
    usage: dict[str, int | str] = {}
    for key in (
        "input_tokens",
        "output_tokens",
        "cached_input_tokens",
        "cache_creation_input_tokens",
        "billable_input_tokens",
    ):
        value = receipt.get(key)
        if value is None:
            continue
        try:
            parsed_value = int(value)
        except (TypeError, ValueError):
            continue
        if parsed_value >= 0:
            usage[key] = parsed_value
    if receipt.get("provider_request_id"):
        from core.engine.route_telemetry import sanitize_route_metadata

        safe_request_id = sanitize_route_metadata(
            {"provider_request_id": receipt["provider_request_id"]}
        ).get("provider_request_id")
        if safe_request_id:
            usage["provider_request_id"] = safe_request_id
    if supplied_id != dispatch_id or not provider or not model:
        return {
            **base,
            "status": "mismatch",
            "accepted": False,
            "evidence": source,
            "reported_provider": provider or None,
            "reported_model": model or None,
            "usage": usage,
            "reason": "receipt is incomplete or dispatch_id does not match",
        }

    if dispatch_id in superseded:
        return {
            **base,
            "status": "superseded",
            "accepted": False,
            "evidence": source,
            "reported_provider": provider,
            "reported_model": model,
            "usage": usage,
            "reason": "dispatch was superseded by a reissue",
        }

    for row in _query(
        project_id=project_id,
        action_type="dispatch_receipt",
        limit=_ALL_EVENTS,
    ):
        if str(_event_inputs(row).get("dispatch_id") or "") == dispatch_id:
            return {
                **base,
                "status": "replayed",
                "accepted": False,
                "evidence": source,
                "reported_provider": provider,
                "reported_model": model,
                "usage": usage,
                "reason": "dispatch receipt was already consumed",
            }

    candidates = selection.get("candidates", []) or [
        {
            "provider": selection.get("provider"),
            "model": selection.get("model"),
        }
    ]
    if not model_families.accepts(candidates, provider, model):
        approved = {
            model_families.describe(c)
            for c in candidates
            if isinstance(c, dict) and not c.get("excluded")
        }
        return {
            **base,
            "status": "mismatch",
            "accepted": False,
            "evidence": source,
            "reported_provider": provider,
            "reported_model": model,
            "usage": usage,
            "reason": (
                f"reported {provider}/{model} is outside approved candidates ("
                + ", ".join(sorted(approved)) + ")"
            ),
        }

    status_by_source = {
        "provider": "provider_reported",
        "operator": "operator_attested",
        "client": "client_attested",
    }
    return {
        **base,
        "status": status_by_source.get(source, "client_attested"),
        "accepted": True,
        "evidence": source if source in status_by_source else "client",
        "reported_provider": provider,
        "reported_model": model,
        "usage": usage,
        "reason": "receipt matches an approved dispatch candidate",
    }


def _receipt_refusal(project_id: str, agent_id: str, verification: dict) -> str:
    """What did not match in a wrong receipt, and how to retry it."""
    status, reason = verification["status"], verification["reason"]
    mint = f"uv run mas prompt {project_id} {agent_id} --surface <s> --json"
    if status == "superseded":
        retry = "ingest with the dispatch id of the reissued prompt"
    elif status == "replayed":
        retry = f"that dispatch already has its reply; for new work mint another with `{mint}`"
    elif verification.get("selected_model"):
        retry = (
            "ingest again with the same dispatch id and the provider and model the client "
            f"actually used; for a model outside the approved ones run `{mint} --reissue`"
        )
    else:
        retry = (
            f"pass the dispatch id printed by `{mint}` (`uv run mas dispatches {project_id}` "
            "lists them). Parent-side work needs a self-dispatch first: uv run mas prompt "
            f"{project_id} master_orchestrator --surface <s> --json"
        )
    return (
        "manual dispatch receipt gate blocked the ingest, nothing was written: "
        f"{status} - {reason}. Retry: {retry}"
    )


_TASK_TEXT_LIMIT = 200


def _lint_status(project_id: str, acting: str, phase: str, status: str, handoff_id: str) -> None:
    """Record MAS.OUTPUT.UNKNOWN_STATUS when the reply's wire status is unknown."""
    from core.engine.output_linter import check_unknown_status

    findings = check_unknown_status(status, acting)
    if not findings:
        return
    try:
        from core.engine.event_recorder import EventRecorder

        EventRecorder().record_simple(
            project_id=project_id,
            actor=acting,
            action_type="output_lint",
            intent=f"Unknown wire status on ingest handoff {handoff_id}",
            phase=phase,
            payload={"findings": findings, "handoff_id": handoff_id},
        )
    except Exception:
        pass


def _task_text(parsed, phase: str) -> str:
    """Handoff task text: the wire summary, else rsn, else the old default.

    The default says nothing about the work, so output_lint flags it.
    """
    wire = parsed.raw_wire or {}
    for candidate in (wire.get("summary"), wire.get("sum"), parsed.reasoning):
        if isinstance(candidate, str) and candidate.strip():
            return " ".join(candidate.split())[:_TASK_TEXT_LIMIT]
    return f"{phase} phase output (manual ingest)"


def _delegation_task(parsed, nxt: str, acting: str, phase: str) -> str:
    """Delegation record text: `Delegated to <agent>: ` and the reply's `task`, else its `rsn`, else who asked."""
    for candidate in ((parsed.raw_wire or {}).get("task"), parsed.reasoning):
        if isinstance(candidate, str) and candidate.strip():
            return f"Delegated to {nxt}: " + " ".join(candidate.split())[:_TASK_TEXT_LIMIT]
    return f"Delegated to {nxt}: requested by {acting} during {phase}"


def _record_approvals(sm, wire: dict, acting: str, handoff_id: str) -> list[str]:
    """prop-003: a release ingest writes one decisions.approvals row per approval.

    The payload carries `approvals` (a list) or `approval` (one dict) with unit,
    variant, decision (the approving decision), commit and date. Only the master
    owns the register; a row that cites no decision is refused, not guessed.
    """
    raw = wire.get("approvals") or wire.get("approval") or []
    rows = [raw] if isinstance(raw, dict) else list(raw) if isinstance(raw, list) else []
    problems: list[str] = []
    on_board: set[str] | None = None
    for row in rows:
        if not isinstance(row, dict) or not str(row.get("decision") or "").strip():
            problems.append("approval row skipped: it must cite its approving decision")
        elif acting != "master_orchestrator":
            problems.append("approval row skipped: only master_orchestrator writes decisions.approvals")
        else:
            written = sm.append(
                "master_orchestrator", "decisions", "approvals",
                {**row, "handoff_id": handoff_id},
            )
            if not written.success:
                problems.append(f"approval row refused: {written.reason}")
            else:
                if on_board is None:
                    on_board = _board_unit_names(sm)
                unit = str(row.get("unit") or "").strip()
                if unit.lower() not in on_board:
                    problems.append(
                        f"approval row recorded for unit '{unit or '?'}', which is not on the "
                        "task board; create it with `create-unit` or correct the name"
                    )
    return problems


def _board_unit_names(sm) -> set[str]:
    """Lower-case ids and aliases of the units on the project's task board (read only)."""
    from core.engine.task_board import TaskBoard

    names: set[str] = set()
    for unit in TaskBoard(sm.project_id, projects_root=sm.projects_root).read_units():
        names.add(str(unit.get("unit_id") or "").lower())
        names.update(str(a).lower() for a in unit.get("aliases") or [])
    return names


_DEFAULT_MAX_PROMPT_TOKENS = 2_000_000


def _max_prompt_tokens() -> int:
    """Per-handoff prompt-count bound (system_config communication block)."""
    try:
        from core.utils.config import load_config

        value = (load_config().get("communication") or {}).get(
            "max_prompt_tokens_per_handoff"
        )
        return int(value) if value else _DEFAULT_MAX_PROMPT_TOKENS
    except Exception:
        return _DEFAULT_MAX_PROMPT_TOKENS


def apply_ingest(
    project_id: str,
    raw: str,
    agent_id: str | None = None,
    dispatch_receipt: dict | None = None,
    confirm_large: bool = False,
    note: str = "",
) -> IngestResult:
    """Parse `raw` and apply it to `project_id`'s governed state. Returns IngestResult.

    Raises only if the primary handoff cannot be recorded (a delegation failure is
    captured non-fatally in IngestResult.delegate_error).
    """
    from time import perf_counter

    from core.engine.response_parser import ResponseParser, status_ends_phase
    from core.engine.shared_state_manager import SharedStateManager, _decision_ident
    from core.engine.handoff_engine import HandoffEngine, _after_commit, _emit
    from core.adapters.sqlite_shared_state import StateCommitError
    from core.engine.orchestration_loop import OrchestrationLoop, LoopConfig, _next_phase
    from core.engine.agent_ids import normalize_agent_id

    started = perf_counter()
    parsed = ResponseParser().parse(raw)

    sm = SharedStateManager(project_id)
    state = sm.load()
    ci = state.get("core_identity", {})
    wf = state.get("workflow", {})
    phase = ci.get("current_phase", "intake")
    mode = wf.get("mode", "standard")
    loop = OrchestrationLoop(LoopConfig(project_id=project_id))
    acting = (normalize_agent_id(agent_id) or agent_id) if agent_id else loop._determine_next_agent(state)
    if (
        parsed.next_action == "advance_phase"
        and "next_action" in parsed.raw_wire
        and acting != "master_orchestrator"
        and not status_ends_phase(parsed.status)
    ):
        # prop-004: only master_orchestrator may force an advance with a bare
        # next_action; a worker must end its phase with a phase-ending status.
        parsed.next_action = "wait"
        parsed.parse_errors.append("advance_phase_requires_master_orchestrator")
    dispatch_verification = verify_manual_dispatch(
        project_id, acting, phase, dispatch_receipt
    )
    # A wrong receipt is refused whatever the reply asks for, before the first write,
    # so the dispatch it named stays open for a corrected ingest.
    if dispatch_verification["status"] in {"mismatch", "replayed", "unmatched", "superseded"}:
        raise RuntimeError(_receipt_refusal(project_id, acting, dispatch_verification))
    receipt_required = bool(dispatch_verification.get("required"))
    if parsed.next_action in {"advance_phase", "delegate"} and (
        receipt_required and not dispatch_verification.get("accepted")
    ):
        raise RuntimeError(
            "manual dispatch receipt gate blocked state-changing action: "
            f"{dispatch_verification['status']} — "
            f"{dispatch_verification['reason']}. Parent-side work needs a "
            f"self-dispatch first: uv run mas prompt {project_id} "
            "master_orchestrator --surface <s> --json"
        )
    completion_tokens = 0
    try:
        from core.utils.token_counter import TokenCounter
        completion_tokens = TokenCounter().count(raw)
    except Exception:
        completion_tokens = 0
    receipt_usage = dispatch_verification.get("usage", {}) or {}
    prompt_tokens = int(receipt_usage.get("input_tokens", 0) or 0)
    if "output_tokens" in receipt_usage:
        completion_tokens = int(receipt_usage["output_tokens"])
    # prop-010: refuse an implausible prompt count that carries no cache split
    # (a 300M figure was recorded once, prompt count including cache reads).
    has_split = bool(
        receipt_usage.get("cached_input_tokens")
        or receipt_usage.get("cache_creation_input_tokens")
    )
    bound = _max_prompt_tokens()
    large_note = ""
    if prompt_tokens > bound and not has_split:
        if not (confirm_large and note.strip()):
            raise ValueError(
                f"reported prompt count {prompt_tokens:,} exceeds the bound "
                f"{bound:,} and carries no cached split: pass --cached-input "
                "(and --cache-write), or --confirm-large with --note"
            )
        large_note = note.strip()
    warnings: list[str] = []
    unreadable = None
    if phase == "intake":
        from core.engine.intake_checker import spec_error

        unreadable = spec_error(sm.project_dir)
        if unreadable:
            warnings.append(unreadable)
    # prop-015: a reliability round leaves its verdict on the handoff record.
    verdict_fields: dict = {}
    if acting == "reliability_engineer":
        verdict_fields = {k: parsed.raw_wire[k] for k in ("defects", "rechecked", "kit")
                          if k in parsed.raw_wire}
        verdict = str(parsed.raw_wire.get("verdict") or "").strip().lower()
        if verdict in ("pass", "fail"):
            verdict_fields["verdict"] = verdict
        else:
            warnings.append(
                "reliability_engineer reply carries no verdict: the wire block needs "
                '"verdict": "pass" or "fail", with "defects", "rechecked" and "kit"'
            )
    if dispatch_receipt and prompt_tokens == 0:
        warnings.append(
            "receipt-bearing ingest records zero prompt tokens; record the "
            "provider counts with `mas log-tokens`"
        )
    if parsed.next_action == "advance_phase":
        from core.engine.lifecycle_guard import (
            check_phase_transition,
            check_standard_intake_advance,
        )

        gate = check_standard_intake_advance(phase, mode, acting)
        if gate.blocked:
            details = "; ".join(v.get("detail", "") for v in gate.violations)
            raise RuntimeError(
                "standard intake phase requires inquirer_agent before advancement"
                + (f": {details}" if details else "")
            )
        target_phase = _next_phase(phase, mode)
        task_board_data = None
        if target_phase == "execution":
            from core.engine.task_board import TaskBoard

            board = TaskBoard(project_id, projects_root=sm.projects_root)
            task_board_data = {"tasks": board.list_tasks()}
        transition_gate = check_phase_transition(
            phase=phase,
            target_phase=target_phase,
            mode=mode,
            project_dir=sm.project_dir,
            task_board_data=task_board_data,
            shared_state=state,
        )
        if transition_gate.blocked:
            details = []
            for violation in transition_gate.violations:
                label = violation.get("invariant", "phase-transition")
                detail = violation.get("detail") or violation.get("missing") or ""
                details.append(f"{label}: {detail}".rstrip(": "))
            raise RuntimeError(
                "phase transition blocked: " + "; ".join(details + [unreadable] * bool(unreadable))
            )

    # Record the agent's work as a governed handoff (master -> acting) and accept it.
    he = HandoffEngine()
    # prop-002: an ingest against a dispatch answers the pending handoff that
    # dispatch served, but only when the receipt names that very dispatch and
    # passed verification.
    served = dispatch_verification.get("served_handoff_id")
    if not (
        served
        and dispatch_receipt
        and str(dispatch_receipt.get("dispatch_id") or "")
        == dispatch_verification.get("dispatch_id")
        and dispatch_verification.get("accepted")
        and he._is_pending(sm, served)
    ):
        served = None
    # One staged commit holds the reply: on a migrated project the handoff, its
    # decisions, artifacts and the phase are written together or not at all.
    stage = None
    try:
        with sm.staged() as stage:
            handoff = he.create(
                sm=sm, from_agent="master_orchestrator", to_agent=acting, phase=phase,
                task_description=_task_text(parsed, phase),
                answers_handoff=served,
                payload={
                    "summary": parsed.reasoning or f"{acting} completed {phase}",
                    "artifacts_produced": parsed.artifacts,
                    "decisions_made": parsed.decisions,
                    "open_questions": [],
                    "constraints_for_next": [],
                    "shared_state_fields_modified": [],
                    "dispatch_verification": dispatch_verification,
                    **verdict_fields,
                },
                token_usage={
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                    "cached_input_tokens": int(
                        receipt_usage.get("cached_input_tokens", 0) or 0
                    ),
                },
            )
            hid = handoff.get("handoff_id", "")
            he.accept(sm=sm, handoff_id=hid)
            _lint_status(project_id, acting, phase, parsed.status, hid)
            warnings.extend(_record_approvals(sm, parsed.raw_wire, acting, hid))
            if served:
                he.complete(sm=sm, handoff_id=served, completed_by=hid)
            if dispatch_receipt:
                _emit(
                    sm, acting, "dispatch_receipt",
                    f"Manual dispatch receipt {dispatch_verification['status']}",
                    phase=phase, payload=dispatch_verification,
                )
            try:
                from core.db import record_manual_tokens, record_route_telemetry

                verification_status = str(dispatch_verification.get("status") or "")
                measurement_source = {
                    "provider_reported": "provider_reported",
                    "client_attested": "client_attested",
                    "operator_attested": "operator_attested",
                }.get(verification_status, "heuristic_estimate")
                token_kwargs = dict(
                    tokens_prompt=prompt_tokens,
                    tokens_completion=completion_tokens,
                    note=f"response ingested for {acting} (manual-mode output)",
                    measurement_source=measurement_source,
                    cached_input_tokens=receipt_usage.get("cached_input_tokens"),
                    cache_creation_input_tokens=receipt_usage.get(
                        "cache_creation_input_tokens"
                    ),
                    billable_input_tokens=receipt_usage.get("billable_input_tokens"),
                    provider=dispatch_verification.get("reported_provider"),
                    model=dispatch_verification.get("reported_model"),
                    provider_request_id=receipt_usage.get("provider_request_id"),
                    stable_prefix_sha256=dispatch_verification.get("stable_prefix_sha256"),
                    confirm_large_note=large_note or None,
                )
                route_metadata = None
                if dispatch_verification.get("accepted") and receipt_usage:
                    route_metadata = {
                        "project_id": project_id,
                        "agent_id": acting,
                        "route_action_id": dispatch_verification.get("route_action_id"),
                        "dispatch_id": dispatch_verification.get("dispatch_id"),
                        "provider_catalog": dispatch_verification.get("provider_catalog"),
                        "provider": dispatch_verification.get("reported_provider"),
                        "model": dispatch_verification.get("selected_model"),
                        "provider_reported_model": dispatch_verification.get("reported_model"),
                        "provider_request_id": receipt_usage.get("provider_request_id"),
                        "profile": dispatch_verification.get("profile"),
                        "phase": phase,
                        "source": dispatch_verification.get("source"),
                        "verification_source": dispatch_verification.get("evidence"),
                        "stable_prefix_sha256": dispatch_verification.get(
                            "stable_prefix_sha256"
                        ),
                        "input_tokens": receipt_usage.get("input_tokens"),
                        "output_tokens": receipt_usage.get("output_tokens"),
                        "cached_input_tokens": receipt_usage.get("cached_input_tokens"),
                        "cache_creation_input_tokens": receipt_usage.get(
                            "cache_creation_input_tokens"
                        ),
                        "billable_input_tokens": receipt_usage.get("billable_input_tokens"),
                        "success": True,
                    }
                if stage is None:
                    record_manual_tokens(project_id, acting, **token_kwargs)
                    if route_metadata:
                        record_route_telemetry(route_metadata)
                else:
                    # Migrated project: the token record and the route row ride the
                    # handoff's transaction, so all three are in SQL together or not at all.
                    from core.db import _resolved_sqlite_path
                    from core.engine.route_telemetry import RouteTelemetryStore

                    store = (
                        RouteTelemetryStore(_resolved_sqlite_path(None))
                        if route_metadata else None
                    )

                    def write_ledger(conn) -> None:
                        record_manual_tokens(project_id, acting, conn=conn, **token_kwargs)
                        if store is not None:
                            store.record_on(conn, route_metadata)

                    stage.extras.append(write_ledger)
            except Exception:
                if stage is not None:
                    raise

            # One observability sample per ingest (prop-020-a2), written once the
            # ingest has committed: after the staged commit on a migrated project, so a
            # refused ingest leaves none. Unmigrated: after the last write above.
            from core.engine.observability import correlation_id_from_state, sample_call

            _after_commit(sm, lambda: sample_call(
                "ingest.manual", project_id=project_id, actor=acting, started=started,
                correlation_id=correlation_id_from_state(state),
                details={
                    "phase": phase, "handoff_id": hid,
                    "dispatch_id": dispatch_verification.get("dispatch_id"),
                    "dispatch_status": dispatch_verification.get("status"),
                    "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                },
            ))

            result = IngestResult(
                phase_before=phase, phase_after=phase, acting_agent=acting,
                status=parsed.status, action=parsed.next_action, handoff_id=hid,
                next_agent=parsed.next_agent, decisions=len(parsed.decisions),
                artifacts=len(parsed.artifacts), prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=prompt_tokens + completion_tokens,
                parse_errors=list(parsed.parse_errors),
                knowledge_request=parsed.knowledge_request,
                dispatch_verification=dispatch_verification,
                completed_handoff_id=served,
                warnings=warnings,
            )

            # Persist wire-protocol decisions and artifact references in the canonical
            # projection as well as the handoff payload.
            from core.engine.orchestration_loop import unknown_withdrawals
            from core.engine.prompt_assembler import withdrawn_ids

            if acting == "master_orchestrator":
                warnings.extend(unknown_withdrawals(parsed.decisions, sm.load()))
            for decision in parsed.decisions:
                normalized = dict(decision)
                if "decision_id" not in normalized and normalized.get("id"):
                    normalized["decision_id"] = normalized["id"]
                if "value" not in normalized and "v" in normalized:
                    normalized["value"] = normalized["v"]
                if "rationale" not in normalized and "rat" in normalized:
                    normalized["rationale"] = normalized["rat"]
                if "alternatives_considered" not in normalized and "alt" in normalized:
                    normalized["alternatives_considered"] = normalized["alt"]
                if "related_to" not in normalized and "rel" in normalized:
                    normalized["related_to"] = normalized["rel"]
                if acting != "master_orchestrator" and withdrawn_ids(normalized):
                    normalized["decided_by"] = acting  # so that it withdraws nothing
                    warnings.append("withdraw: ignored: only master_orchestrator withdraws "
                                    "a plan entry")
                appended = sm.append(
                    "master_orchestrator", "decisions", "decision_log", normalized
                )
                if not appended:
                    warnings.append(
                        f"decision {_decision_ident(normalized) or '(unidentified)'} was not "
                        f"recorded: {appended.reason}"
                    )
            for artifact in parsed.artifacts:
                sm.append(
                    "master_orchestrator", "artifacts", "documents", artifact
                )

            if acting == "hr_agent" and parsed.deployment_plan:
                from core.engine.orchestration_loop import store_deployment_plan

                written = store_deployment_plan(sm, parsed.deployment_plan)
                if not written:
                    warnings.append(f"the deployment plan was not recorded: {written.reason}")

            for skill in parsed.skills_used or []:
                try:
                    skill_name = skill.get("name") or skill.get("skill")
                    if skill_name:
                        _emit(
                            sm, acting, "skill_completed",
                            f"Manual response reported skill use: {skill_name}",
                            phase=phase,
                            payload={"skill": str(skill_name), "source": "manual_wire"},
                        )
                except Exception:
                    pass

            if parsed.next_action == "advance_phase":
                new_phase = _next_phase(phase, mode)
                snapshot_path = sm.snapshot(phase)
                written = sm.write(
                    "master_orchestrator", "core_identity", "current_phase", new_phase,
                    transition={"actor": acting, "artifacts": parsed.artifacts,
                                "snapshot": snapshot_path.name, "source": "manual_ingest"},
                )
                kept = ("nothing of the reply was written" if stage is not None
                        else "the reply's handoff and decisions are recorded")
                if not written:
                    raise RuntimeError(
                        f"phase transition {phase} -> {new_phase} was not committed, the phase is "
                        f"unchanged ({kept}): {written.guidance or written.reason}"
                    )
                completed = sm.load().get("workflow", {}).get("completed_phases", []) or []
                if phase not in completed:
                    sm.append("master_orchestrator", "workflow", "completed_phases", phase)
                if new_phase == "closed":
                    written = sm.write("master_orchestrator", "core_identity", "status", "closed")
                    if not written:
                        raise RuntimeError(
                            f"the status closed was not committed ({kept}): "
                            f"{written.guidance or written.reason}"
                        )
                    result.closed = True
                result.phase_after = new_phase
    except StateCommitError as exc:
        if stage is None or parsed.next_action != "advance_phase":
            raise
        raise RuntimeError(
            f"phase transition {phase} -> {target_phase} was not committed, the phase is "
            "unchanged (nothing of the reply was written and the dispatch is still "
            f"open, so ingest it again): {exc}"
        ) from exc

    from core.engine.task_board import close_reported_tasks

    result.tasks_closed = close_reported_tasks(
        project_id, parsed.raw_wire.get("tasks_completed"), warnings, sm.projects_root)

    delegating = parsed.next_action == "delegate" and parsed.next_agent
    entry_id: dict = {}
    if parsed.plan_entries:
        if not delegating:
            warnings.append("plan_entry ignored: the reply delegates nothing")
        elif acting != "master_orchestrator":
            warnings.append("plan_entry ignored: only master_orchestrator names a plan entry")
        else:
            from core.engine.orchestration_loop import resolve_plan_entries
            from core.engine.prompt_assembler import PLAN_ENTRY

            [entry], problems = resolve_plan_entries(
                parsed.plan_entries, [parsed.next_agent], sm.load())
            warnings.extend(problems)
            if entry:
                entry_id = {PLAN_ENTRY: entry[PLAN_ENTRY]}
    if delegating:
        # master_orchestrator is the delegation authority (a worker cannot delegate itself).
        nxt = normalize_agent_id(parsed.next_agent) or parsed.next_agent
        try:
            dh = he.create(
                sm=sm, from_agent="master_orchestrator", to_agent=nxt, phase=phase,
                task_description=_delegation_task(parsed, nxt, acting, phase),
                payload={"summary": parsed.reasoning or "delegation",
                         "record_kind": "delegation", **entry_id,
                         "artifacts_produced": [], "decisions_made": [],
                         "open_questions": [], "constraints_for_next": [],
                         "shared_state_fields_modified": []},
            )
            result.delegated_to = nxt
            result.delegation_handoff_id = dh.get("handoff_id", "")
        except Exception as exc:
            result.delegate_error = str(exc)
    return result
