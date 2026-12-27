"""
Response Parser
Extracts structured wire protocol data from raw LLM agent response text.

Every agent is instructed to emit a JSON wire block at the end of its response,
delimited by ```json ... ```. This parser extracts that block, decodes it via
WireDecoder, and falls back to heuristics for non-compliant responses.

Also detects KNOWLEDGE_REQUEST blocks for NotebookLM broker pattern.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any


# ---------------------------------------------------------------------------
# Output dataclass
# ---------------------------------------------------------------------------

@dataclass
class ParsedResponse:
    """Structured output of ResponseParser.parse()."""
    status: str                          # s field (e.g. "task:complete")
    decisions: list[dict]                # dec items
    artifacts: list[str]                 # art paths
    reasoning: str                       # rsn field
    next_action: str                     # "delegate" | "advance_phase" | "consult" | "escalate" | "wait"
    next_agent: str | None               # who to delegate to (single, when next_action == "delegate")
    parallel_agents: list[str]           # next_agents list for concurrent dispatch
    consultation_trigger: dict | None    # {decision_type, question, context, consultants}
    knowledge_request: dict | None       # KNOWLEDGE_REQUEST block
    deployment_plan: list[dict]          # deploy array from HR capability assessment
    skill_request: dict | None           # skill_request/sk_req invocation requested by agent
    skills_used: list[dict]              # skill_used/sk_used skills agent reports having used
    raw_wire: dict                       # full decoded wire dict (pass-through unknown keys)
    parse_errors: list[str] = field(default_factory=list)
    parse_warnings: list[str] = field(default_factory=list)
    plan_entries: list[str] = field(default_factory=list)  # plan_entry, "" where none

    @property
    def next_agents_label(self) -> str:
        """Short display label for parallel agents list."""
        return "[" + ", ".join(self.parallel_agents) + "]"


# ---------------------------------------------------------------------------
# Status → next_action mapping
# ---------------------------------------------------------------------------

_STATUS_TO_ACTION: dict[str, str] = {
    # task:complete means this handoff is done and the phase continues.
    # Only the statuses below end a phase (prop-004).
    "task:complete":        "wait",
    "phase:complete":       "advance_phase",
    "spec:ready":           "advance_phase",
    "product_plan:ready":   "advance_phase",
    "exec_plan:ready":      "advance_phase",
    "eval:pass":            "advance_phase",
    "eval:fail":            "advance_phase",
    "scribe:recorded":      "advance_phase",
    "ok":                   "advance_phase",
    # Delegation
    "task:delegated":       "delegate",
    # Consultation
    "consult:approve":      "advance_phase",
    "consult:deny":         "wait",
    "consult:flag":         "consult",
    # Escalation
    "escalate":             "escalate",
    "human_required":       "escalate",
}


def status_ends_phase(status: str) -> bool:
    """True when the status itself, with no next_action, advances the phase."""
    return _STATUS_TO_ACTION.get(status) == "advance_phase"


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------

class ResponseParser:
    """
    Parses raw LLM response text into a ParsedResponse.

    Never raises — non-fatal issues accumulate in parse_errors.
    """

    _JSON_BLOCK_RE = re.compile(
        r"```(?:json)?\s*(\{.*?\})\s*```",
        re.DOTALL | re.IGNORECASE,
    )
    _KR_BLOCK_RE = re.compile(
        r"KNOWLEDGE_REQUEST\s*[:\-]?\s*(\{[^`]+?\})",
        re.DOTALL | re.IGNORECASE,
    )
    _RSN_WORD_LIMIT = 100

    def parse(self, raw_text: str) -> ParsedResponse:
        errors: list[str] = []
        warnings: list[str] = []

        wire = self._extract_wire_block(raw_text, errors)
        decoded = self._decode(wire, errors)

        status    = wire.get("s", decoded.get("status", ""))
        decisions = self._extract_decisions(wire, decoded)
        # p-005: the field names come from the decision_quality scorer's own
        # table, so an ingested decision is warned about exactly the names the
        # metric reads.
        from core.engine.metrics_engine import missing_decision_fields

        for index, decision in enumerate(decisions, start=1):
            label = decision.get("decision_id") or decision.get("id") or index
            for name in missing_decision_fields(decision):
                warnings.append(f"decision_{label}_missing_{name}")
        artifacts = self._extract_artifacts(wire, decoded)
        reasoning = wire.get("rsn", decoded.get("reasoning", ""))

        if reasoning and len(reasoning.split()) > self._RSN_WORD_LIMIT:
            errors.append(f"rsn_exceeds_{self._RSN_WORD_LIMIT}_words")

        next_action       = self._resolve_next_action(wire, status, raw_text)
        next_agent        = wire.get("next_agent")
        parallel_agents   = self._extract_parallel_agents(wire)
        consult_trigger   = wire.get("consultation_trigger")
        knowledge_request = self._extract_knowledge_request(raw_text)
        deployment_plan   = self._extract_deployment_plan(wire, errors)
        skill_request     = self._extract_skill_request(wire)
        skills_used       = self._extract_skills_used(wire)

        return ParsedResponse(
            status=status,
            decisions=decisions,
            artifacts=artifacts,
            reasoning=reasoning,
            next_action=next_action,
            next_agent=next_agent,
            parallel_agents=parallel_agents,
            consultation_trigger=consult_trigger,
            knowledge_request=knowledge_request,
            deployment_plan=deployment_plan,
            skill_request=skill_request,
            skills_used=skills_used,
            raw_wire=wire,
            parse_errors=errors,
            parse_warnings=warnings,
            plan_entries=self._extract_plan_entries(wire, errors),
        )

    # ------------------------------------------------------------------
    # Wire block extraction
    # ------------------------------------------------------------------

    def _extract_wire_block(self, text: str, errors: list[str]) -> dict:
        # Try last JSON fence first (agents put wire block at end)
        matches = list(self._JSON_BLOCK_RE.finditer(text))
        for m in reversed(matches):
            try:
                parsed = json.loads(m.group(1))
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue

        if not matches:
            errors.append("no_wire_block_found")
        else:
            errors.append("wire_block_parse_error")
        return {}

    def _decode(self, wire: dict, errors: list[str]) -> dict:
        if not wire:
            return {}
        try:
            from core.utils.wire_protocol import WireDecoder
            return WireDecoder().decode(wire)
        except Exception as e:
            errors.append(f"wire_decode_error: {e}")
            return {}

    # ------------------------------------------------------------------
    # Field extraction
    # ------------------------------------------------------------------

    def _extract_decisions(self, wire: dict, decoded: dict) -> list[dict]:
        raw = wire.get("dec", decoded.get("decisions_made", []))
        if isinstance(raw, list):
            normalized: list[dict] = []
            for decision in raw:
                if not isinstance(decision, dict):
                    continue
                item = dict(decision)
                if item.get("id") and not item.get("decision_id"):
                    item["decision_id"] = item["id"]
                if "value" not in item and "v" in item:
                    item["value"] = item["v"]
                if "rationale" not in item and "rat" in item:
                    item["rationale"] = item["rat"]
                if "alternatives_considered" not in item and "alt" in item:
                    item["alternatives_considered"] = item["alt"]
                if "related_to" not in item and "rel" in item:
                    item["related_to"] = item["rel"]
                normalized.append(item)
            return normalized
        return []

    def _extract_artifacts(self, wire: dict, decoded: dict) -> list[str]:
        raw = wire.get("art", decoded.get("artifacts_produced", []))
        if isinstance(raw, list):
            return [str(a) for a in raw if a]
        return []

    def _resolve_next_action(self, wire: dict, status: str, text: str) -> str:
        # Explicit in wire block wins
        if "next_action" in wire:
            return str(wire["next_action"])
        # Status map
        if status in _STATUS_TO_ACTION:
            return _STATUS_TO_ACTION[status]
        # Heuristics on text
        upper = text.upper()
        if "KNOWLEDGE_REQUEST" in upper:
            return "wait"   # wait for knowledge injection before proceeding
        if "CONSULT" in upper and "consultation_trigger" in wire:
            return "consult"
        return "wait"

    def _extract_knowledge_request(self, text: str) -> dict | None:
        m = self._KR_BLOCK_RE.search(text)
        if not m:
            return None
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            return None

    def _extract_parallel_agents(self, wire: dict) -> list[str]:
        """Extract next_agents list for concurrent parallel dispatch."""
        raw = wire.get("next_agents", [])
        if not isinstance(raw, list):
            return []
        return [str(a) for a in raw if a]

    def _extract_deployment_plan(self, wire: dict, errors: list[str]) -> list[dict]:
        """Extract the HR deploy array from the wire block.

        `deployment_plan`, a list or a mapping with `entries`, is read like `deploy`.
        """
        def entries(raw: Any) -> list[dict]:
            if isinstance(raw, dict):
                raw = raw.get("entries")
            return [e for e in raw if isinstance(e, dict)] if isinstance(raw, list) else []

        used = entries(wire.get("deploy"))
        other = entries(wire.get("deployment_plan"))
        if used and other and used != other:
            errors.append("deploy_and_deployment_plan_differ: deploy is used")
        return used or other

    def _extract_plan_entries(self, wire: dict, errors: list[str]) -> list[str]:
        """`plan_entry`: the id of the plan entry that the delegation serves, or with
        next_agents a list of ids in the same order, "" or null where there is none."""
        raw = wire.get("plan_entry")
        if raw in (None, "", []):
            return []
        values = raw if isinstance(raw, list) else [raw]
        if not all(v is None or isinstance(v, str) for v in values):
            errors.append("plan_entry_unreadable: give the id as text")
            return []
        return [(v or "").strip().strip("`").strip().lower() for v in values]

    def _extract_skill_request(self, wire: dict) -> dict | None:
        """Extract and normalize skill_request/sk_req."""
        raw = wire.get("skill_request", wire.get("sk_req"))
        if not isinstance(raw, dict):
            return None
        result = dict(raw)
        if "name" not in result and "skill" in result:
            result["name"] = result["skill"]
        if "skill" not in result and "name" in result:
            result["skill"] = result["name"]
        return result

    def _extract_skills_used(self, wire: dict) -> list[dict]:
        """Extract skill_used/sk_used and normalize string entries to dicts."""
        raw = wire.get("skill_used", wire.get("sk_used", []))
        if not isinstance(raw, list):
            return []
        skills: list[dict] = []
        for item in raw:
            if isinstance(item, dict):
                if "name" not in item and "skill" in item:
                    item = {**item, "name": item["skill"]}
                if "skill" not in item and "name" in item:
                    item = {**item, "skill": item["name"]}
                skills.append(item)
            elif item:
                name = str(item)
                skills.append({"name": name, "skill": name})
        return skills
