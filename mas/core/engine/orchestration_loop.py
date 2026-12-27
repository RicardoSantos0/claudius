"""
Orchestration Loop
Autonomous execution engine for the Governed Multi-Agent Delivery System.

Drives a project through its phases by:
  1. Determining which agent runs next (from shared state)
  2. Assembling a context-aware prompt (PromptAssembler)
  3. Calling the agent via AgentRunner
  4. Parsing the wire-protocol response (ResponseParser)
  5. Executing the response: handoffs, phase advances, decisions, artifacts
  6. Handling consultation (ConsultationEngine + per-consultant agent calls)
  7. Handling NotebookLM KNOWLEDGE_REQUESTs (subprocess to ask_question.py)
  8. Pausing at phase boundaries for human confirmation (unless --auto)

Usage:
    from core.engine.orchestration_loop import OrchestrationLoop, LoopConfig
    config = LoopConfig(project_id="proj-YYYYMMDD-NNN-...", auto=True)
    result = OrchestrationLoop(config).run()
"""

from __future__ import annotations

import concurrent.futures
import dataclasses
import subprocess
import sys
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

import yaml

from core.paths import repo_root

logger = logging.getLogger(__name__)

ROOT = repo_root()  # repo root (holds agents/, skills/)

# ---------------------------------------------------------------------------
# Config / result types
# ---------------------------------------------------------------------------

@dataclass
class LoopConfig:
    project_id: str
    max_steps: int = 50
    auto: bool = False                # skip human checkpoints
    target_phase: str | None = None   # stop after this phase completes
    max_agent_retries: int = 2        # per-agent consecutive error limit
    execution_profile: str | None = None  # explicit semantic route override
    model_override: str | None = None     # explicit provider model override
    provider_override: str | None = None  # explicit provider override
    provider_catalog: str | None = None   # explicit configured provider catalog


class StopReason(str, Enum):
    MAX_STEPS        = "max_steps"
    UNANIMOUS_RISK   = "unanimous_risk"
    CONSULTATION_REQUIRED = "consultation_required"
    HUMAN_ESCALATION = "human_escalation"
    PROJECT_CLOSED   = "project_closed"
    PHASE_CHECKPOINT = "phase_checkpoint"
    TARGET_REACHED   = "target_reached"
    ERROR            = "error"


@dataclass
class LoopResult:
    stopped_at_step: int
    reason: StopReason
    last_agent: str
    last_phase: str
    message: str = ""


# ---------------------------------------------------------------------------
# Internal exceptions
# ---------------------------------------------------------------------------

class _EscalationRequired(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


# ---------------------------------------------------------------------------
# Phase progression
# ---------------------------------------------------------------------------

from core.engine.shared_state_manager import STANDARD_PHASES  # noqa: E402
from core.engine.agent_ids import normalize_agent_id, is_consultant_panel_alias  # noqa: E402

_LITE_PHASES = ("intake", "execution", "closed")

def _next_phase(current: str, mode: str = "standard") -> str:
    phases = _LITE_PHASES if mode == "lite" else STANDARD_PHASES
    try:
        idx = phases.index(current)
        return phases[idx + 1] if idx + 1 < len(phases) else "closed"
    except ValueError:
        return "closed"


# ---------------------------------------------------------------------------
# OrchestrationLoop
# ---------------------------------------------------------------------------

class OrchestrationLoop:
    """
    Runs the MAS project lifecycle autonomously.

    Instantiate with a LoopConfig, call .run(). The loop reads and writes
    shared state on every iteration — resume-safe by design.
    """

    def __init__(self, config: LoopConfig) -> None:
        self.config = config
        self._pending_consultation_synthesis: Any = None
        # A NotebookLM answer, for whichever agent the next step dispatches.
        self._pending_grounded_context: str = ""
        # Requested skill text, or a notice saying why none came, keyed by the agent that
        # sent the skill_request, so only that agent's next prompt carries it (IOP-27).
        self._pending_skill_sections: dict[str, list[str]] = {}
        # skill_requests answered in a row per agent; reset when MAS acts on a response.
        self._skill_requests_in_a_row: dict[str, int] = {}
        self._pending_deployment_plan: list[dict] = []   # set when HR returns a deploy plan
        self._agent_error_counts: dict[str, int] = {}
        self._recorded_skill_recommendations: set[tuple[str, str, str]] = set()
        # (agent_id, skill) pairs whose inlined text has been audited this run.
        self._recorded_inline_skills: set[tuple[str, str]] = set()
        # Lazy-loaded helpers
        self._runner = None
        self._assembler = None

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    def run(self) -> LoopResult:
        """Main loop. Reads state each iteration. Never raises."""
        step = 0
        last_agent = "master_orchestrator"
        last_phase = "intake"

        try:
            while step < self.config.max_steps:
                state = self._load_state()
                last_phase = state.get("core_identity", {}).get("current_phase", last_phase)
                status = state.get("core_identity", {}).get("status", "active")

                if status == "closed":
                    return LoopResult(step, StopReason.PROJECT_CLOSED, last_agent, last_phase,
                                      "Project is already closed.")

                pending_agents = self._determine_pending_agents(state)
                for pending in pending_agents:
                    self._missing_intake(pending, state)  # stops before a paid call

                if not pending_agents:
                    # ── Master's turn ──────────────────────────────────────────
                    agent_id = "master_orchestrator"
                    last_agent = agent_id
                    self._print_step(step + 1, agent_id, last_phase)

                    agent_resp = self._dispatch_agent(agent_id, state)
                    parsed = self._parse_response(agent_resp.raw_text)

                    status_tag = f" [{parsed.status}]" if parsed.status else ""
                    action_tag = f" -> {parsed.next_action}" if parsed.next_action not in ("", "wait") else ""
                    agent_tag = (f":{parsed.next_agents_label}" if parsed.parallel_agents
                                 else f":{parsed.next_agent}" if parsed.next_agent else "")
                    print(f"  tokens={agent_resp.tokens_used}{status_tag}{action_tag}{agent_tag}")

                    for err in parsed.parse_errors:
                        print(f"  [parse_warn] {err}")

                    if parsed.knowledge_request:
                        answer = self._handle_knowledge_request(parsed.knowledge_request)
                        self._pending_grounded_context = self._knowledge_context(answer)
                        print("  [notebooklm] grounded context injected for next step")

                    if parsed.skill_request and self._answer_skill_request(
                            agent_id, parsed.skill_request, last_phase):
                        self._record_skills_used(agent_id, parsed.skills_used, last_phase)
                        step += 1
                        continue

                    self._skill_requests_in_a_row.pop(agent_id, None)
                    self._record_skills_used(agent_id, parsed.skills_used, last_phase)
                    stop = self._execute_master_actions(parsed, state)
                    if stop:
                        return stop

                elif len(pending_agents) == 1:
                    # ── Single sub-agent ───────────────────────────────────────
                    agent_id = pending_agents[0]
                    last_agent = agent_id
                    self._print_step(step + 1, agent_id, last_phase)

                    agent_resp = self._dispatch_agent(agent_id, state)
                    parsed = self._parse_response(agent_resp.raw_text)

                    status_tag = f" [{parsed.status}]" if parsed.status else ""
                    action_tag = f" -> {parsed.next_action}" if parsed.next_action not in ("", "wait") else ""
                    print(f"  tokens={agent_resp.tokens_used}{status_tag}{action_tag}")

                    for err in parsed.parse_errors:
                        print(f"  [parse_warn] {err}")

                    if parsed.knowledge_request:
                        answer = self._handle_knowledge_request(parsed.knowledge_request)
                        self._pending_grounded_context = self._knowledge_context(answer)
                        print("  [notebooklm] grounded context injected for next step")

                    if parsed.skill_request and self._answer_skill_request(
                            agent_id, parsed.skill_request, last_phase):
                        self._record_skills_used(agent_id, parsed.skills_used, last_phase)
                        step += 1
                        continue

                    self._skill_requests_in_a_row.pop(agent_id, None)
                    missing = self._record_intake_reply(agent_id, parsed, agent_resp)
                    if parsed.next_action == "escalate":
                        reason = parsed.reasoning or f"Agent '{agent_id}' requested escalation."
                        raise _EscalationRequired(f"{reason} {missing}".rstrip())

                    self._accept_pending_handoff(state, agent_id, parsed)
                    self._record_subagent_output(agent_id, parsed)
                    if missing:
                        raise _EscalationRequired(missing)

                else:
                    # ── Parallel sub-agents ────────────────────────────────────
                    ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
                    print(f"[step {step + 1:>3}] {ts}  [parallel ×{len(pending_agents)}] "
                          f"{' | '.join(pending_agents)}  phase={last_phase}")

                    parallel_results = self._dispatch_agents_parallel(pending_agents, state)
                    missing = ""

                    for p_id, p_resp, p_parsed in parallel_results:
                        tok = p_resp.tokens_used or 0
                        print(f"  [{p_id}] status={p_parsed.status} tok={tok}")
                        for err in p_parsed.parse_errors:
                            print(f"  [parse_warn:{p_id}] {err}")
                        if p_parsed.next_action == "escalate":
                            missing = self._record_intake_reply(p_id, p_parsed, p_resp) or missing
                            reason = p_parsed.reasoning or f"Agent '{p_id}' requested escalation."
                            raise _EscalationRequired(f"{reason} {missing}".rstrip())
                        if p_parsed.skill_request and self._answer_skill_request(
                                p_id, p_parsed.skill_request, last_phase):
                            # The task stays open, so the next step dispatches this
                            # agent again, with its own requested text only.
                            self._record_skills_used(p_id, p_parsed.skills_used, last_phase)
                            continue
                        self._skill_requests_in_a_row.pop(p_id, None)
                        missing = self._record_intake_reply(p_id, p_parsed, p_resp) or missing
                        self._accept_pending_handoff(state, p_id, p_parsed)
                        self._record_subagent_output(p_id, p_parsed)

                    if parallel_results:
                        last_agent = parallel_results[-1][0]
                    if missing:
                        raise _EscalationRequired(missing)

                # Phase boundary check (all paths)
                new_state = self._load_state()
                new_phase = new_state.get("core_identity", {}).get("current_phase", last_phase)
                if new_phase != last_phase:
                    print(f"\n  [phase] {last_phase} → {new_phase}")
                    last_phase = new_phase

                    if self.config.target_phase and last_phase == self.config.target_phase:
                        return LoopResult(step + 1, StopReason.TARGET_REACHED,
                                          last_agent, last_phase,
                                          f"Reached target phase '{last_phase}'.")

                    stop = self._human_checkpoint(last_phase, new_state)
                    if stop:
                        return stop

                step += 1

            return LoopResult(step, StopReason.MAX_STEPS, last_agent, last_phase,
                              f"Reached max_steps={self.config.max_steps}")

        except _EscalationRequired as e:
            return LoopResult(step, StopReason.HUMAN_ESCALATION, last_agent, last_phase,
                              e.message)
        except KeyboardInterrupt:
            return LoopResult(step, StopReason.PHASE_CHECKPOINT, last_agent, last_phase,
                              "Interrupted by user.")
        except Exception as e:
            return LoopResult(step, StopReason.ERROR, last_agent, last_phase, str(e))

    # ------------------------------------------------------------------
    # Agent dispatch
    # ------------------------------------------------------------------

    def _dispatch_agent(self, agent_id: str, state: dict,
                        kind: str | None = None,
                        shared_grounded: str | None = None) -> "_AgentResponse":
        from core.engine.agent_runner import AgentRunner
        from core.engine.execution_profile_router import ExecutionProfileRouter
        from core.engine.prompt_assembler import (
            DISPATCH_KIND_KEY,
            DISPATCH_MAIN,
            DISPATCH_SUB_AGENT,
            SKILL_DELIVERY_INLINE,
            SKILL_DELIVERY_KEY,
            SKILL_REQUEST_LIMIT,
            SKILL_REQUESTS_LEFT_KEY,
            PromptAssembler,
        )

        canonical_agent_id = normalize_agent_id(agent_id) or agent_id

        if self._assembler is None:
            self._assembler = PromptAssembler(agents_dir=ROOT / "agents")

        phase = state.get("core_identity", {}).get("current_phase", "intake")
        # This prompt goes to an AgentRunner API adapter, which makes no tool calls, so
        # the agent cannot load a skill itself: the assembler inlines the REQUIRED skills
        # it is authorized for instead of naming a command (IOP-22). The dispatch kind
        # and the requests left tell it what a skill_request leads to (IOP-27).
        extra_ctx = dict(self._build_extra_context(canonical_agent_id, shared_grounded) or {})
        extra_ctx[SKILL_DELIVERY_KEY] = SKILL_DELIVERY_INLINE
        extra_ctx[DISPATCH_KIND_KEY] = kind or (
            DISPATCH_MAIN if canonical_agent_id == "master_orchestrator"
            else DISPATCH_SUB_AGENT
        )
        extra_ctx[SKILL_REQUESTS_LEFT_KEY] = max(
            0, SKILL_REQUEST_LIMIT - self._skill_requests_in_a_row.get(canonical_agent_id, 0)
        )
        self._record_skill_recommendations(state, phase=phase)

        # Inject pending handoff task description for sub-agents
        if canonical_agent_id != "master_orchestrator":
            task_ctx = self._pending_handoff_context(canonical_agent_id, state)
            if task_ctx:
                extra_ctx["pending_task"] = task_ctx

        prompt = self._assembler.assemble(canonical_agent_id, state,
                                          extra_context=extra_ctx)
        prompt_metadata = getattr(self._assembler, "last_prompt_metadata", {})

        prompt += self._intake_reply_request(canonical_agent_id, state)

        route_override = self._pending_route_override(canonical_agent_id, state)
        router = ExecutionProfileRouter()
        selection = router.resolve(
            canonical_agent_id,
            phase,
            explicit_profile=(self.config.execution_profile
                              or route_override.get("profile")),
            explicit_model=(self.config.model_override
                            or route_override.get("model")),
            explicit_provider=(self.config.provider_override
                               or route_override.get("provider")),
            risk_level=self._project_risk_level(state),
            retry_count=self._agent_error_counts.get(canonical_agent_id, 0),
            provider_catalog=(self.config.provider_catalog
                              or route_override.get("catalog")),
            live=True,
        )
        route_action_id = router.record_route_selection(
            self.config.project_id,
            selection,
            prompt_metadata=prompt_metadata,
        )
        route_selection = selection.to_dict()
        route_selection["route_action_id"] = route_action_id
        stable_prefix = (prompt_metadata.get("stable_prefix", {}) or {}).get(
            "sha256"
        )
        if stable_prefix:
            route_selection["stable_prefix_sha256"] = stable_prefix

        from core.utils.config import load_config
        max_tokens = load_config().get("llm", {}).get("max_tokens", 4096)

        candidates = list(selection.candidates or [])
        if not candidates:
            candidates = [{
                "provider": selection.provider,
                "model": selection.model,
                "reasoning_effort": selection.reasoning_effort,
                "fallback_on": [],
            }]
        start_index = max(0, int(selection.selected_candidate_index))
        result: dict = {}
        attempts = [
            index for index in range(start_index, len(candidates))
            if not candidates[index].get("excluded")
        ]
        for position, candidate_index in enumerate(attempts):
            candidate = candidates[candidate_index]
            active_route = {
                **route_selection,
                "provider": candidate["provider"],
                "model": candidate["model"],
                "reasoning_effort": candidate.get("reasoning_effort"),
                "active_candidate_index": candidate_index,
                "execution_status": (
                    "primary_attempt"
                    if candidate_index == 0
                    else "fallback_attempt"
                ),
            }
            runner = AgentRunner(
                model=str(candidate["model"]),
                provider=str(candidate["provider"]),
                route_selection=active_route,
                reasoning_effort=candidate.get("reasoning_effort"),
            )
            result = runner.run(
                agent_id=canonical_agent_id,
                prompt=prompt,
                project_id=self.config.project_id,
                max_tokens=max_tokens,
            )
            has_next = position + 1 < len(attempts)
            if not has_next or not router.should_fallback(candidate, result):
                break
            from core.engine.event_recorder import EventRecorder

            next_candidate = candidates[attempts[position + 1]]
            EventRecorder().record_simple(
                project_id=self.config.project_id,
                actor=canonical_agent_id,
                action_type="dispatch_fallback",
                intent=(
                    f"Approved model fallback after "
                    f"{result.get('error_type', 'unclassified')} failure"
                ),
                phase=phase,
                payload={
                    "dispatch_id": selection.dispatch_id,
                    "from": {
                        "provider": candidate["provider"],
                        "model": candidate["model"],
                    },
                    "to": {
                        "provider": next_candidate["provider"],
                        "model": next_candidate["model"],
                    },
                    "error_type": result.get("error_type"),
                },
            )

        text = result.get("text", "")
        tokens = result.get("tokens_used", 0)

        if result.get("error"):
            if not result.get("retryable", True):
                raise Exception(f"Non-retryable error from '{canonical_agent_id}': {result['error']}")
            self._agent_error_counts[canonical_agent_id] = (
                self._agent_error_counts.get(canonical_agent_id, 0) + 1
            )
            if self._agent_error_counts[canonical_agent_id] > self.config.max_agent_retries:
                raise Exception(f"Agent '{canonical_agent_id}' failed {self.config.max_agent_retries+1} "
                                f"times: {result['error']}")
            print(f"  [agent_error] {canonical_agent_id}: {result['error']} "
                  f"(retry {self._agent_error_counts[canonical_agent_id]}/{self.config.max_agent_retries})")
            text = ""
        else:
            self._agent_error_counts.pop(canonical_agent_id, None)
            self._record_inline_skill_delivery(canonical_agent_id, prompt_metadata)

        return _AgentResponse(agent_id=canonical_agent_id, raw_text=text, tokens_used=tokens)

    @staticmethod
    def _project_risk_level(state: dict) -> str | None:
        value = state.get("project_definition", {}).get("risk_classification")
        return str(value) if value not in (None, "") else None

    def _pending_route_override(self, agent_id: str, state: dict) -> dict[str, str]:
        """Read an optional explicit routing request from the pending handoff."""
        history = state.get("workflow", {}).get("handoff_history", [])
        for handoff in reversed(history):
            try:
                from core.engine.handoff_engine import HandoffEngine
                expanded = HandoffEngine.expand(handoff)
            except Exception:
                expanded = handoff
            target = normalize_agent_id(expanded.get("to_agent")) or expanded.get("to_agent")
            acceptance = expanded.get("acceptance", {})
            acceptance_status = (
                acceptance.get("status")
                if isinstance(acceptance, dict)
                else expanded.get("acc")
            )
            if target != agent_id or acceptance_status not in {"pending", "accepted"}:
                continue
            payload = expanded.get("payload", {}) or {}
            routing = payload.get("routing", {}) if isinstance(payload, dict) else {}
            hr_params = (
                payload.get("hr_suggested_params", {})
                if isinstance(payload, dict)
                else {}
            )
            result = {
                "profile": str(
                    routing.get("execution_profile")
                    or routing.get("profile")
                    or hr_params.get("model_profile")
                    or ""
                ),
                "model": str(routing.get("model_override") or routing.get("model") or ""),
                "provider": str(routing.get("provider_override") or routing.get("provider") or ""),
            }
            catalog = routing.get("provider_catalog") or routing.get("catalog")
            if catalog:
                result["catalog"] = str(catalog)
            return result
        return {}

    def _answer_skill_request(
        self,
        agent_id: str,
        skill_request: dict,
        phase: str,
    ) -> bool:
        """Answer a skill_request unless the agent has sent SKILL_REQUEST_LIMIT in a row.

        Returns True when MAS answered it; the caller then acts on nothing else in the
        response. Returns False once the limit is reached: MAS ignores the request and
        the caller acts on the rest of the response, so no agent holds its task open
        forever. The caller resets the count whenever it acts on a response.
        """
        from core.engine.prompt_assembler import SKILL_REQUEST_LIMIT

        agent_id = normalize_agent_id(agent_id) or agent_id
        sent = self._skill_requests_in_a_row.get(agent_id, 0)
        if sent >= SKILL_REQUEST_LIMIT:
            print(f"  [skill] {agent_id}: skill_request ignored after {sent} in a row")
            try:
                from core.engine.event_recorder import EventRecorder
                EventRecorder().record_simple(
                    project_id=self.config.project_id,
                    actor=agent_id,
                    action_type="skill_request_ignored",
                    intent=f"skill_request ignored after {sent} in a row",
                    phase=phase,
                    payload={"skill_request": skill_request, "limit": SKILL_REQUEST_LIMIT},
                )
            except Exception as exc:
                logger.debug("orchestration loop step failed (non-blocking): %s", exc)
            return False
        self._skill_requests_in_a_row[agent_id] = sent + 1
        self._handle_skill_request(agent_id, skill_request, phase)
        return True

    def _handle_skill_request(
        self,
        agent_id: str,
        skill_request: dict,
        phase: str,
    ) -> None:
        """Authorize and render an agent-requested skill as a controlled MAS step.

        The skill's text, or a notice saying why none came, is queued for the agent that
        asked, and only that agent's next prompt carries it (IOP-27).
        """
        from core.engine.prompt_assembler import (
            REQUESTED_SKILL_CHAR_CAP,
            notice_section,
            skill_section,
        )

        agent_id = normalize_agent_id(agent_id) or agent_id
        queue = self._pending_skill_sections.setdefault(agent_id, [])
        skill_name = skill_request.get("name") or skill_request.get("skill")
        if not skill_name:
            queue.append(notice_section(
                "", 'Your skill_request named no skill, so MAS delivered nothing. Name '
                    'the skill in "name".'
            ))
            return
        query = str(skill_request.get("query", ""))
        required = bool(skill_request.get("required", False))
        try:
            from core.engine.skill_bridge import SkillBridge
            from core.engine.event_recorder import EventRecorder
            bridge = SkillBridge()
            EventRecorder().record_simple(
                project_id=self.config.project_id,
                actor=agent_id,
                action_type="skill_requested",
                intent=f"Skill requested: {skill_name}",
                phase=phase,
                payload={"skill": skill_name, "query": query, "required": required},
            )
            result = bridge.invoke(agent_id, str(skill_name), query,
                                   project_id=self.config.project_id)
            if not result.success:
                print(f"  [skill] {skill_name}: {result.outcome}")
                reason = {
                    "denied": "you are not authorized for it",
                    "skill_not_found": "no installed skill has that name",
                }.get(result.outcome, f"the request ended with outcome {result.outcome}")
                queue.append(notice_section(
                    str(skill_name), f"MAS did not deliver `{skill_name}`: {reason}."
                ))
                return
            skill = bridge.get_skill(str(skill_name))
            key = skill.key if skill is not None else str(skill_name)
            rendered = bridge.render_skill_prompt(
                agent_id, str(skill_name), query, project_id=self.config.project_id,
                char_cap=REQUESTED_SKILL_CHAR_CAP,
            )
            queue.append(skill_section(key, rendered))
            EventRecorder().record_simple(
                project_id=self.config.project_id,
                actor=agent_id,
                action_type="skill_completed",
                intent=f"Skill prompt rendered: {skill_name}",
                phase=phase,
                payload={
                    "skill": skill_name,
                    "query": query,
                    "outcome": "rendered_prompt",
                },
            )
            print(f"  [skill] {skill_name} prompt rendered for {agent_id}'s next prompt")
        except Exception as exc:
            print(f"  [skill_warn] {skill_name}: {exc}")
            queue.append(notice_section(
                str(skill_name), f"MAS could not deliver `{skill_name}`: {exc}"
            ))

    def _record_skills_used(
        self,
        agent_id: str,
        skills_used: list[dict],
        phase: str,
    ) -> None:
        if not skills_used:
            return
        try:
            from core.engine.event_recorder import EventRecorder
            recorder = EventRecorder()
            for item in skills_used:
                name = item.get("name") or item.get("skill")
                if not name:
                    continue
                recorder.record_simple(
                    project_id=self.config.project_id,
                    actor=agent_id,
                    action_type="skill_completed",
                    intent=f"Agent reported skill used: {name}",
                    phase=phase,
                    payload=item,
                )
        except Exception as exc:
            logger.debug("orchestration loop step failed (non-blocking): %s", exc)

    def _record_skill_recommendations(
        self,
        state: dict,
        *,
        phase: str | None = None,
        event: str | None = None,
        changed_paths: list[str] | None = None,
        status: str | None = None,
    ) -> None:
        """Record required/recommended skill triggers as typed events."""
        try:
            from core.engine.skill_trigger import SkillTriggerPolicy
            from core.engine.event_recorder import EventRecorder
            from core.utils.config import resolve_project_dir
            policy = SkillTriggerPolicy()
            project_dir = resolve_project_dir(self.config.project_id,
                                              projects_root=ROOT / "mas" / "projects")
            recs = policy.recommendations_for(
                state=state,
                project_dir=project_dir,
                event=event,
                phase=phase,
                changed_paths=changed_paths or [],
                status=status,
            )
            recorder = EventRecorder()
            for rec in recs:
                key = (self.config.project_id, rec.rule_id, rec.skill)
                if key in self._recorded_skill_recommendations:
                    continue
                recorder.record_simple(
                    project_id=self.config.project_id,
                    actor="system",
                    action_type="skill_recommended",
                    intent=f"Recommended skill: {rec.skill}",
                    phase=phase,
                    rule_id=rec.rule_id,
                    payload={
                        "skill": rec.skill,
                        "required": rec.required,
                        "reason": rec.reason,
                        "event": event,
                    },
                )
                self._recorded_skill_recommendations.add(key)
        except Exception as exc:
            logger.debug("orchestration loop step failed (non-blocking): %s", exc)

    def _record_inline_skill_delivery(self, agent_id: str, prompt_metadata: Any) -> None:
        """Audit REQUIRED skill text that reached a model inline, once per agent and skill.

        For a runtime with no loader, inline text is what loading a skill means, so it
        goes through SkillBridge.invoke and lands as a skill_invoked event marked
        delivery=inline, which is the event `mas doctor` counts against REQUIRED
        recommendations. The caller records it only after the provider call returned
        without error: an assembled prompt that never reached a model delivered nothing.
        """
        agent_id = normalize_agent_id(agent_id) or agent_id
        delivery = (
            prompt_metadata.get("skill_delivery")
            if isinstance(prompt_metadata, dict) else None
        )
        # The record names the agent it was assembled for. Parallel dispatch shares one
        # assembler, so a record for another agent is skipped rather than misattributed.
        if not isinstance(delivery, dict) or delivery.get("agent_id") != agent_id:
            return
        pending = [
            str(item["skill"])
            for item in delivery.get("inlined", [])
            if isinstance(item, dict) and item.get("skill")
            and (agent_id, str(item["skill"])) not in self._recorded_inline_skills
        ]
        if not pending:
            return
        try:
            from core.engine.shared_state_manager import SharedStateManager
            from core.engine.skill_bridge import SkillBridge
            sm = SharedStateManager(self.config.project_id)
            if not sm.exists():
                return
            # Audit beside the project's own state, whether its folder is flat or nested.
            bridge = SkillBridge(projects_root=sm.project_dir.parent)
            for skill in pending:
                bridge.invoke(
                    agent_id,
                    skill,
                    "inline delivery",
                    project_id=self.config.project_id,
                    delivery="inline",
                )
                self._recorded_inline_skills.add((agent_id, skill))
        except Exception as exc:
            logger.debug("inline skill audit failed (non-blocking): %s", exc)

    def _determine_pending_agents(self, state: dict) -> list[str]:
        """
        Return the list of agents with pending handoffs (in handoff order).
        Empty list means no pending handoffs → master_orchestrator's turn.
        Parallel handoffs issued in the same master step all appear as pending.
        """
        history = state.get("workflow", {}).get("handoff_history", [])
        pending: list[str] = []
        seen: set[str] = set()
        for ho in history:
            try:
                from core.engine.handoff_engine import HandoffEngine
                expanded = HandoffEngine.expand(ho)
            except Exception:
                expanded = ho
            if expanded.get("acceptance", {}).get("status") == "pending":
                raw = expanded.get("to_agent", "")
                agent_id = normalize_agent_id(raw) or raw
                if agent_id and agent_id not in seen:
                    pending.append(agent_id)
                    seen.add(agent_id)
        return pending

    def _determine_next_agent(self, state: dict) -> str:
        """Backwards-compat single-agent variant of _determine_pending_agents."""
        pending = self._determine_pending_agents(state)
        return pending[0] if pending else "master_orchestrator"

    def _dispatch_agents_parallel(
            self, agent_ids: list[str], state: dict,
    ) -> list[tuple[str, "_AgentResponse", "ParsedResponse"]]:
        """
        Dispatch multiple agents concurrently via ThreadPoolExecutor.
        Returns a list of (agent_id, response, parsed) in completion order.
        """
        from core.engine.prompt_assembler import DISPATCH_PARALLEL

        results: list[tuple[str, "_AgentResponse", "ParsedResponse"]] = []
        # A pending NotebookLM answer goes to every agent of this step, not to whichever
        # thread builds its prompt first (IOP-32).
        shared_grounded = self._pending_grounded_context
        self._pending_grounded_context = ""

        def _run(aid: str) -> tuple[str, "_AgentResponse", "ParsedResponse"]:
            resp = self._dispatch_agent(aid, state, kind=DISPATCH_PARALLEL,
                                        shared_grounded=shared_grounded)
            parsed = self._parse_response(resp.raw_text)
            return aid, resp, parsed

        with concurrent.futures.ThreadPoolExecutor(
                max_workers=len(agent_ids),
                thread_name_prefix="mas_parallel",
        ) as executor:
            futures = {executor.submit(_run, aid): aid for aid in agent_ids}
            for future in concurrent.futures.as_completed(futures):
                aid = futures[future]
                try:
                    results.append(future.result())
                except Exception as exc:
                    print(f"  [parallel_error] {aid}: {exc}")
                    self._agent_error_counts[aid] = (
                        self._agent_error_counts.get(aid, 0) + 1
                    )

        # Preserve original dispatch order for deterministic post-processing
        order = {aid: i for i, aid in enumerate(agent_ids)}
        results.sort(key=lambda t: order.get(t[0], 999))
        return results

    def _pending_handoff_context(self, agent_id: str, state: dict) -> str:
        """Return the task_description from the pending handoff for this agent."""
        target_agent_id = normalize_agent_id(agent_id) or agent_id
        history = state.get("workflow", {}).get("handoff_history", [])
        for ho in reversed(history):
            try:
                from core.engine.handoff_engine import HandoffEngine
                expanded = HandoffEngine.expand(ho)
            except Exception:
                expanded = ho
            to_agent = normalize_agent_id(expanded.get("to_agent")) or expanded.get("to_agent")
            if (to_agent == target_agent_id and
                    expanded.get("acceptance", {}).get("status") == "pending"):
                task = expanded.get("task_description", "")
                payload_summary = expanded.get("payload", {}).get("summary", "")
                parts = [p for p in (task, payload_summary) if p]
                return "\n".join(parts)
        return ""

    # ------------------------------------------------------------------
    # Response parsing
    # ------------------------------------------------------------------

    def _parse_response(self, raw_text: str) -> "ParsedResponse":
        from core.engine.response_parser import ResponseParser
        return ResponseParser().parse(raw_text)

    # ------------------------------------------------------------------
    # Master action execution
    # ------------------------------------------------------------------

    def _execute_master_actions(self, parsed: "ParsedResponse",
                                state: dict) -> LoopResult | None:
        """
        Translates master_orchestrator wire response into concrete engine calls.
        Returns a LoopResult to stop the loop, or None to continue.
        """
        from core.engine.shared_state_manager import SharedStateManager
        from core.engine.handoff_engine import HandoffEngine

        sm = SharedStateManager(self.config.project_id)
        he = HandoffEngine()
        phase = state.get("core_identity", {}).get("current_phase", "intake")
        now = datetime.now(timezone.utc).isoformat()
        next_agent_raw = parsed.next_agent
        next_agent_id = normalize_agent_id(next_agent_raw) if next_agent_raw else None

        # 0. Gate a phase advance before anything of the reply is written: a refusal leaves
        # no decision or artifact behind, so the resumed run does not write them twice.
        new_phase = None
        if parsed.next_action == "advance_phase":
            mode = state.get("workflow", {}).get("mode", "standard")
            new_phase = _next_phase(phase, mode)
            self._require_transition_allowed(phase, new_phase, mode, state, sm, parsed.decisions)

        # 1. Record decisions
        for problem in unknown_withdrawals(parsed.decisions, state):
            print(f"  [deploy_warn] {problem}")
        for dec in parsed.decisions:
            decision_id = dec.get("decision_id") or dec.get("id")
            if isinstance(dec, dict) and decision_id:
                sm.append("master_orchestrator", "decisions", "decision_log", {
                    "decision_id":             decision_id,
                    "value":                   dec.get("value", dec.get("v", "")),
                    "rationale":               dec.get("rationale", dec.get("rat", "")),
                    "alternatives_considered": dec.get(
                        "alternatives_considered", dec.get("alt", [])
                    ),
                    "related_to":              dec.get("related_to", dec.get("rel", "")),
                    "recorded_at":             now,
                    "source":                  "orchestration_loop",
                })

        # 2. Record artifacts
        for art in parsed.artifacts:
            sm.append("master_orchestrator", "artifacts", "documents", art)
        self._materialize_artifacts(parsed.artifacts, sm.project_dir, author="master_orchestrator")

        # 3. Consultation trigger
        consultation_trigger = parsed.consultation_trigger
        if parsed.next_action == "consult" and consultation_trigger is None:
            consultation_trigger = self._default_consultation_trigger(parsed, state)

        # Group aliases ("experts", etc.) are treated as panel consultation.
        # Master must specify the consultants in consultation_trigger.consultants —
        # no engine-side defaults are added.
        if parsed.next_action == "delegate" and is_consultant_panel_alias(next_agent_raw):
            consultation_trigger = consultation_trigger or self._default_consultation_trigger(parsed, state)

        if consultation_trigger and not self._pending_consultation_synthesis:
            synthesis = self._run_consultation(consultation_trigger, state)
            if synthesis and getattr(synthesis, "unanimous_high_risk", False):
                return LoopResult(0, StopReason.UNANIMOUS_RISK,
                                  "master_orchestrator", phase,
                                  "Unanimous high risk — human review required.")
            if synthesis and getattr(synthesis, "human_escalation_required", False):
                raise _EscalationRequired("Human escalation required by consultation panel.")
            self._pending_consultation_synthesis = synthesis
            if self._hold_for_unparsed_replies(synthesis, parsed, phase):
                return None

        consultation_stop = self._consultation_gate_stop(
            parsed, state, consultation_trigger, phase
        )
        if consultation_stop:
            return consultation_stop

        # 4. Escalation
        if parsed.next_action == "escalate":
            raise _EscalationRequired(parsed.reasoning or "Agent requested escalation.")

        # 5. Phase advance
        if new_phase is not None:
            snapshot = sm.snapshot(phase)              # checkpoint before leaving phase
            written = sm.write("master_orchestrator", "core_identity", "current_phase", new_phase,
                               transition={"snapshot": snapshot.name, "source": "autonomous_loop"})
            if not written:
                raise _EscalationRequired(
                    f"Phase transition {phase} -> {new_phase} was not committed, the phase is "
                    f"unchanged: {written.guidance or written.reason}")
            sm.system_append("workflow", "completed_phases", phase)
            self._write_phase_document(phase, state, sm.project_dir)
            print(f"  [snapshot] {phase} saved")

            # Trigger EpisodeWriter replay when closing project
            if new_phase == "closed":
                print("  [graph] skipped: graph memory is deprecated; prefer SQL-backed retrieval")

        # 6. Delegate to next agent(s)
        if (parsed.next_action == "delegate"
                and not is_consultant_panel_alias(next_agent_raw)):

            if parsed.parallel_agents:
                # Multi-agent parallel dispatch — create one handoff per agent
                task_base = parsed.reasoning or f"Execute {phase} tasks"
                served = self._served_entries(parsed, parsed.parallel_agents, state)
                for pa_raw, entry in zip(parsed.parallel_agents, served):
                    pa_id = normalize_agent_id(pa_raw) or pa_raw
                    if not self._names_open_entry(entry, pa_id, state):
                        self._check_deployment_plan_deviation(
                            pa_id, parsed.reasoning or "", sm, now)
                    payload = self._build_handoff_payload(parsed, target_agent=pa_raw,
                                                          entry=entry)
                    he.create(sm,
                              from_agent="master_orchestrator",
                              to_agent=pa_id,
                              phase=phase,
                              task_description=task_base,
                              payload=payload)
                    print(f"  [handoff] master_orchestrator → {pa_id} [parallel]")
                    self._consume_deployment_plan_entry(pa_id, entry)

            elif next_agent_id:
                # Single-agent dispatch
                [entry] = self._served_entries(parsed, [next_agent_id], state)
                if not self._names_open_entry(entry, next_agent_id, state):
                    self._check_deployment_plan_deviation(
                        next_agent_id, parsed.reasoning or "", sm, now)
                payload = self._build_handoff_payload(parsed, entry=entry)
                he.create(sm,
                          from_agent="master_orchestrator",
                          to_agent=next_agent_id,
                          phase=phase,
                          task_description=parsed.reasoning or f"Execute {phase} tasks",
                          payload=payload)
                print(f"  [handoff] master_orchestrator → {next_agent_id}")
                self._consume_deployment_plan_entry(next_agent_id, entry)

        return None

    def _require_transition_allowed(self, phase: str, new_phase: str, mode: str,
                                    state: dict, sm, reply_decisions: list | None = None) -> None:
        """Apply the manual path's transition contract; stop the loop with the reasons on a refusal.

        The phase documents are written after the advance, so the artifact rule is the one
        part the autonomous path leaves out. A decision in the same reply counts toward the
        plan approval, as it did when the reply's decisions were written first.
        """
        reply_ids = [d.get("decision_id") or d.get("id") for d in reply_decisions or []
                     if isinstance(d, dict)]
        if reply_ids:
            log = list((state.get("decisions") or {}).get("decision_log") or [])
            log += [{"decision_id": i} for i in reply_ids if i]
            state = {**state, "decisions": {**(state.get("decisions") or {}), "decision_log": log}}
        from core.engine.lifecycle_guard import check_phase_transition

        board = None
        if new_phase == "execution":
            from core.engine.task_board import TaskBoard

            board = {"tasks": TaskBoard(self.config.project_id,
                                        projects_root=getattr(sm, "projects_root", None)).list_tasks()}
        gate = check_phase_transition(
            phase=phase, target_phase=new_phase, mode=mode, project_dir=sm.project_dir,
            task_board_data=board, shared_state=state, check_artifacts=False,
        )
        if gate.blocked:
            reasons = "; ".join(
                f"{v.get('invariant', 'phase-transition')}: {v.get('detail') or v.get('missing') or ''}"
                for v in gate.violations)
            raise _EscalationRequired(
                f"Phase transition {phase} -> {new_phase} refused: {reasons}")

    def _missing_intake(self, agent_id: str, state: dict):
        """(state manager, mode, missing gate fields, clarified_spec.yaml) for an inquirer
        at intake, else None.

        A file that cannot be read stops the run, and so does an entry that the gate
        cannot read while fields are missing: either may hold a person's answer.
        Text under a key that MAS writes itself is only warned about.
        """
        from core.engine.intake_checker import (
            intake_warnings,
            missing_intake_fields,
            read_clarified_spec,
            unread_entries,
        )
        from core.engine.shared_state_manager import SharedStateManager

        if ((normalize_agent_id(agent_id) or agent_id) != "inquirer_agent"
                or state.get("core_identity", {}).get("current_phase") != "intake"):
            return None
        sm = SharedStateManager(self.config.project_id)
        if not sm.exists():
            return None
        try:
            document = read_clarified_spec(sm.project_dir)
        except ValueError as exc:
            raise _EscalationRequired(
                f"{exc}. Correct the file, then run `mas run {self.config.project_id}` again."
            ) from exc
        mode = state.get("workflow", {}).get("mode", "standard")
        shared = sm.load()
        missing = missing_intake_fields(mode, shared, sm.project_dir)
        definition = shared.get("project_definition") or {}
        warnings, lost = intake_warnings(sm.project_dir, definition, document,
                                         self.config.project_id)
        unread = unread_entries(mode, definition, document) if missing else {}
        if missing and lost:
            unread.setdefault("intake/clarified_spec.yaml", []).extend(lost)
        elif lost:
            warnings += [f"intake/clarified_spec.yaml: {entry}; only the last is read"
                         for entry in lost]
        # This runs before the call, for the prompt and for the reply: say each thing once.
        said = self.__dict__.setdefault("_intake_said", set())
        for line in warnings:
            if line not in said:
                said.add(line)
                print(f"  [intake_warn] {line}")
        if unread:
            named = "; ".join(f"{place}: {', '.join(names)}" for place, names in unread.items())
            raise _EscalationRequired(
                f"These entries hold something that the intake gate cannot read: {named}. "
                "Move what each says to a field the gate reads, or remove the entry, then run "
                f"`mas run {self.config.project_id}` again. Still missing: {', '.join(missing)}.")
        return sm, mode, missing, document

    def _intake_reply_request(self, agent_id: str, state: dict) -> str:
        """Tell the inquirer where its reply carries the fields: an adapter writes no file."""
        found = self._missing_intake(agent_id, state)
        if not found or not found[2]:
            return ""
        return (
            "\n\n## Intake Fields To Return\n"
            'MAS records the fields your wire block states under "specification" (scope lists: '
            '"scope": {"inclusions": [], "exclusions": []}). Still missing: '
            f"{', '.join(found[2])}. State only what the brief or the user states; leave a "
            "field out when neither does.\n"
        )

    def _record_intake_reply(self, agent_id: str, parsed: "ParsedResponse",
                             response: "_AgentResponse") -> str:
        """Record the intake fields an inquirer's reply states in project_definition.

        A value already recorded stands: the reply only fills what is blank.
        Returns the gate's refusal while fields are still missing, so that the run stops
        for a person to record them; "" otherwise, and for a call that returned nothing.
        """
        from core.engine.intake_checker import is_blank, supplied_fields
        from core.engine.lifecycle_guard import check_intake_complete

        found = self._missing_intake(agent_id, self._load_state())
        if not found or not response.raw_text.strip():
            return ""
        sm, mode, missing, document = found
        definition = sm.load().get("project_definition", {})
        supplied = self._drop_recorded_conflicts(
            supplied_fields(parsed.raw_wire), definition, document, mode)
        if supplied and missing:
            current = definition.get("clarified_specification")
            recorded = (dict(current) if isinstance(current, dict)
                        else {"summary": current} if current else {})

            def fill(old: dict, new: dict, prefix: str = "") -> dict:
                return {**old, **{k: v for k, v in new.items()
                                  if is_blank(prefix + k, old.get(k), mode)}}

            if "scope" in supplied and isinstance(recorded.get("scope"), dict):
                recorded["scope"] = fill(recorded["scope"], supplied.pop("scope"), "scope_")
            writes = {"clarified_specification": fill(recorded, supplied)}
            criteria = supplied.get("success_criteria")
            if criteria:
                writes["success_criteria"] = criteria if isinstance(criteria, list) else [criteria]
            for name, value in writes.items():
                written = sm.write("inquirer_agent", "project_definition", name, value)
                if not written:
                    print(f"  [intake_warn] {name} not recorded: {written.reason}")
        gate = check_intake_complete(mode, sm.project_dir, sm.load())
        if gate.passed:
            return ""
        [violation] = gate.violations
        return (f"{violation['invariant']}: {violation['detail']}. Then run "
                f"`mas run {self.config.project_id}` again.")

    def _drop_recorded_conflicts(self, supplied: dict, definition: dict,
                                 document: dict | None, mode: str) -> dict:
        """The reply's fields, less those that differ from a value already recorded.

        Looks wherever the intake gate counts a value, and names each field it keeps.
        """
        from core.engine.intake_checker import _stated, is_blank, scope_keys

        specs = [definition, definition.get("clarified_specification"), document]
        if document:
            specs += [document.get("specification"), document.get("clarified_specification")]
        specs = [spec for spec in specs if isinstance(spec, dict)]

        def differs(name: str, value: Any) -> bool:
            field = name.replace("scope.", "scope_")  # flat or nested, one field
            for spec in specs:
                found = [(field, spec.get(field))]
                if field.startswith("scope_"):
                    scope = spec.get("scope")
                    found.append((field, scope.get(field[6:])) if isinstance(scope, dict)
                                 else ("scope", scope))
                if any(not is_blank(key, old, mode) and _stated(old) != _stated(value)
                       for key, old in found):
                    print(f"  [intake_warn] {name} kept as recorded; "
                          "the reply states something different")
                    return True
            return False

        kept = {name: value for name, value in supplied.items()
                if name != "scope" and not differs(name, value)}
        scope = {}
        for key, value in supplied.get("scope", {}).items():
            if key not in scope_keys(mode):  # recorded, it would stop the next run
                print(f"  [intake_warn] scope.{key} not recorded; the intake gate does not read it")
            elif not differs(f"scope.{key}", value):
                scope[key] = value
        if scope:
            kept["scope"] = scope
        return kept

    def _accept_pending_handoff(self, state: dict, agent_id: str,
                                parsed: "ParsedResponse") -> None:
        """Accept the pending handoff the sub-agent was working on."""
        from core.engine.shared_state_manager import SharedStateManager
        from core.engine.handoff_engine import HandoffEngine

        sm = SharedStateManager(self.config.project_id)
        he = HandoffEngine()
        target_agent_id = normalize_agent_id(agent_id) or agent_id
        history = state.get("workflow", {}).get("handoff_history", [])

        for ho in reversed(history):
            try:
                expanded = HandoffEngine.expand(ho)
            except Exception:
                expanded = ho
            to_agent = normalize_agent_id(expanded.get("to_agent")) or expanded.get("to_agent")
            if (to_agent == target_agent_id and
                    expanded.get("acceptance", {}).get("status") == "pending"):
                he.accept(sm, expanded["handoff_id"])
                print(f"  [accept] {expanded['handoff_id']}")
                break

    def _record_subagent_output(self, agent_id: str,
                                parsed: "ParsedResponse") -> None:
        """Write sub-agent dec/art from wire response into shared state."""
        from core.engine.shared_state_manager import SharedStateManager

        sm = SharedStateManager(self.config.project_id)
        now = datetime.now(timezone.utc).isoformat()
        phase = sm.load().get("core_identity", {}).get("current_phase", "")
        self._record_skills_used(agent_id, parsed.skills_used, phase)

        for dec in parsed.decisions:
            decision_id = dec.get("decision_id") or dec.get("id")
            if isinstance(dec, dict) and decision_id:
                try:
                    sm.append("scribe_agent", "decisions", "decision_log", {
                        "decision_id":             decision_id,
                        "decided_by":              agent_id,
                        "value":                   dec.get("value", dec.get("v", "")),
                        "rationale":               dec.get("rationale", dec.get("rat", "")),
                        "alternatives_considered": dec.get(
                            "alternatives_considered", dec.get("alt", [])
                        ),
                        "related_to":              dec.get("related_to", dec.get("rel", "")),
                        "recorded_at":             now,
                        "source":                  "orchestration_loop",
                    })
                except Exception as exc:
                    logger.debug("orchestration loop step failed (non-blocking): %s", exc)

        for art in parsed.artifacts:
            try:
                sm.append("scribe_agent", "artifacts", "change_log", {
                    "change_id": f"chg-{agent_id}-{now[:10]}",
                    "phase": "execution",
                    "description": art,
                    "author": agent_id,
                })
            except Exception as exc:
                logger.debug("orchestration loop step failed (non-blocking): %s", exc)

        self._materialize_artifacts(parsed.artifacts, sm.project_dir, author=agent_id)

        # When HR returns a deployment plan, persist it and queue it for master's next step
        if agent_id == "hr_agent" and parsed.deployment_plan:
            from core.engine.prompt_assembler import PLAN_ENTRY, entry_content, plan_entries

            try:
                written = store_deployment_plan(sm, parsed.deployment_plan)
                problem = None if written else written.reason
            except Exception as exc:
                problem = exc
            if problem:
                print("  [deploy_warn] the deployment plan was not recorded, "
                      f"so the master will not see it: {problem}")
            # The advice of this run is what HR returned now, as in 0.6.0, not the store.
            # The ids let a delegation that names an entry take it out of the advice.
            stored = (sm.load().get("capability") or {}).get("deployment_plan")
            ids = {entry_content(e): e[PLAN_ENTRY] for e in plan_entries(stored)}
            self._pending_deployment_plan = [
                {**e, PLAN_ENTRY: ids.get(entry_content(e))} for e in parsed.deployment_plan]
            ready = [e for e in parsed.deployment_plan if e.get("status") == "ready"]
            gaps  = [e for e in parsed.deployment_plan if e.get("status") == "gap_certified"]
            print(f"  [deploy_plan] {len(ready)} ready, {len(gaps)} gap_certified")

        from core.engine.task_board import close_reported_tasks

        warnings: list[str] = []
        close_reported_tasks(self.config.project_id,
                             (getattr(parsed, "raw_wire", None) or {}).get("tasks_completed"),
                             warnings, sm.projects_root)
        for warning in warnings:
            print(f"  [task_warn] {warning}")

    # ------------------------------------------------------------------
    # Consultation
    # ------------------------------------------------------------------

    def _run_consultation(self, trigger: dict,
                          state: dict) -> Any:
        """Run full consultation round. Returns ConsultationSynthesis or None."""
        from core.engine.consultation_engine import (
            UNPARSED,
            ConsultationEngine,
            normalize_risk_level,
            response_is_parsed,
        )
        from core.engine.prompt_assembler import (
            DISPATCH_CONSULTATION,
            DISPATCH_KIND_KEY,
            SKILL_DELIVERY_INLINE,
            SKILL_DELIVERY_KEY,
            SKILL_REQUESTS_LEFT_KEY,
            PromptAssembler,
            compose_grounded_context,
        )
        from core.engine.shared_state_manager import SharedStateManager

        sm = SharedStateManager(self.config.project_id)
        engine = ConsultationEngine()
        assembler = PromptAssembler(agents_dir=ROOT / "agents")
        raw_domain = (trigger.get("domain")
                      or trigger.get("context", {}).get("domain")
                      or "software_engineering")
        domain = str(raw_domain).strip() or "software_engineering"
        domain_context = engine.load_domain_context(domain)
        consultants = trigger.get("consultants")
        if consultants:
            consultants = [normalize_agent_id(c) or c for c in consultants]

        try:
            request = engine.create_request(
                project_id=self.config.project_id,
                question=trigger.get("question", ""),
                context=trigger.get("context", {}),
                decision_type=trigger.get("decision_type", "governance"),
                consultants=consultants,
                domain_context=domain_context,
            )
        except Exception as e:
            print(f"  [consult_error] create_request failed: {e}")
            return None

        print(f"  [consult] decision_type={trigger.get('decision_type')} "
              f"consultants={request.consultants_selected}")

        try:
            from core.engine.event_recorder import EventRecorder
            EventRecorder().record_simple(
                project_id=self.config.project_id,
                actor="master_orchestrator",
                action_type="consultation_requested",
                intent=trigger.get("question", "Consultation requested"),
                payload={
                    "request_id": request.request_id,
                    "decision_type": request.decision_type,
                    "consultants": request.consultants_selected,
                },
                phase=state.get("core_identity", {}).get("current_phase"),
            )
        except Exception as exc:
            logger.debug("orchestration loop step failed (non-blocking): %s", exc)

        phase = state.get("core_identity", {}).get("current_phase", "")
        for consultant_id in request.consultants_selected:
            extra = {
                "injected_consultation_question": request.question,
                "injected_consultation_context": yaml.dump(
                    trigger.get("context", {}), default_flow_style=False),
                # Consultants also run through an AgentRunner API adapter (IOP-22).
                SKILL_DELIVERY_KEY: SKILL_DELIVERY_INLINE,
                DISPATCH_KIND_KEY: DISPATCH_CONSULTATION,
                SKILL_REQUESTS_LEFT_KEY: 1,
            }
            if consultant_id == "domain_expert":
                extra["injected_domain_context"] = request.domain_context
            c_text = self._consult_once(consultant_id, extra, state, trigger, assembler)
            c_parsed = self._parse_consultant_response(c_text)

            # One skill_request per consultant per consultation: MAS asks once more with
            # the skill's text and records only that second answer (IOP-26).
            if c_parsed.get("skill_request"):
                self._handle_skill_request(consultant_id, c_parsed["skill_request"], phase)
                second = {**extra, SKILL_REQUESTS_LEFT_KEY: 0}
                grounded = compose_grounded_context(
                    self._pending_skill_sections.pop(consultant_id, [])
                )
                if grounded:
                    second["injected_grounded_context"] = grounded
                c_text = self._consult_once(consultant_id, second, state, trigger, assembler)
                c_parsed = self._parse_consultant_response(c_text)

            # Handle consultant KNOWLEDGE_REQUEST (broker pattern)
            if c_parsed.get("knowledge_request"):
                answer = self._handle_knowledge_request(c_parsed["knowledge_request"])
                c_parsed["key_concerns"] = (
                    c_parsed.get("key_concerns", []) + [f"[grounded] {answer[:200]}"]
                )

            # A missing or unknown value is recorded as unparsed, never as low risk or
            # as proceed (IOP-26).
            risk_level = normalize_risk_level(c_parsed.get("risk_level"))
            recommendation = str(c_parsed.get("recommendation") or "").strip() or UNPARSED
            try:
                engine.record_response(
                    request,
                    consultant_id=consultant_id,
                    response_text=c_text,
                    risk_level=risk_level,
                    key_concerns=c_parsed.get("key_concerns", []),
                    recommendation=recommendation,
                    reasoning=c_parsed.get("reasoning", ""),
                )
                try:
                    from core.engine.event_recorder import EventRecorder
                    EventRecorder().record_simple(
                        project_id=self.config.project_id,
                        actor=consultant_id,
                        action_type="consultation_response",
                        intent=f"Consultation response for {request.request_id}",
                        payload={
                            "request_id": request.request_id,
                            "risk_level": risk_level,
                            "recommendation": recommendation,
                            "parsed": response_is_parsed({
                                "risk_level": risk_level,
                                "recommendation": recommendation,
                            }),
                        },
                        phase=state.get("core_identity", {}).get("current_phase"),
                    )
                except Exception as exc:
                    logger.debug("orchestration loop step failed (non-blocking): %s", exc)
            except Exception as e:
                print(f"  [consult_warn] record_response for {consultant_id}: {e}")

        # Check unanimous risk
        try:
            if engine.check_unanimous_risk(request):
                synthesis = engine.synthesize(
                    request, "escalated", "Unanimous high risk from panel", "")
                synthesis.unanimous_high_risk = True
                return synthesis
        except Exception as exc:
            logger.debug("orchestration loop step failed (non-blocking): %s", exc)

        # Synthesize
        try:
            synthesis = engine.synthesize(
                request,
                decision_reached=trigger.get("decision_reached", "proceed with caution"),
                rationale=trigger.get("rationale", "Consultant panel reviewed."),
                risks_addressed="synthesized from panel responses",
            )
        except Exception as e:
            print(f"  [consult_warn] synthesize failed: {e}")
            return None

        try:
            from core.engine.event_recorder import EventRecorder
            EventRecorder().record_simple(
                project_id=self.config.project_id,
                actor="master_orchestrator",
                action_type="consultation_synthesis",
                intent=f"Consultation synthesis for {request.request_id}",
                payload={
                    "request_id": request.request_id,
                    "synthesis_id": synthesis.synthesis_id,
                    "decision_reached": synthesis.decision_reached,
                    "human_escalation_required": synthesis.human_escalation_required,
                    "unanimity": getattr(synthesis, "unanimity", ""),
                    "unparsed_consultants": getattr(synthesis, "unparsed_consultants", []),
                },
                phase=state.get("core_identity", {}).get("current_phase"),
            )
        except Exception as exc:
            logger.debug("orchestration loop step failed (non-blocking): %s", exc)

        # Save to shared state
        try:
            sm.append("master_orchestrator", "consultation", "synthesis",
                      dataclasses.asdict(synthesis) if dataclasses.is_dataclass(synthesis)
                      else dict(synthesis))
        except Exception as exc:
            logger.debug("orchestration loop step failed (non-blocking): %s", exc)

        return synthesis

    def _consult_once(self, consultant_id: str, extra: dict, state: dict,
                      trigger: dict, assembler: Any) -> str:
        """Ask one consultant once through its approved route; returns the reply text."""
        from core.engine.agent_runner import AgentRunner
        from core.engine.execution_profile_router import ExecutionProfileRouter

        prompt = assembler.assemble(consultant_id, state, extra_context=extra)
        consult_metadata = getattr(assembler, "last_prompt_metadata", {})
        router = ExecutionProfileRouter()
        selection = router.resolve(
            consultant_id,
            state.get("core_identity", {}).get("current_phase", ""),
            explicit_profile=trigger.get("execution_profile"),
            explicit_model=trigger.get("model_override"),
            explicit_provider=trigger.get("provider_override"),
            risk_level=(trigger.get("risk_level") or self._project_risk_level(state)),
            retry_count=self._agent_error_counts.get(consultant_id, 0),
            provider_catalog=(
                trigger.get("provider_catalog") or self.config.provider_catalog
            ),
            live=True,
        )
        route_action_id = router.record_route_selection(
            self.config.project_id, selection
        )
        route_selection = selection.to_dict()
        route_selection["route_action_id"] = route_action_id
        runner = AgentRunner(
            model=selection.model,
            provider=selection.provider,
            route_selection=route_selection,
        )
        result = runner.run(consultant_id, prompt,
                            project_id=self.config.project_id)
        if not result.get("error"):
            self._record_inline_skill_delivery(consultant_id, consult_metadata)
        return result.get("text", "")

    def _hold_for_unparsed_replies(self, synthesis: Any, parsed: "ParsedResponse",
                                   phase: str) -> bool:
        """Hold the master's gated action when unparsed replies decide the panel (IOP-26).

        When every reply MAS could read rated the risk high and at least one reply could
        not be read, the panel may or may not be unanimous. MAS then neither passes the
        action nor stops the run: it records the held action on the synthesis, which
        reaches the master's next prompt with the notice naming the unparsed replies.
        """
        from core.engine.consultation_engine import UNANIMITY_UNDETERMINED

        if getattr(synthesis, "unanimity", "") != UNANIMITY_UNDETERMINED:
            return False
        gated = parsed.next_action == "advance_phase" or (
            parsed.next_action == "delegate"
            and not is_consultant_panel_alias(parsed.next_agent)
        )
        if not gated:
            return False
        synthesis.held_action = parsed.next_action
        message = (
            f"Held {parsed.next_action}: {getattr(synthesis, 'unparsed_notice', '')} "
            "The master decides on its next turn."
        )
        print(f"  [consult_hold] {message}")
        self._record_policy_block("consultation-unparsed-replies", message, parsed, phase)
        return True

    def _consultation_gate_stop(
        self,
        parsed: "ParsedResponse",
        state: dict,
        consultation_trigger: dict | None,
        phase: str,
    ) -> LoopResult | None:
        """Block gated actions until required consultation is triggered or synthesized."""
        if parsed.next_action not in {"delegate", "advance_phase"}:
            return None
        try:
            from core.engine.consultation_gate import ConsultationGate
            gate = ConsultationGate()
            requirements = gate.required_for(
                state=state,
                parsed=parsed,
                changed_paths=parsed.artifacts,
                status=parsed.status,
            )
        except Exception:
            return None

        for req in requirements:
            valid = gate.has_valid_trigger(req, consultation_trigger, state)
            self._record_consultation_requirement(req, parsed, phase, satisfied=valid)
            if valid:
                continue
            message = (
                f"Consultation required by {req.rule_id}. "
                f"Master must emit consultation_trigger with consultants={req.consultants}."
            )
            self._record_policy_block(req.rule_id, message, parsed, phase)
            return LoopResult(
                0,
                StopReason.CONSULTATION_REQUIRED,
                "master_orchestrator",
                phase,
                message,
            )
        return None

    def _record_consultation_requirement(
        self,
        requirement: Any,
        parsed: "ParsedResponse",
        phase: str,
        *,
        satisfied: bool,
    ) -> None:
        try:
            from core.engine.event_recorder import EventRecorder
            EventRecorder().record_simple(
                project_id=self.config.project_id,
                actor="system",
                action_type="consultation_required",
                intent=f"Required consultation: {requirement.rule_id}",
                phase=phase,
                rule_id=requirement.rule_id,
                payload={
                    "decision_type": requirement.decision_type,
                    "consultants": requirement.consultants,
                    "next_action": parsed.next_action,
                    "satisfied": satisfied,
                },
            )
        except Exception as exc:
            logger.debug("orchestration loop step failed (non-blocking): %s", exc)

    def _record_policy_block(
        self,
        rule_id: str,
        message: str,
        parsed: "ParsedResponse",
        phase: str,
    ) -> None:
        try:
            from core.engine.event_recorder import EventRecorder
            EventRecorder().record_simple(
                project_id=self.config.project_id,
                actor="system",
                action_type="policy_block",
                intent=message,
                phase=phase,
                rule_id=rule_id,
                payload={
                    "next_action": parsed.next_action,
                    "status": parsed.status,
                    "artifacts": parsed.artifacts,
                },
            )
        except Exception as exc:
            logger.debug("orchestration loop step failed (non-blocking): %s", exc)

    def _parse_consultant_response(self, text: str) -> dict:
        """
        Light parser for consultant responses.
        Extracts risk_level, key_concerns, recommendation, reasoning, and any
        knowledge_request or skill_request.

        Only the wire block is read for risk_level and recommendation. A value it lacks
        or MAS cannot read is UNPARSED, never low risk or proceed, and a reply without a
        wire block is not guessed from its words (IOP-26).
        """
        from core.engine.consultation_engine import UNPARSED, normalize_risk_level

        result: dict[str, Any] = {
            "risk_level": UNPARSED,
            "key_concerns": [],
            "recommendation": UNPARSED,
            "reasoning": "",
            "knowledge_request": None,
            "skill_request": None,
        }
        if not text:
            return result

        from core.engine.response_parser import ResponseParser
        parsed = ResponseParser().parse(text)
        result["knowledge_request"] = parsed.knowledge_request
        result["skill_request"] = parsed.skill_request
        if parsed.raw_wire:
            w = parsed.raw_wire
            result["risk_level"] = normalize_risk_level(w.get("risk_level", w.get("rl")))
            result["key_concerns"] = w.get("key_concerns", w.get("kc", [])) or []
            result["recommendation"] = (
                str(w.get("recommendation", w.get("rec")) or "").strip() or UNPARSED
            )
            result["reasoning"] = parsed.reasoning
            return result

        result["reasoning"] = text[:500]
        return result

    # ------------------------------------------------------------------
    # NotebookLM
    # ------------------------------------------------------------------

    def _handle_knowledge_request(self, kr_block: dict) -> str:
        """Call skills/notebooklm/scripts/ask_question.py and return answer."""
        question = kr_block.get("question", "")
        if not question:
            return ""

        script = ROOT / "skills" / "notebooklm" / "scripts" / "ask_question.py"
        if not script.exists():
            return f"[notebooklm_unavailable] script not found at {script}"

        cmd = [sys.executable, str(script), "--question", question]
        notebook_id = kr_block.get("notebook_id", "")
        if notebook_id:
            cmd += ["--notebook-id", notebook_id]

        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=120,
                cwd=str(ROOT / "skills" / "notebooklm"),
            )
            if result.returncode == 0:
                return result.stdout.strip()
            return f"[notebooklm_error] exit={result.returncode}: {result.stderr[:200]}"
        except subprocess.TimeoutExpired:
            return "[notebooklm_timeout] query exceeded 120s"
        except Exception as e:
            return f"[notebooklm_exception] {e}"

    # ------------------------------------------------------------------
    # Human checkpoint
    # ------------------------------------------------------------------

    def _human_checkpoint(self, phase: str, state: dict) -> LoopResult | None:
        """
        Print phase summary and optionally wait for human confirmation.
        Returns a LoopResult to stop, or None to continue.
        """
        ci = state.get("core_identity", {})
        wf = state.get("workflow", {})
        completed = wf.get("completed_phases", [])
        handoffs = wf.get("handoff_history", [])
        pending = [h for h in handoffs
                   if h.get("acceptance", {}).get("status") == "pending" or
                      h.get("status") == "pending"]
        violations = state.get("_meta", {}).get("governance_violations", [])

        print(f"\n{'─'*60}")
        print(f"  PHASE CHECKPOINT: {ci.get('current_phase','?').upper()}")
        print(f"  Completed : {', '.join(completed) or 'none'}")
        print(f"  Handoffs  : {len(handoffs)} total, {len(pending)} pending")
        print(f"  Violations: {len(violations)}")
        if pending:
            for h in pending[-2:]:
                print(f"    ↳ pending: {h.get('handoff_id','?')} "
                      f"({h.get('from_agent','?')} → {h.get('to_agent','?')})")
        print(f"{'─'*60}")

        if self.config.auto:
            print("  [auto] continuing without confirmation")
            return None

        try:
            resp = input("  [enter] continue  [q+enter] quit: ").strip().lower()
            if resp in ("q", "quit", "exit"):
                return LoopResult(0, StopReason.PHASE_CHECKPOINT,
                                  "master_orchestrator", phase,
                                  "Stopped at human checkpoint.")
        except (EOFError, KeyboardInterrupt):
            return LoopResult(0, StopReason.PHASE_CHECKPOINT,
                              "master_orchestrator", phase,
                              "Stopped at human checkpoint.")
        return None

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _default_consultation_trigger(self, parsed: "ParsedResponse", state: dict) -> dict:
        """
        Build a safe fallback consultation trigger when the model asks to consult
        but omits the structured trigger payload.
        """
        phase = state.get("core_identity", {}).get("current_phase", "intake")
        if phase in ("planning", "capability_discovery", "execution", "review"):
            decision_type = "architecture"
        else:
            decision_type = "governance"

        question = parsed.reasoning or f"Consultation requested during phase '{phase}'."
        return {
            "decision_type": decision_type,
            "question": question,
            "context": {
                "phase": phase,
                "status": parsed.status or "",
                "next_action": parsed.next_action or "",
            },
            "decision_reached": "pending_consultation",
            "rationale": "Auto-generated trigger because next_action requested consultation without consultation_trigger payload.",
        }

    def _resolve_artifact_path(self, artifact: str, project_dir: Path) -> Path:
        """Resolve artifact paths relative to the current project when needed."""
        path = Path(artifact)
        if path.is_absolute():
            return path
        artifact_norm = artifact.replace("\\", "/").strip()
        if artifact_norm.startswith("mas/projects/"):
            return ROOT / artifact_norm
        if artifact_norm.startswith("projects/"):
            return ROOT / "mas" / artifact_norm
        return project_dir / artifact_norm

    def _materialize_artifacts(self, artifacts: list[str], project_dir: Path, author: str) -> None:
        """
        Ensure artifact files declared by agents exist on disk.
        Creates missing files with lightweight placeholder content.
        """
        if not artifacts:
            return
        for artifact in artifacts:
            try:
                resolved = self._resolve_artifact_path(str(artifact), project_dir)
                if resolved.exists():
                    continue
                resolved.parent.mkdir(parents=True, exist_ok=True)
                ext = resolved.suffix.lower()
                ts = datetime.now(timezone.utc).isoformat()
                if ext in {".md", ".txt"}:
                    content = (
                        f"# Generated Artifact\n\n"
                        f"- source_agent: {author}\n"
                        f"- project_id: {self.config.project_id}\n"
                        f"- created_at: {ts}\n"
                        f"- note: auto-materialized by orchestration loop from `art` declaration.\n"
                    )
                    resolved.write_text(content, encoding="utf-8")
                elif ext in {".yaml", ".yml"}:
                    payload = {
                        "generated_by": author,
                        "project_id": self.config.project_id,
                        "created_at": ts,
                        "note": "Auto-materialized by orchestration loop from art declaration.",
                    }
                    with resolved.open("w", encoding="utf-8") as fh:
                        yaml.dump(payload, fh, default_flow_style=False, sort_keys=False)
                elif ext == ".json":
                    payload = {
                        "generated_by": author,
                        "project_id": self.config.project_id,
                        "created_at": ts,
                        "note": "Auto-materialized by orchestration loop from art declaration.",
                    }
                    import json as _json
                    resolved.write_text(_json.dumps(payload, indent=2), encoding="utf-8")
                else:
                    resolved.touch()
                rel = resolved
                try:
                    rel = resolved.relative_to(project_dir)
                except Exception as exc:
                    logger.debug("orchestration loop step failed (non-blocking): %s", exc)
                print(f"  [artifact] materialized {rel}")
            except Exception as e:
                print(f"  [artifact_warn] could not materialize '{artifact}': {e}")

    def _write_phase_document(self, phase: str, state: dict,
                              project_dir: Path) -> None:
        """
        Write a minimal phase document to the project directory when leaving
        a phase.  Files are only created if they don't already exist (idempotent).
        Documents are derived from shared state so metrics_engine can score them.
        """
        pd = state.get("project_definition", {})
        ex = state.get("execution", {})

        phase_files: dict[str, tuple[Path, dict]] = {
            "intake": (
                project_dir / "intake" / "clarified_spec.yaml",
                {
                    "phase": "intake",
                    "clarified_specification": pd.get("clarified_specification", ""),
                    "project_goal":            pd.get("project_goal", ""),
                    "problem_statement":       pd.get("problem_statement", ""),
                    "success_criteria":        pd.get("success_criteria", []),
                    "acceptance_criteria":     pd.get("acceptance_criteria", []),
                    "original_brief":          pd.get("original_brief", ""),
                },
            ),
            "planning": (
                project_dir / "planning" / "product_plan.yaml",
                {
                    "phase": "planning",
                    "project_goal":       pd.get("project_goal", ""),
                    "scope":              pd.get("scope", {}),
                    "constraints":        pd.get("constraints", []),
                    "success_criteria":   pd.get("success_criteria", []),
                    "acceptance_criteria":pd.get("acceptance_criteria", []),
                    "expected_outputs":   pd.get("expected_outputs", []),
                },
            ),
            "execution": (
                project_dir / "execution" / "execution_plan.yaml",
                {
                    "phase":      "execution",
                    "milestones": ex.get("milestones", []),
                    "tasks":      ex.get("tasks", []),
                    "plan_path":  ex.get("execution_plan_path", ""),
                },
            ),
        }

        if phase not in phase_files:
            return

        dest_path, content = phase_files[phase]
        if dest_path.exists():
            return  # idempotent — don't overwrite existing docs

        try:
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            with dest_path.open("w", encoding="utf-8") as f:
                yaml.dump(content, f, default_flow_style=False, allow_unicode=True, sort_keys=False)
            print(f"  [doc] {dest_path.relative_to(project_dir)} written")
        except Exception as e:
            print(f"  [doc_warn] could not write {phase} doc: {e}")

    def _load_state(self) -> dict:
        from core.engine.shared_state_manager import SharedStateManager
        return SharedStateManager(self.config.project_id).load()

    @staticmethod
    def _knowledge_context(answer: str) -> str:
        """A NotebookLM answer as a grounded-context section, or "" for no answer."""
        from core.engine.prompt_assembler import knowledge_section
        return knowledge_section(answer) if str(answer or "").strip() else ""

    def _build_extra_context(self, agent_id: str | None = None,
                             shared_grounded: str | None = None) -> dict | None:
        """Context the next prompt carries; agent_id adds that agent's requested skills.

        A NotebookLM answer is for every agent the next step dispatches (IOP-32). A
        single dispatch takes it from the pending slot; a parallel dispatch takes it
        once on the loop thread and passes it to each agent as shared_grounded.
        """
        from core.engine.prompt_assembler import compose_grounded_context

        ctx: dict[str, str] = {}
        if self._pending_consultation_synthesis:
            try:
                raw = (dataclasses.asdict(self._pending_consultation_synthesis)
                       if dataclasses.is_dataclass(self._pending_consultation_synthesis)
                       else dict(self._pending_consultation_synthesis))
                ctx["injected_consultation_synthesis"] = yaml.dump(raw, default_flow_style=False)
            except Exception as exc:
                logger.debug("orchestration loop step failed (non-blocking): %s", exc)
            self._pending_consultation_synthesis = None
        sections: list[str] = []
        if shared_grounded is not None:
            if shared_grounded:
                sections.append(shared_grounded)
        elif self._pending_grounded_context:
            sections.append(self._pending_grounded_context)
            self._pending_grounded_context = ""
        if agent_id:
            key = normalize_agent_id(agent_id) or agent_id
            sections.extend(self._pending_skill_sections.pop(key, []))
        if sections:
            ctx["injected_grounded_context"] = compose_grounded_context(sections)
        return ctx or None

    def _served_entries(self, parsed: "ParsedResponse", recipients: list, state: dict) -> list:
        """The stored entry each delegation names (None for none).

        It reads the store only. The advice in `_pending_deployment_plan` stays what HR
        returned in this run.
        """
        entries, problems = resolve_plan_entries(parsed.plan_entries, recipients, state)
        for problem in problems:
            print(f"  [deploy_warn] {problem}")
        return entries

    def _names_open_entry(self, entry: dict | None, agent_id: str, state: dict) -> bool:
        """True when the delegation follows the stored plan: it names an open, `ready` entry
        that HR planned for this agent, so it overrides nothing."""
        from core.engine.prompt_assembler import PLAN_ENTRY, open_entries, plan_agent

        return (entry is not None
                and entry.get("status") == "ready"
                and plan_agent(entry) == (normalize_agent_id(agent_id) or agent_id)
                and any(e[PLAN_ENTRY] == entry[PLAN_ENTRY] for e in open_entries(state)))

    def _build_handoff_payload(self, parsed: "ParsedResponse",
                              target_agent: str | None = None,
                              entry: dict | None = None) -> dict:
        payload: dict = {
            "_v": "1.0",
            "s": "task:delegated",
            "summary": parsed.reasoning[:300] if parsed.reasoning else "",
            "artifacts_produced": parsed.artifacts,
            "decisions_made": [d.get("v", "") for d in parsed.decisions if isinstance(d, dict)],
            "open_questions": [],
            "constraints_for_next": [],
            "shared_state_fields_modified": [],
        }
        # Enrich payload with HR's suggested parameters when a matching plan entry exists.
        # target_agent overrides parsed.next_agent (used in parallel dispatch).
        from core.engine.prompt_assembler import PLAN_ENTRY, plan_agent

        agent_lookup = target_agent or parsed.next_agent
        if entry:
            payload[PLAN_ENTRY] = entry[PLAN_ENTRY]
        elif agent_lookup:
            # The parameters of HR's advice only: the handoff names no entry.
            target = normalize_agent_id(agent_lookup) or agent_lookup
            entry = next((e for e in self._pending_deployment_plan
                          if plan_agent(e) == target and e.get("status") == "ready"), None)
        if entry:
            if entry.get("payload"):
                payload["hr_suggested_params"] = entry["payload"]
            if entry.get("note"):
                payload["hr_parameterization_note"] = entry["note"]
        return payload

    def _check_deployment_plan_deviation(
            self, next_agent_id: str, reasoning: str,
            sm: Any, now: str) -> None:
        """Log a governance override if master delegates to an agent not in the deployment plan."""
        from core.engine.prompt_assembler import plan_agent

        if not self._pending_deployment_plan:
            return
        ready_agents = {plan_agent(e) for e in self._pending_deployment_plan
                        if e.get("status") == "ready"} - {None}
        if next_agent_id not in ready_agents:
            print(f"  [deploy_override] {next_agent_id} not in HR plan "
                  f"(plan agents: {sorted(ready_agents)})")
            try:
                sm.append("master_orchestrator", "decisions", "decision_log", {
                    "decision_id":             f"override-deploy-{now[:10]}-{next_agent_id}",
                    "decided_by":              "master_orchestrator",
                    "value":                   f"delegate to {next_agent_id}",
                    "override_of":             "hr_deployment_recommendation",
                    "hr_plan_agents":          sorted(ready_agents),
                    "rationale":               reasoning[:300] if reasoning else "no rationale provided",
                    "recorded_at":             now,
                    "source":                  "orchestration_loop_deviation_check",
                })
            except Exception as exc:
                logger.debug("orchestration loop step failed (non-blocking): %s", exc)

    def _consume_deployment_plan_entry(self, agent_id: str, entry: dict | None = None) -> None:
        """Drop from the advice the named entry, or else the ready entries of that agent.

        Once no ready entry is left the advice is empty, so nothing more is checked.
        """
        from core.engine.prompt_assembler import PLAN_ENTRY, plan_agent

        target = normalize_agent_id(agent_id) or agent_id

        def taken(e: dict) -> bool:
            if entry:
                return e.get(PLAN_ENTRY) == entry[PLAN_ENTRY]
            return plan_agent(e) == target and e.get("status") == "ready"

        left = [e for e in self._pending_deployment_plan if not taken(e)]
        self._pending_deployment_plan = (
            left if any(e.get("status") == "ready" for e in left) else [])

    def _print_step(self, step: int, agent_id: str, phase: str) -> None:
        ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
        print(f"[step {step:>3}] {ts}  {agent_id:<30} phase={phase}")


def store_deployment_plan(sm, plan: list[dict]):
    """Merge HR's deployment plan into the stored one, for `mas run` and `mas ingest` alike.

    A stored entry leaves only when an accepted or completed handoff from the master names
    it, or a decision of the master withdraws it (d-002, d-004, d-012). A repeated entry is
    stored once. `planned_at` lets a later prompt list the handoffs sent since.
    """
    from core.engine.prompt_assembler import PLAN_ENTRY, entry_content, open_entries

    now = datetime.now(timezone.utc).isoformat()
    merged = open_entries(sm.load())
    seen = {entry_content(e) for e in merged}
    for entry in plan:
        content = entry_content(entry)
        if content not in seen:
            seen.add(content)
            own = {k: v for k, v in entry.items() if k not in (PLAN_ENTRY, "planned_at")}
            merged.append({PLAN_ENTRY: f"pe-{uuid.uuid4().hex[:8]}", **own, "planned_at": now})
    return sm.write("hr_agent", "capability", "deployment_plan", merged)


def resolve_plan_entries(names: list[str], recipients: list[str],
                         state: dict) -> tuple[list[dict | None], list[str]]:
    """The stored entry that each delegation to `recipients` names, and what to report."""
    from core.engine.prompt_assembler import PLAN_ENTRY, plan_agent, plan_entries

    count = len(recipients)
    if not names:
        return [None] * count, []
    if len(names) != count:
        return [None] * count, [f"plan_entry gives {len(names)} ids for {count} delegations, "
                                "so none is recorded and no plan entry is removed"]
    plan = (state.get("capability") or {}).get("deployment_plan")
    stored = {e[PLAN_ENTRY]: e for e in plan_entries(plan)}
    problems = [f"plan_entry {name!r} names no stored entry, so no plan entry is removed for it"
                for name in names if name and name not in stored]
    for name, recipient in zip(names, recipients):
        planned = plan_agent(stored[name]) if name in stored else None
        given = normalize_agent_id(recipient) or recipient
        if planned and planned != given:
            problems.append(f"plan_entry {name} is planned for {planned} but the delegation "
                            f"goes to {given}; the entry still counts as named")
    return [stored.get(name) for name in names], problems


def unknown_withdrawals(decisions: list, state: dict) -> list[str]:
    """What to report for a `withdraw:` of the master that names no stored entry."""
    from core.engine.prompt_assembler import PLAN_ENTRY, plan_entries, withdrawn_ids

    plan = (state.get("capability") or {}).get("deployment_plan")
    stored = {e[PLAN_ENTRY] for e in plan_entries(plan)}
    return [f"withdraw:{entry_id} names no stored plan entry"
            for decision in decisions if isinstance(decision, dict)
            for entry_id in withdrawn_ids(decision) if entry_id not in stored]


# ---------------------------------------------------------------------------
# Internal response container
# ---------------------------------------------------------------------------

@dataclass
class _AgentResponse:
    agent_id: str
    raw_text: str
    tokens_used: int


# Re-export ParsedResponse for callers
from core.engine.response_parser import ParsedResponse  # noqa: F401, E402
