"""
Prompt Assembler
Loads agent .md templates and injects scoped shared state.
Each agent receives ONLY the shared state fields it is authorized to read.
This prevents attention pollution and enforces information boundaries.
"""

import hashlib
import json
import os
import re
import logging
import threading
from contextlib import nullcontext
from dataclasses import asdict
from pathlib import Path
from typing import Any

import yaml

from core.paths import mas_root, repo_root
from core.utils.log_helpers import reading_only
from core.utils.token_counter import TokenCounter
from core.engine.context_compressor import compress, estimate_tokens
from core.engine.agent_ids import normalize_agent_id
from core.engine.skill_trigger import SKILL_REQUEST_FIELD, SKILL_REQUEST_HINT

# Threshold (tokens) above which we compress the state projection before injection
_COMPRESSION_TOKEN_THRESHOLD = 2000

# Skill delivery (IOP-22). A client with a skill loader of its own (Claude Code, Copilot,
# opencode, or any MCP client through the mas_skill tool) loads a skill when the agent asks
# for one. The AgentRunner API adapters make no tool calls, so a prompt sent through them
# can name no command the agent could run. Callers on that path pass
# extra_context={SKILL_DELIVERY_KEY: SKILL_DELIVERY_INLINE}, and the assembler then includes
# the text of each REQUIRED skill the agent is authorized for, after the stable prefix, as
# far as the caps below allow. Any other skill reaches the agent through a skill_request in
# its wire block, which the orchestration loop answers in the way DISPATCH_KIND_KEY names.
SKILL_DELIVERY_KEY = "skill_delivery"
SKILL_DELIVERY_INLINE = "inline"

# The handoff a dispatch serves, when the caller knows it. Without it the memory section
# takes the latest pending handoff addressed to the agent as the task.
SERVED_HANDOFF_KEY = "served_handoff_id"

# Stands in the state projection for the served task, which the prompt states once.
TASK_ABOVE = "(stated above under Your Task)"
_PLAN_KEY = "injected_hr_deployment_plan"
# How many handoffs per agent the plan section lists (d-010).
PLAN_HANDOFFS_PER_AGENT = 5
# On a stored plan entry, its id, which MAS mints; in a delegation (wire block or handoff
# payload), the entry that the delegation serves (d-004).
PLAN_ENTRY = "plan_entry"
_PLAN_ID = re.compile(r"pe-[0-9a-f]{8}")
# A handoff that was turned down or expired serves no entry.
_SERVED = frozenset({"accepted", "accepted_with_questions", "completed"})
_WITHDRAW = re.compile(r"withdraw:\s*`?([^\s`]+)`?", re.IGNORECASE)
_NAMING = (
    'To name the entry a delegation serves, put `"plan_entry": "<id>"` in your wire block '
    "(with next_agents, a list of ids in the same order) or in the payload of a handoff you "
    "create. One handoff serves one entry, with that entry's tasks batched in it. When HR "
    "sends a new plan, an entry leaves this list only if a handoff of yours that names it is "
    "accepted or completed, or a decision of yours carries `withdraw:<id>` in `related_to`."
)

# Events that only say the machinery ran. They are never injected as memory.
HOUSEKEEPING_EVENTS = frozenset({
    "output_lint", "handoff_accepted", "prompt_estimated", "dispatch_receipt",
    "dispatch_fallback", "snapshots_cleaned", "shared_state_rebuilt", "skill_recommended",
    "skill_requested", "skill_invoked", "skill_completed", "skill_skipped",
    "skill_request_ignored", "standing_rules_indexed", "lessons_routed",
})

# The kind of dispatch a prompt is assembled for (IOP-27). The orchestration loop passes
# it with every prompt, because what follows a skill_request depends on it:
#   main          the master's turn: MAS acts on nothing in the response and runs the
#                 master again at the next loop step, with the skill's text.
#   sub_agent     the one sub-agent with a pending handoff: the same, for that agent.
#   parallel      one of several sub-agents dispatched together: MAS keeps the others'
#                 results, leaves this agent's task open, and dispatches it again on the
#                 same task at the next loop step, before the master's next turn.
#   consultation  a consultant: MAS asks it once more in the same consultation, with the
#                 skill's text, and records that second answer.
# A prompt with no kind is treated as main. An unknown kind gets no request path, so a
# prompt never promises a delivery that no caller will make.
DISPATCH_KIND_KEY = "dispatch_kind"
DISPATCH_MAIN = "main"
DISPATCH_SUB_AGENT = "sub_agent"
DISPATCH_PARALLEL = "parallel"
DISPATCH_CONSULTATION = "consultation"
DISPATCH_KINDS = frozenset({
    DISPATCH_MAIN, DISPATCH_SUB_AGENT, DISPATCH_PARALLEL, DISPATCH_CONSULTATION,
})

# How many more skill_requests MAS answers from this agent, passed by the orchestration
# loop with every prompt. For a consultant it is 1 on its first turn and 0 on the turn
# that answers its request; for any other agent, SKILL_REQUEST_LIMIT less the requests it
# has sent in a row. At 0 the prompt says that a further request is ignored.
SKILL_REQUESTS_LEFT_KEY = "skill_requests_left"

# MAS answers at most this many skill_requests in a row from one agent (not a consultant,
# which gets one per consultation). The count resets whenever MAS acts on a response from
# that agent. A skill_request sent with none left is ignored, and MAS acts on the rest of
# that response as if it carried no request, so no agent can hold its task open forever.
SKILL_REQUEST_LIMIT = 3

# Bound on the SKILL.md text a skill_request delivers, about 8,000 tokens: four times the
# inline per-skill cap, because a request is the agent's own choice and arrives without
# the other inlined skills competing for room. Most shipped skills fit whole; a longer one
# is cut with a notice naming the file that holds the rest.
REQUESTED_SKILL_CHAR_CAP = 32000

# Per-skill bound on inlined SKILL.md text, about 2,000 tokens. Every REQUIRED skill in the
# shipped trigger policy is under 3,500 characters and inlines whole; the bound stops a long
# skill that is later marked REQUIRED from flooding every API-runtime prompt.
INLINE_SKILL_CHAR_CAP = 8000

# Bound on all inlined skill text in one prompt, about 3,000 tokens. The shipped REQUIRED
# skills run 2,300 to 3,400 characters, so four inline whole when they fire together. A
# skill that would cross the bound is named with its file instead, and with a
# skill_request where MAS answers one.
INLINE_TOTAL_CHAR_CAP = 12000

# A caller that answers no skill_request from this exchange sets this key to False, and
# the prompt then says that no further skill text can reach the agent. Only inline
# delivery reads it.
SKILL_REQUEST_KEY = "skill_request_supported"

SKILL_REQUEST_HINT_PARALLEL = (
    "To use an authorized skill whose text is not in this prompt, end your response "
    "with your wire block, a JSON object in a ```json fence, carrying "
    f"`{SKILL_REQUEST_FIELD}`. You run in parallel with other agents in this step, and "
    "MAS keeps their results. It does not record the decisions, artifacts or escalation "
    "in a response of yours that carries a skill_request, and it leaves your task open: "
    "at the next loop step, before the master's next turn, MAS dispatches you again on "
    "the same task, with the skill's text under Grounded Context. So send the request on "
    "its own and answer when you are dispatched again."
)
SKILL_REQUEST_HINT_CONSULTATION = (
    "To use an authorized skill whose text is not in this prompt, end your reply with "
    "your wire block, a JSON object in a ```json fence, carrying "
    f"`{SKILL_REQUEST_FIELD}`, and leave the risk assessment out of that reply. MAS then "
    "asks you once more in this consultation, with the skill's text under Grounded "
    "Context, and records only your second answer. MAS answers one skill_request from "
    "you per consultation, so it ignores a skill_request in your second answer."
)
NO_SKILL_REQUEST_CONSULTATION = (
    "This is your second turn in this consultation, after the one skill_request MAS "
    "answers per consultant, so MAS records this answer as your reply and ignores any "
    "skill_request in it. Answer from what this prompt includes."
)
SKILL_REQUEST_LIMIT_REACHED = (
    f"You have sent the {SKILL_REQUEST_LIMIT} skill_requests in a row that MAS answers, "
    "so MAS ignores a skill_request in this response and acts on the rest of it as if it "
    "carried none. Answer from what this prompt includes."
)
NO_SKILL_REQUEST = (
    "MAS answers no skill_request in this exchange, so no skill text beyond what this "
    "prompt includes can reach you."
)


def _skill_request_limit_note(left: int) -> str:
    return (
        f"MAS answers at most {SKILL_REQUEST_LIMIT} skill_requests in a row from one "
        f"agent, and you have {left} left; once they are used, MAS ignores a further "
        "skill_request and acts on the rest of that response."
    )


# Injected grounded context is a run of sections, each opened by a marker line on its
# own. The orchestration loop writes one section for each item it delivers to an agent,
# and the assembler reads them back to tell which skills a skill_request delivered:
#   [skill_prompt:<folder key>]        the prompt SkillBridge.render_skill_prompt built
#   [knowledge_answer]                 a NotebookLM answer to a KNOWLEDGE_REQUEST
#   [skill_request_notice:<skill>]     why a skill_request brought no skill text
# Text before the first marker line, or a context with none, is one plain section.
_SKILL_SECTION = "skill_prompt"
_KNOWLEDGE_SECTION = "knowledge_answer"
_NOTICE_SECTION = "skill_request_notice"
_SECTION_MARKER = re.compile(
    r"^\[(skill_prompt|knowledge_answer|skill_request_notice)(?::([^\]\r\n]*))?\][ \t]*\r?$",
    re.MULTILINE,
)


def skill_section(key: str, rendered: str) -> str:
    """A grounded-context section carrying a skill a skill_request delivered."""
    return f"[{_SKILL_SECTION}:{key}]\n{str(rendered).strip()}"


def knowledge_section(answer: str) -> str:
    """A grounded-context section carrying a NotebookLM answer."""
    return f"[{_KNOWLEDGE_SECTION}]\n{str(answer).strip()}"


def notice_section(skill: str, text: str) -> str:
    """A grounded-context section saying why a skill_request brought no skill text."""
    label = f":{skill}" if skill else ""
    return f"[{_NOTICE_SECTION}{label}]\n{str(text).strip()}"


def compose_grounded_context(sections: list[str]) -> str:
    """Join grounded-context sections into the text injected under Grounded Context."""
    return "\n\n".join(str(s).strip("\n") for s in sections if str(s).strip())


def _grounded_sections(text: Any) -> list[tuple[str, str, str]]:
    """Split grounded context at its marker lines into (kind, name, section text).

    The section text keeps its marker line. A plain section has kind "".
    """
    text = str(text or "")
    matches = list(_SECTION_MARKER.finditer(text))
    if not matches:
        return [("", "", text)] if text.strip() else []
    sections: list[tuple[str, str, str]] = []
    head = text[:matches[0].start()]
    if head.strip():
        sections.append(("", "", head.rstrip()))
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        sections.append((match.group(1), (match.group(2) or "").strip(),
                         text[match.start():end].rstrip()))
    return sections


def bound_skill_text(text: str, cap: int) -> tuple[str, bool]:
    """Cut skill text to at most cap characters, closing any block the cut leaves open."""
    return _bound_text(text, cap)

# Markdown blocks that would swallow a truncation notice placed after a cut through them
# (CommonMark 0.31). A fenced code block opens and closes on a run of three or more
# backticks or tildes.
_FENCE_LINE = re.compile(r"^([ \t]*)(`{3,}|~{3,})(.*)$")
# A list item marker: a bullet, or one to nine digits and a dot or parenthesis, then
# whitespace or the end of the line.
_LIST_ITEM = re.compile(r"^([ \t]*)([-+*]|\d{1,9}[.)])([ \t]+|$)")
# An ATX heading, read from a line's first non-blank character.
_HEADING = re.compile(r"#{1,6}(?:[ \t]|$)")
# HTML blocks of types 1 to 5 run until a line holds their end marker, blank lines and
# all; types 6 and 7 end at a blank line. Each entry: start, end, closing text to emit.
_HTML_RAW_START = re.compile(r"<(script|pre|style|textarea)(?=[ \t>]|$)", re.I)
_HTML_RAW_END = re.compile(r"</(?:script|pre|style|textarea)>", re.I)
_HTML_MARKED = (
    (re.compile(r"<!--"), re.compile(r"-->"), "-->"),
    (re.compile(r"<\?"), re.compile(r"\?>"), "?>"),
    (re.compile(r"<!\[CDATA\["), re.compile(r"\]\]>"), "]]>"),
    (re.compile(r"<![A-Za-z]"), re.compile(r">"), ">"),
)
_HTML_BLOCK_TAGS = frozenset(
    "address article aside base basefont blockquote body caption center col colgroup "
    "dd details dialog dir div dl dt fieldset figcaption figure footer form frame "
    "frameset h1 h2 h3 h4 h5 h6 head header hr html iframe legend li link main menu "
    "menuitem nav noframes ol optgroup option p param search section summary table "
    "tbody td tfoot th thead title tr track ul".split()
)
_HTML_TAG_START = re.compile(r"</?([A-Za-z][A-Za-z0-9-]*)(?=[ \t/>]|$)")
_HTML_LONE_TAG = re.compile(
    r"(?:<[A-Za-z][A-Za-z0-9-]*"
    r"(?:[ \t]+[A-Za-z_:][A-Za-z0-9_.:-]*"
    r"(?:[ \t]*=[ \t]*(?:[^ \t\"'=<>`]+|'[^']*'|\"[^\"]*\"))?)*"
    r"[ \t]*/?>|</[A-Za-z][A-Za-z0-9-]*[ \t]*>)[ \t]*")
# Leading whitespace and an optional list item marker: what precedes a block's opener.
_OPENER_PREFIX = re.compile(r"^[ \t]*(?:(?:[-+*]|\d{1,9}[.)])[ \t]+)?")

_token_counter = TokenCounter()

logger = logging.getLogger(__name__)

ROOT = mas_root()
AGENTS_DIR = repo_root() / "agents"

# Maps agent_id → list of state paths the agent may read
# Each path is "section.field" or "section" (all fields in section)
STATE_PROJECTIONS: dict[str, list[str]] = {
    "master_orchestrator": [
        "core_identity",
        "project_definition",
        "workflow",
        "decisions",
        "capability",
        "consultation",
        "evaluation",
        "_meta",
    ],
    "scribe_agent": [
        "core_identity",
        "workflow.current_owner",
        "workflow.handoff_history",
        "workflow.completed_phases",
        "decisions",
        "artifacts",
    ],
    "inquirer_agent": [
        "core_identity",
        "project_definition.original_brief",
        "project_definition.clarified_specification",
    ],
    "product_manager_agent": [
        "core_identity",
        "project_definition",
        "workflow.current_owner",
        "workflow.resource_requests",
    ],
    "project_manager_agent": [
        "core_identity",
        "project_definition",
        "workflow",
        "execution",
        "capability.reuse_candidates",
        "capability.capability_gap_certificates",
    ],
    "hr_agent": [
        "core_identity",
        "workflow.resource_requests",
        "workflow.resource_allocations",
        "capability",
    ],
    "evaluator_agent": [
        "core_identity",
        "project_definition",
        "workflow",
        "decisions",
        "artifacts",
        "evaluation",
        "capability.spawned_agents",
    ],
    "trainer_agent": [
        "core_identity",
        "evaluation",
        "workflow.completed_phases",
    ],
    "spawner_agent": [
        "core_identity",
        "capability.spawn_requests",
        "capability.spawned_agents",
        "capability.capability_gap_certificates",
    ],
}

# Consultant projections — only the consultation context the Master provides
CONSULTANT_PROJECTION = ["core_identity.project_id"]
for _c in ("risk_advisor", "quality_advisor", "devils_advocate",
           "domain_expert", "efficiency_advisor"):
    STATE_PROJECTIONS[_c] = CONSULTANT_PROJECTION

# Delivery agents (every roster agent not listed above) read the project's identity,
# scope and acceptance criteria, so a dispatch never starts with an empty state.
DELIVERY_PROJECTION = [
    "core_identity",
    "project_definition.scope",
    "project_definition.acceptance_criteria",
]


def _lines(value: Any) -> str:
    return str(value or "").replace("\r\n", "\n").strip()


def _served_task(state: dict, agent_id: str, extra_context: dict) -> tuple[str, set[str]]:
    """The section stating the task this dispatch serves, and the texts it states.

    The pending handoff named by SERVED_HANDOFF_KEY, or else the one whose text the
    orchestration loop passed as `pending_task`. A dispatch with neither gets ("", set()).
    """
    from core.engine import readers
    from core.engine.handoff_engine import HandoffEngine

    wanted = extra_context.get(SERVED_HANDOFF_KEY)
    pending_task = _lines(extra_context.get("pending_task"))
    history = (state.get("workflow") or {}).get("handoff_history") or []
    live = [h for h in (HandoffEngine.expand(r) for r in reversed(history))
            if readers._handoff_status(h) == "pending"]
    def texts(h: dict) -> tuple:
        return h.get("task_description"), (h.get("payload") or {}).get("summary")

    handoff = next((h for h in live if wanted and h.get("handoff_id") == wanted), None)
    if handoff is None and pending_task:
        # The loop's text is the task and the summary of the agent's latest pending handoff.
        handoff = next((
            h for h in live
            if normalize_agent_id(h.get("to_agent")) == agent_id
            and _lines("\n".join(str(t) for t in texts(h) if t)) == pending_task), None)
    if handoff is None:
        if not pending_task:
            return "", set()
        return f"## Your Task\n{pending_task}", {pending_task}

    task, summary = map(_lines, texts(handoff))
    body = task
    flat_task, flat_summary = " ".join(task.split()), " ".join(summary.split())
    if flat_task in flat_summary:
        body = summary or task
    elif flat_summary not in flat_task:
        body = f"{task}\n\nSummary from the handoff payload:\n{summary}"
    if not body:
        return "", set()
    head = f"Handoff {handoff.get('handoff_id')} from {handoff.get('from_agent')}:"
    return f"## Your Task\n{head}\n\n{body}", {t for t in (task, summary) if t}


# The keys of a handoff record that hold its task or summary.
_TASK_KEYS = ("task_description", "task", "summary", "sum", "s")


def _elide(value: Any, texts: set[str], key: str = "") -> Any:
    """A copy of value with each task or summary equal to one of texts replaced by TASK_ABOVE."""
    if isinstance(value, dict):
        return {k: _elide(v, texts, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_elide(v, texts) for v in value]
    if key in _TASK_KEYS and isinstance(value, str) and _lines(value) in texts:
        return TASK_ABOVE
    return value


def plan_agent(entry: dict) -> str | None:
    """The agent a plan entry names; None when it names none that is text."""
    name = entry.get("agent") or entry.get("recommended_agent")
    return normalize_agent_id(name) if isinstance(name, str) else None


def entry_content(entry: dict) -> str:
    """What makes two plan entries the same: every field that MAS did not add, ignoring
    empty fields, line endings, outer space and the spelling of the agent's name."""
    def clean(value: Any) -> Any:
        if isinstance(value, dict):
            kept = {str(k): clean(v) for k, v in value.items()}
            return {k: v for k, v in kept.items() if v not in (None, "", [], {})}
        if isinstance(value, list):
            return [clean(v) for v in value]
        return _lines(value) if isinstance(value, str) else value

    own = {k: v for k, v in entry.items() if k not in (PLAN_ENTRY, "hr_plan_entry", "planned_at")}
    for key in ("agent", "recommended_agent"):
        if isinstance(own.get(key), str):
            own[key] = normalize_agent_id(own[key].strip())
    return json.dumps(clean(own), sort_keys=True, default=str)


def plan_entries(plan: Any) -> list[dict]:
    """The stored plan as a list of entries, each with its id.

    0.5.1 and 0.6.0 stored no ids, and some plans are a mapping. Such an entry gets an id
    made from its content and planned_at, so it reads the same until a new plan stores it.
    Nothing is left out: a value that is no mapping is kept under "value".
    """
    if isinstance(plan, dict) and isinstance(plan.get("entries"), list):
        rest = {k: v for k, v in plan.items() if k != "entries"}
        plan = [*plan["entries"], *([rest] if rest else [])]
    elif not isinstance(plan, list):
        plan = [plan] if plan else []
    found: dict[str, dict] = {}
    for item in plan:
        entry = dict(item) if isinstance(item, dict) else {"value": item}
        given = entry.get(PLAN_ENTRY)
        if not (isinstance(given, str) and _PLAN_ID.fullmatch(given)):
            if PLAN_ENTRY in entry:
                entry["hr_plan_entry"] = entry.pop(PLAN_ENTRY)
            seed = f"{entry_content(entry)}{entry.get('hr_plan_entry')}{entry.get('planned_at')}"
            digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()
            entry = {PLAN_ENTRY: f"pe-{digest[:8]}", **entry}
        found.setdefault(entry[PLAN_ENTRY], entry)
    return list(found.values())


def _payload(handoff: dict) -> dict:
    payload = handoff.get("payload")
    return payload if isinstance(payload, dict) else {}


def _agent_of(handoff: dict, key: str) -> str | None:
    """The agent a stored handoff names under `key`; None when that is not text."""
    name = handoff.get(key)
    return normalize_agent_id(name) if isinstance(name, str) else None


def _named_entry(handoff: dict) -> str:
    named = _payload(handoff).get(PLAN_ENTRY)
    return named.strip() if isinstance(named, str) else ""


def withdrawals(state: dict) -> dict[str, dict]:
    """The ids the master withdrew, each with the decision that did it.

    Only a `related_to` item that reads exactly `withdraw:<id>` counts, in a decision that
    names no other agent as its author.
    """
    found: dict[str, dict] = {}
    for decision in (state.get("decisions") or {}).get("decision_log") or []:
        if not isinstance(decision, dict):
            continue
        author = next((decision[k] for k in ("decided_by", "made_by", "agent_id")
                       if k in decision and decision[k] != ""), "master_orchestrator")
        if not isinstance(author, str) or normalize_agent_id(author) != "master_orchestrator":
            continue
        for entry_id in withdrawn_ids(decision):
            found[entry_id] = decision
    return found


def withdrawn_ids(decision: dict) -> list[str]:
    related = decision.get("related_to") or decision.get("rel")
    if isinstance(related, str):
        related = re.split(r"[,;]", related)
    matches = (_WITHDRAW.fullmatch(item.strip())
               for item in (related if isinstance(related, list) else [])
               if isinstance(item, str))
    return [m.group(1).lower() for m in matches if m]


def _decision_name(decision: dict) -> str:
    return str(decision.get("decision_id") or decision.get("id") or "a decision without an id")


def open_entries(state: dict) -> list[dict]:
    """The stored entries that are neither served nor withdrawn.

    Served means that a handoff from the master names the entry and was accepted or
    completed. A pending handoff serves nothing yet, because it may still be rejected.
    """
    entries = plan_entries((state.get("capability") or {}).get("deployment_plan"))
    if not entries:
        return []
    from core.engine import readers
    from core.engine.handoff_engine import HandoffEngine

    history = (state.get("workflow") or {}).get("handoff_history") or []
    named = {
        _named_entry(h) for h in map(HandoffEngine.expand, history)
        if _agent_of(h, "from_agent") == "master_orchestrator"
        and readers._handoff_status(h) in _SERVED
    }
    gone = named | set(withdrawals(state))
    return [e for e in entries if e[PLAN_ENTRY] not in gone]


def _deployment_plan_section(state: dict) -> str:
    """HR's stored plan, whole, and the newest handoffs since then to each agent it names.

    Nothing is inferred: the master judges which entries are done (d-009).
    """
    from core.engine import readers
    from core.engine.handoff_engine import HandoffEngine

    entries = plan_entries((state.get("capability") or {}).get("deployment_plan"))
    if not entries:
        return ""
    agents = {plan_agent(e) for e in entries} - {None}
    ids = {e[PLAN_ENTRY]: plan_agent(e) for e in entries}
    # From the oldest entry on: a merged plan keeps entries of earlier plans.
    stamps = [str(e.get("planned_at") or "") for e in entries]
    since = min((s for s in stamps if s), default="")
    withdrawn = withdrawals(state)
    plan = [{k: v for k, v in e.items() if k != "planned_at"} for e in entries]
    for entry in plan:
        if decision := withdrawn.get(entry[PLAN_ENTRY]):
            entry["withdrawn_by"] = _decision_name(decision)
    # A record of an ingested reply is not a handoff that the master or HR sent.
    history = (state.get("workflow") or {}).get("handoff_history") or []
    sent = [
        h for h in map(HandoffEngine.expand, history)
        if _agent_of(h, "from_agent") in ("master_orchestrator", "hr_agent")
        and not h.get("answers_handoff")
        and "dispatch_verification" not in _payload(h)
    ]
    if not all(stamps):  # 0.5.1 stored no time: list from a request to HR
        requests = [str(h.get("timestamp") or "") for h in sent
                    if _agent_of(h, "to_agent") == "hr_agent"
                    and _agent_of(h, "from_agent") == "master_orchestrator"]
        # With a dated entry too, the older plan came with the first request.
        if requests:
            since = min(requests) if any(stamps) else max(requests)
    per_agent: dict = {}
    for h in sent:
        agent = _agent_of(h, "to_agent")
        if (agent in agents or _named_entry(h) in ids) and str(h.get("timestamp") or "") >= since:
            per_agent.setdefault(agent, []).append(h)
    listed = {id(h) for theirs in per_agent.values() for h in theirs[-PLAN_HANDOFFS_PER_AGENT:]}
    lines = []
    for h in (h for h in sent if id(h) in listed):
        line = (f"- {h.get('handoff_id')} to {h.get('to_agent')} ({readers._handoff_status(h)}): "
                f"{_lines(h.get('task_description')).partition(chr(10))[0][:100]}")
        if _agent_of(h, "from_agent") == "hr_agent":
            line += " [sent by HR]"
        if named := _named_entry(h):
            note = "" if named in ids else ", not in this list"
            if (planned := ids.get(named)) and planned != _agent_of(h, "to_agent"):
                note = f", planned for {planned}"
            line += f" [plan_entry {named}{note}]"
        lines.append(line)
    # The limit covers every record, so the command reaches the oldest one.
    project = (state.get("core_identity") or {}).get("project_id")
    lines += [
        f"- {len(theirs) - PLAN_HANDOFFS_PER_AGENT} earlier to {agent} not listed: "
        f"`mas events {project} --action-type handoff_created --limit {len(history)}`"
        for agent, theirs in per_agent.items() if len(theirs) > PLAN_HANDOFFS_PER_AGENT
    ]
    text = yaml.dump(plan, default_flow_style=False, allow_unicode=True, sort_keys=False)
    text += f"\n{_NAMING}"
    # Once its entry is gone a withdrawal reads like a mistyped one, so only those made
    # after the newest plan are reported.
    newest = max(stamps, default="")
    for entry_id, decision in withdrawn.items():
        made = str(decision.get("timestamp") or decision.get("recorded_at") or "")
        if entry_id not in ids and made > newest:
            text += (f"\n{_decision_name(decision)} carries `withdraw:{entry_id}`, "
                     "which names no entry in this list.")
    if lines:
        text += ("\nHandoffs sent since the plan, to help judge which entries are done. "
                 "An entry without its own handoff, listed or not, is still open.\n" + "\n".join(lines))
    return text


def _projection_paths(agent_id: str) -> list[str]:
    """Listed agents keep their projection; any other roster agent gets the delivery one."""
    if agent_id in STATE_PROJECTIONS:
        return STATE_PROJECTIONS[agent_id]
    is_roster = any((d / f"{agent_id}.md").is_file() for d in (ROOT.parent / "agents", AGENTS_DIR))
    return DELIVERY_PROJECTION if is_roster else []


def _get_nested(data: dict, path: str) -> Any:
    """Get a value from nested dict by dot-notation path."""
    parts = path.split(".")
    node = data
    for part in parts:
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _project_state(state: dict, agent_id: str) -> dict:
    """
    Return a filtered view of state containing only fields
    the agent is authorized to read.
    """
    canonical_agent_id = normalize_agent_id(agent_id) or agent_id
    projection_paths = _projection_paths(canonical_agent_id)
    projected = {}

    for path in projection_paths:
        parts = path.split(".")
        if len(parts) == 1:
            # Full section
            section = parts[0]
            if section in state:
                projected[section] = state[section]
        elif len(parts) == 2:
            # Single field within section
            section, field = parts
            if section in state and field in state[section]:
                projected.setdefault(section, {})[field] = state[section][field]

    return projected


def _strip_empty(obj: Any) -> Any:
    """Recursively remove None values, empty strings, empty lists, and empty dicts."""
    if isinstance(obj, dict):
        cleaned = {}
        for k, v in obj.items():
            v2 = _strip_empty(v)
            if v2 is not None and v2 != "" and v2 != [] and v2 != {}:
                cleaned[k] = v2
        return cleaned or None
    if isinstance(obj, list):
        cleaned = [_strip_empty(i) for i in obj if _strip_empty(i) is not None]
        return cleaned or None
    return obj


def _compact_projection(projected: dict) -> dict:
    """
    Produce a lean version of the projected state for token efficiency.
    - Removes _meta section entirely (timestamps not useful in prompts)
    - Strips None/empty values recursively
    - Trims handoff_history to last 2 entries
    - Trims consultation_requests to last active entry
    """
    compact = dict(projected)

    # Drop _meta — agents don't need timestamps in prompts
    compact.pop("_meta", None)

    # Trim handoff history to most recent 2
    if "workflow" in compact and isinstance(compact["workflow"], dict):
        history = compact["workflow"].get("handoff_history")
        if isinstance(history, list) and len(history) > 2:
            compact["workflow"] = dict(compact["workflow"])
            compact["workflow"]["handoff_history"] = history[-2:]

    # Trim consultation requests to last 1
    if "consultation" in compact and isinstance(compact["consultation"], dict):
        reqs = compact["consultation"].get("consultation_requests")
        if isinstance(reqs, list) and len(reqs) > 1:
            compact["consultation"] = dict(compact["consultation"])
            compact["consultation"]["consultation_requests"] = reqs[-1:]

    return _strip_empty(compact) or {}


def _fill_placeholders(template: str, context: dict) -> str:
    """Replace {placeholder} markers with values from context."""
    def replacer(match):
        key = match.group(1).strip()
        val = context.get(key)
        if val is None:
            return match.group(0)  # Leave unfilled placeholders as-is
        if isinstance(val, (dict, list)):
            return yaml.dump(val, default_flow_style=False,
                             allow_unicode=True).strip()
        return str(val)

    return re.sub(r"\{([^}]+)\}", replacer, template)


def _skill_label(skill: dict) -> str:
    """The name to show for an authorized skill: its folder key, the name a request uses."""
    return str(skill.get("key") or skill.get("name") or "")


def _inline_skill_delivery(extra_context: dict | None) -> bool:
    """True when the caller sends this prompt to a runtime with no skill loader."""
    value = (extra_context or {}).get(SKILL_DELIVERY_KEY)
    return str(value or "").strip().lower() == SKILL_DELIVERY_INLINE


def _skill_request_terms(extra_context: dict | None) -> tuple[str, str]:
    """How, or whether, an inline-delivery agent can request a skill from this exchange.

    Returns (note, arrival). The note is the sentence the prompt gives the agent, chosen
    by DISPATCH_KIND_KEY and SKILL_REQUESTS_LEFT_KEY. Arrival completes "it arrives ..."
    in the notices of the inline block, and is "" when MAS answers no request from this
    exchange, so no prompt promises a delivery that will not happen. An explicit
    SKILL_REQUEST_KEY of False wins over the dispatch kind.
    """
    context = extra_context or {}
    if SKILL_REQUEST_KEY in context:
        value = context[SKILL_REQUEST_KEY]
        if isinstance(value, str):
            value = value.strip().lower() not in ("", "0", "false", "no", "off")
        if not value:
            return NO_SKILL_REQUEST, ""
    kind = str(context.get(DISPATCH_KIND_KEY) or DISPATCH_MAIN).strip().lower()
    if kind not in DISPATCH_KINDS:
        return NO_SKILL_REQUEST, ""
    default = 1 if kind == DISPATCH_CONSULTATION else SKILL_REQUEST_LIMIT
    try:
        left = int(context.get(SKILL_REQUESTS_LEFT_KEY, default))
    except (TypeError, ValueError):
        left = default
    if kind == DISPATCH_CONSULTATION:
        if left > 0:
            return SKILL_REQUEST_HINT_CONSULTATION, "when MAS asks you again in this consultation"
        return NO_SKILL_REQUEST_CONSULTATION, ""
    if left <= 0:
        return SKILL_REQUEST_LIMIT_REACHED, ""
    if kind == DISPATCH_PARALLEL:
        return (f"{SKILL_REQUEST_HINT_PARALLEL} {_skill_request_limit_note(left)}",
                "when MAS dispatches you again on this task")
    return f"{SKILL_REQUEST_HINT} {_skill_request_limit_note(left)}", "on your next step"


def _columns(whitespace: str, start: int = 0) -> int:
    """Columns that whitespace spans from column start, with a tab stop every four."""
    column = start
    for char in whitespace:
        column = column + 4 - column % 4 if char == "\t" else column + 1
    return column - start


def _leading(line: str) -> str:
    return line[: len(line) - len(line.lstrip(" \t"))]


def _item_content_column(item: re.Match) -> tuple[int, bool]:
    """Where a list item's content starts, from its marker match (CommonMark).

    Returns the content column, and whether the text after the marker starts there. A
    marker at the end of its line, or followed by five or more columns (the item then
    starts with indented code), puts the content one column past the marker.
    """
    after_marker = _columns(item.group(1)) + len(item.group(2))
    gap = _columns(item.group(3), after_marker)
    if 1 <= gap <= 4:
        return after_marker + gap, True
    return after_marker + 1, False


def _interrupts_paragraph(item: re.Match, line: str) -> bool:
    """CommonMark: an empty item, or an ordered one not numbered 1, continues a paragraph."""
    marker = item.group(2)
    if not line[item.end():].strip():
        return False
    return not marker[0].isdigit() or int(marker[:-1]) == 1


def _fence_opener(content: str) -> str | None:
    """The marker that content, a line from its first non-blank character, opens a fence with."""
    run = _FENCE_LINE.match(content)
    if run is None or run.group(1):
        return None
    if run.group(2)[0] == "`" and "`" in run.group(3):
        return None  # inline code in a paragraph, not a fence
    return run.group(2)


def _html_opener(content: str, paragraph: bool) -> tuple[re.Pattern | None, str] | None:
    """The HTML block that content, a line from its first non-blank character, opens.

    Returns (end, closing text) for a block of types 1 to 5, which runs until a line
    matches end, and (None, "") for one of types 6 and 7, which a blank line ends. A
    type 7 block (a lone tag of any other name) cannot interrupt a paragraph. None
    when content opens no HTML block.
    """
    raw = _HTML_RAW_START.match(content)
    if raw is not None:
        return _HTML_RAW_END, f"</{raw.group(1).lower()}>"
    for start, end, closing in _HTML_MARKED:
        if start.match(content):
            return end, closing
    tag = _HTML_TAG_START.match(content)
    if tag is not None and tag.group(1).lower() in _HTML_BLOCK_TAGS:
        return None, ""
    if not paragraph and _HTML_LONE_TAG.fullmatch(content.rstrip()):
        return None, ""
    return None


def _block_opened(content: str, leading: str, container: int,
                  paragraph: bool) -> tuple[tuple | None, bool]:
    """Whether content opens a fence or an HTML block, and the block still open after it.

    The block is (kind, end, closing line, container column): kind "fence" with its
    opening marker as end, "html" with the pattern its last line matches, or
    "html_blank" for a block a blank line ends. An HTML block that ends on its own
    first line opens and closes at once, so it leaves no block open.
    """
    marker = _fence_opener(content)
    if marker is not None:
        return ("fence", marker, leading + marker, container), True
    html = _html_opener(content, paragraph)
    if html is None:
        return None, False
    end, closing = html
    if end is None:
        return ("html_blank", None, "", container), True
    if end.search(content):
        return None, True
    return ("html", end, leading + closing, container), True


def _open_block(text: str) -> str | None:
    """The line that closes a block still open at the end of text, or None.

    Follows CommonMark as far as skill files need, for the two kinds of block that
    would swallow what a prompt adds after a cut: fenced code, and HTML blocks that
    only an end marker closes (comments, <pre>, <script> and the like). A block opens
    on a line indented at most three columns past the content column of the list item
    it sits in (column 0 outside any list); a line indented further is indented code
    or paragraph text and opens nothing. A fence closes on a run of its own character,
    at least as long, with nothing after it and the same indentation limit; an HTML
    block closes on a line holding its end marker; either closes when a non-blank line
    falls left of its list item's content column, which ends the item. A fence-looking
    line inside an HTML block is HTML, not a fence. The closing line returned carries
    the opener's own indentation, so it lands in the same list item: a closer at
    column 0 would end the item and open a new fence instead. An HTML block that a
    blank line ends needs no closing line, because the notice follows a blank line.
    """
    items: list[int] = []  # content columns of the open list items, innermost last
    block: tuple | None = None
    paragraph = False  # the previous line was paragraph text a line may continue
    for line in text.splitlines():
        blank = not line.strip()
        if block is not None:
            kind, end, _closing, container = block
            if blank:
                if kind == "html_blank":
                    block = None
                paragraph = False
                continue
            indent = _columns(_leading(line))
            if indent >= container:
                if kind == "fence":
                    run = _FENCE_LINE.match(line)
                    if (run is not None and indent - container <= 3
                            and run.group(2)[0] == end[0] and len(run.group(2)) >= len(end)
                            and not run.group(3).strip()):
                        block = None
                elif kind == "html" and end.search(line):
                    block = None
                continue
            block = None  # The line ends the list item, and the block with it.
        if blank:
            paragraph = False
            continue
        indent = _columns(_leading(line))
        content = line.lstrip(" \t")
        item = _LIST_ITEM.match(line)
        if item is not None and paragraph and not _interrupts_paragraph(item, line):
            item = None
        lazy = paragraph and item is None and not (
            _HEADING.match(content) or _fence_opener(content)
            or _html_opener(content, True))
        if not lazy:
            while items and indent < items[-1]:
                items.pop()
        container = items[-1] if items else 0
        if indent - container >= 4:
            continue  # indented code, or the continuation of a paragraph
        leading = _leading(line)
        if item is not None:
            container, content_follows = _item_content_column(item)
            items.append(container)
            content = line[item.end():] if content_follows else ""
            leading = re.sub(r"\S", " ", line[:item.end()])
        opened, started = _block_opened(content, leading, container,
                                        paragraph and item is None)
        if started:
            block = opened
            paragraph = False
        else:
            paragraph = bool(content.strip()) and not _HEADING.match(content)
    if block is None or not block[2]:
        return None
    return block[2]


def _closing_room(line: str) -> int:
    """Characters a closing line for a block this line opens would take, or 0."""
    prefix = _OPENER_PREFIX.match(line).end()
    content = line[prefix:]
    marker = _fence_opener(content)
    if marker is not None:
        return prefix + len(marker)
    html = _html_opener(content, False)
    if html is not None and html[1]:
        return prefix + len(html[1])
    return 0


def _cut_at_line(text: str, limit: int) -> str:
    """text cut to at most limit characters, at a line break when one is near the end."""
    cut = text.rfind("\n", 0, limit)
    if cut < limit // 2:
        cut = limit
    return text[:cut].rstrip()


def _bound_text(text: str, cap: int) -> tuple[str, bool]:
    """Cut text to at most cap characters, closing a block the cut leaves open.

    A cut inside a fenced code block, or inside an HTML block that only an end marker
    closes, would leave the truncation notice and everything the prompt adds after it
    inside that block. So the cut leaves room for the longest closing line any opener
    in text could need, and a block still open at the cut is closed by the line
    _open_block returns. The result never exceeds cap.
    """
    if len(text) <= cap:
        return text, False
    reserve = max((_closing_room(line) for line in text.splitlines()), default=0)
    shown = _cut_at_line(text, max(0, cap - (reserve + 1 if reserve else 0)))
    closing = _open_block(shown)
    if closing is not None:
        shown = f"{shown}\n{closing}"
    return shown, True


def _project_dir(project_id: str) -> Path:
    from core.utils.config import resolve_project_dir
    return resolve_project_dir(project_id, projects_root=ROOT / "projects")


def _unindexed_rows(project_id: str) -> list[dict]:
    """The events standing_rules.index_project would append now, newest first.

    A read-only assembly reads them as if they were in the store. Never raises.
    """
    if not project_id:
        return []
    try:
        from core.db import query_events
        from core.engine import standing_rules as rules_store

        project_dir = _project_dir(project_id)
        sets: dict[str, list] = {}
        for rule in rules_store.load_register(project_dir / rules_store.REGISTER_RELATIVE):
            sets.setdefault(rule.id.split("/")[0], []).append(rule)
        records = [(rules_store.RULES_EVENT, key, {"rules": [asdict(r) for r in rules]})
                   for key, rules in sets.items()]
        records += [(rules_store.LESSON_EVENT, rules_store._digest(entry), {"entry": entry})
                    for entry in rules_store._routed_lessons(project_dir)]
        recorded: dict[tuple[str, str], str] = {}
        for action in (rules_store.RULES_EVENT, rules_store.LESSON_EVENT):
            for row in query_events(project_id, action_type=action, limit=100000):
                payload = row["payload"]
                payload = payload if isinstance(payload, dict) else json.loads(payload)
                inputs = payload["params"]["inputs"]
                recorded.setdefault((action, inputs["key"]), inputs["digest"])
        return [
            {"project_id": project_id, "action_type": action,
             "payload": {"params": {"inputs": {"key": key, **body}}}}
            for action, key, body in records
            if recorded.get((action, key)) != rules_store._digest(body)
        ][::-1]
    except Exception as exc:
        logger.warning("standing-rule preview failed: %s", exc)
        return []


def _with_unauthorized_note(block: str, skipped: list) -> str:
    """Append the skills this agent may not use, as advice for the master."""
    lines = [f"- `{r.skill}`: {r.reason}" for r in skipped]
    note = ("Recommended for the master; not authorized for this agent:\n"
            + "\n".join(lines))
    if not block:
        return f"## Recommended Skill Use\n\n{note}"
    return f"{block.rstrip()}\n\n{note}"


UNIT_RULING_CHARS = 200
UNIT_RULINGS_CAP = 4000
UNIT_RULINGS_KEY = "injected_unit_rulings"


def _board_unit(project_id: str, unit_id: str) -> tuple[list[dict], dict | None]:
    from core.engine.task_board import load_units
    units = load_units(_project_dir(project_id) / "execution" / "task_board.yaml")
    wanted = unit_id.lower()
    return units, next((u for u in units if str(u.get("unit_id", "")).lower() == wanted), None)


def unit_rulings_section(state: dict, unit_id: str, mentions: tuple[str, ...] | list[str] = ()) -> str:
    """Body of the Unit Rulings section: every decision naming the unit, an alias or a mention.

    Text stops at UNIT_RULING_CHARS per decision and the block at UNIT_RULINGS_CAP; past
    the cap decisions are listed by id only, so an agent can still cite every one.
    The block sits after the stable prefix, never in it: rulings differ by unit, and the
    prefix fingerprint must stay equal across the units of one agent.
    """
    from core.engine import readers
    project_id = state.get("core_identity", {}).get("project_id", "")
    _units, unit = _board_unit(project_id, unit_id) if project_id else ([], None)
    aliases = list((unit or {}).get("aliases") or [])
    terms = list(dict.fromkeys([unit_id, *aliases, *mentions]))
    log = (state.get("decisions") or {}).get("decision_log") or []
    rows = readers._rulings_naming(log, terms)
    head = f"Searched for: {', '.join(terms)}. Newest first."
    if unit is None:
        head += f" Unit {unit_id} is not on this project's board."
    if not rows:
        return f"{head}\nNo recorded decision names them."
    lines, used = [], 0
    for row in rows:
        text = " ".join(row["value"].split())
        if len(text) > UNIT_RULING_CHARS:
            text = text[:UNIT_RULING_CHARS].rstrip() + "..."
        tail = f" [superseded by {row['superseded_by']}]" if row["superseded_by"] else ""
        line = f"- {row['decision_id']} ({row['date'] or 'undated'}, {row['source']}): {text}{tail}"
        if used + len(line) + 1 > UNIT_RULINGS_CAP:
            break
        lines.append(line)
        used += len(line) + 1
    rest = rows[len(lines):]
    out = (head + "\nA brief that contradicts one of these goes back to the master; "
           "it is not followed.\n" + "\n".join(lines))
    if rest:
        out += (f"\n- {len(rest)} more, ids only (text: mas decisions): "
                + ", ".join(str(r["decision_id"]) for r in rest))
    return out


def unit_warnings(state: dict, agent_id: str, unit_id: str | None) -> list[str]:
    """Warnings for a prompt served in a project that has units; never an error."""
    project_id = state.get("core_identity", {}).get("project_id", "")
    if not project_id:
        return []
    units, _unit = _board_unit(project_id, unit_id or "")
    if not units:
        return []
    warnings = []
    if not unit_id and _projection_paths(agent_id) == DELIVERY_PROJECTION:
        warnings.append(
            f"project has units but {agent_id} was served without --unit; "
            "its envelope carries no rulings on a unit"
        )
    from core.engine import standing_rules
    if not (_project_dir(project_id) / standing_rules.REGISTER_RELATIVE).is_file():
        warnings.append(
            "project has units but no standing-rule register "
            f"({standing_rules.REGISTER_RELATIVE.as_posix()}); no Standing Rules block is served"
        )
    return warnings


class PromptAssembler:
    """
    Assembles agent system prompts by injecting scoped state context
    into .md templates.

    With ``read_only`` an assembly writes nothing: no registry projection, no indexing of
    rules and lessons, the store is opened read-only, and no store or vector directory is
    created. The text is the one a normal assembly gives, with one exception: while rules
    and lessons are not indexed, the recent events recalled for a consultant or the
    inquirer can differ from those of the next real prompt.
    """

    def __init__(self, agents_dir: Path = AGENTS_DIR, skill_bridge: Any = None,
                 read_only: bool = False):
        self.agents_dir = agents_dir
        self.read_only = read_only
        # Tests inject a SkillBridge over a temporary skills tree. Otherwise each assembly
        # builds a fresh bridge, so a skill added between assemblies is seen.
        self._skill_bridge = skill_bridge
        # One bridge serves every lookup within one assembly, so the catalogue is read
        # once per prompt. Thread-local, because the orchestration loop assembles
        # parallel agents' prompts on one assembler from several threads.
        self._assembly = threading.local()
        # Safe defaults for callers/tests that replace ``assemble`` while still
        # consuming the provider-neutral envelope.
        self.last_token_count = 0
        self.last_prompt_metadata: dict[str, Any] = {}

    def _bridge(self) -> Any:
        if self._skill_bridge is not None:
            return self._skill_bridge
        shared = getattr(self._assembly, "bridge", None)
        if shared is not None:
            return shared
        from core.engine.skill_bridge import SkillBridge
        bridge = SkillBridge()
        if getattr(self._assembly, "active", False):
            self._assembly.bridge = bridge
        return bridge

    @staticmethod
    def _ensure_registry_projected() -> None:
        """Re-project the registry tables if their sources changed; never blocks a prompt."""
        try:
            from core.engine.registry_projection import ensure_projected
            ensure_projected()
        except Exception as exc:
            logger.warning("registry projection check failed: %s", exc)

    def _db_template_path(self, agent_id: str) -> str | None:
        """Query mas_agents for template_path. Returns None on any error or miss."""
        try:
            from core.db import _get_connection, DB_PATH
            from core.engine.store_guard import configured_db_path
            with _get_connection(configured_db_path() or DB_PATH) as conn:
                row = conn.execute(
                    "SELECT template_path FROM mas_agents WHERE agent_id = ?",
                    (agent_id,),
                ).fetchone()
                if row and row["template_path"]:
                    return row["template_path"]
        except Exception as exc:
            logger.debug("DB template_path lookup failed; using filesystem: %s", exc)
        return None

    def get_template_path(self, agent_id: str) -> Path:
        canonical_agent_id = normalize_agent_id(agent_id) or agent_id
        # DB registry is primary source; filesystem is fallback
        db_path = self._db_template_path(canonical_agent_id)
        if db_path:
            p = Path(db_path)
            return p if p.is_absolute() else ROOT.parent / p
        return self.agents_dir / f"{canonical_agent_id}.md"

    def load_template(self, agent_id: str) -> str:
        """Load the raw .md template for an agent (strips YAML frontmatter)."""
        canonical_agent_id = normalize_agent_id(agent_id) or agent_id
        path = self.get_template_path(canonical_agent_id)
        if not path.exists():
            raise FileNotFoundError(f"Agent template not found: {path}")
        content = path.read_text(encoding="utf-8")
        # Strip YAML frontmatter (--- ... ---)
        if content.startswith("---"):
            end = content.find("---", 3)
            if end != -1:
                content = content[end + 3:].lstrip()
        return content

    def _authorized_skills(self, agent_id: str) -> list[dict]:
        """Return authorized skills for this agent as serializable dicts."""
        try:
            return [s.to_dict() for s in self._bridge().authorized_skills(agent_id)]
        except Exception:
            return []

    def _build_skill_access_block(
        self,
        agent_id: str,
        skills: list[dict],
        *,
        inline: bool = False,
        required_skills: list[str] | None = None,
        inlined: list[str] | None = None,
        delivered: list[str] | None = None,
        request_note: str = "",
    ) -> str:
        """Human-readable skill access section appended to prompts.

        The default sentence names no single client's command, because the same prompt
        reaches Claude Code, Copilot, opencode and MCP-only clients. ``inline`` replaces
        it for a runtime with no loader, where any command named would not exist. The
        block claims included text only for the skills the prompt carries: ``inlined``
        under Inlined Skills, and ``delivered`` under Grounded Context, where the
        orchestration loop puts a skill an earlier skill_request asked for.
        ``request_note`` says how, or whether, to request another skill; the caller
        passes "" when the Recommended Skill Use block that follows already says it, so
        the prompt says it once.
        """
        if not skills:
            return (
                "## Skill Access\n"
                "Authorized skills: none\n"
                "If a skill is required, delegate to an authorized agent.\n"
            )

        names = ", ".join(_skill_label(s) for s in skills if _skill_label(s))
        lines = ["## Skill Access", f"Authorized skills: {names}"]
        if inline:
            lines.append(
                "This runtime has no skill command and no skill tool, so a skill reaches "
                "you only as text MAS puts in your prompt."
            )
            if inlined:
                listed = ", ".join(f"`{name}`" for name in inlined)
                lines.append(
                    f"The text of these REQUIRED skills is included below, under "
                    f"Inlined Skills: {listed}."
                )
            if delivered:
                listed = ", ".join(f"`{name}`" for name in delivered)
                lines.append(
                    f"The full text of {listed}, delivered on a skill_request, is "
                    f"included under Grounded Context."
                )
            if not inlined and not delivered:
                if required_skills:
                    lines.append(
                        "No skill text is included in this prompt. Inlined Skills says "
                        "why for each REQUIRED skill."
                    )
                else:
                    lines.append(
                        "No REQUIRED skill applies to this step, so no skill text is "
                        "included."
                    )
            if request_note:
                lines.append(request_note)
        else:
            lines.append(
                "When a skill can improve speed or grounding, load it with your client's "
                "own skill command (for example `/skill-name` in Claude Code, Copilot or "
                "opencode) or with the `mas_skill` MCP tool."
            )
        lines.append("Reference skill outputs in your `art` list when relevant.")
        return "\n".join(lines) + "\n"

    def _build_inline_skill_block(
        self,
        agent_id: str,
        recommendations: list,
        *,
        delivered: list[str] | None = None,
        arrival: str = "on your next step",
    ) -> tuple[str, dict]:
        """Inline the text of each REQUIRED skill the agent is authorized for.

        Returns the prompt block and a delivery record for ``last_prompt_metadata``. A
        skill the agent is not authorized for, or one that is not installed, is named
        with the reason and never inlined. A skill in ``delivered``, whose full text a
        skill_request already put under Grounded Context, is named and not repeated.
        Each body is bounded by INLINE_SKILL_CHAR_CAP, and a cut body ends with a
        notice naming the file that holds the rest, so the truncation is never silent.
        All bodies together are bounded by INLINE_TOTAL_CHAR_CAP: a skill that would
        cross it is named with its file, in policy order, so the first REQUIRED skills
        are the ones inlined. Both notices offer a skill_request only when ``arrival``
        says when MAS would deliver it, so "" offers none. Never raises.
        """
        record: dict[str, Any] = {
            "mode": SKILL_DELIVERY_INLINE,
            "agent_id": agent_id,
            "char_cap": INLINE_SKILL_CHAR_CAP,
            "total_char_cap": INLINE_TOTAL_CHAR_CAP,
            "total_characters": 0,
            "inlined": [],
            "not_inlined": [],
        }
        required: list[str] = []
        for rec in recommendations or []:
            name = str(getattr(rec, "skill", "") or "")
            if getattr(rec, "required", False) and name and name not in required:
                required.append(name)
        if not required:
            return "", record

        try:
            bridge = self._bridge()
        except Exception:
            bridge = None

        from core.engine.skill_bridge import strip_frontmatter

        already = set(delivered or ())
        sections: list[str] = []
        skipped: list[str] = []
        used = 0
        for name in required:
            reason = ""
            skill_path = ""
            text = ""
            try:
                if bridge is None:
                    reason = "skill_bridge_unavailable"
                else:
                    skill = bridge.get_skill(name)
                    # SKILL_ACCESS grants folder names, so authorize the resolved key.
                    if skill is not None:
                        name = skill.key
                    if not bridge.is_skill_authorized(agent_id, name):
                        reason = "not_authorized"
                    elif name in already:
                        reason = "delivered_on_request"
                    elif skill is None or not skill.installed:
                        reason = "not_found"
                    else:
                        skill_path = os.path.abspath(str(skill.path))
                        text = bridge.read_skill_text(skill)
            except Exception:
                reason = reason or "unreadable"

            shown = ""
            truncated = False
            body = ""
            if not reason:
                body = strip_frontmatter(text).strip()
                shown, truncated = _bound_text(body, INLINE_SKILL_CHAR_CAP)
                if used + len(shown) > INLINE_TOTAL_CHAR_CAP:
                    reason = "over_total_cap"

            if reason:
                record["not_inlined"].append({"skill": name, "reason": reason})
                if reason == "not_authorized":
                    skipped.append(
                        f"- `{name}`: you are not authorized for this skill. "
                        "Delegate the step to an agent that is."
                    )
                elif reason == "delivered_on_request":
                    skipped.append(
                        f"- `{name}`: its full text is included under Grounded Context, "
                        "so it is not repeated here."
                    )
                elif reason == "not_found":
                    skipped.append(
                        f"- `{name}`: not installed in this workspace, so its text "
                        "cannot be included."
                    )
                elif reason == "over_total_cap":
                    request = (
                        f' Request it with `"skill_request": {{"name": "{name}"}}` and '
                        f"it arrives {arrival}." if arrival else ""
                    )
                    skipped.append(
                        f"- `{name}`: not included, because the skill text already in "
                        f"this prompt ({used:,} characters) leaves no room for it under "
                        f"the {INLINE_TOTAL_CHAR_CAP:,}-character bound. Its text is in "
                        f"{skill_path}.{request}"
                    )
                else:
                    skipped.append(
                        f"- `{name}`: its SKILL.md could not be read"
                        + (f" ({skill_path})." if skill_path else ".")
                    )
                continue

            used += len(shown)
            section = [f"### Skill: {name}", f"Source: {skill_path}", "", shown]
            if truncated:
                request = (
                    f" A skill_request for `{name}` brings up to "
                    f"{REQUESTED_SKILL_CHAR_CAP:,} characters of it {arrival}."
                    if arrival else ""
                )
                section += [
                    "",
                    f"[Truncated: showing {len(shown):,} of {len(body):,} characters. "
                    f"The full text is in {skill_path}.{request}]",
                ]
            sections.append("\n".join(section))
            record["inlined"].append({
                "skill": name,
                "characters": len(shown),
                "truncated": truncated,
            })

        record["total_characters"] = used
        lines = ["## Inlined Skills"]
        if sections:
            lines.append(
                "Apply each skill below before producing a final decision, and record "
                "it in `skill_used` / `sk_used`."
            )
            lines.append("")
            lines.append("\n\n".join(sections))
        elif already:
            listed = ", ".join(f"`{name}`" for name in sorted(already))
            lines.append(
                f"No skill text is inlined under this heading. The full text of {listed} "
                "is included under Grounded Context."
            )
        else:
            lines.append("No skill text is included in this prompt.")
        if skipped:
            lines.append("")
            lines.append("Not inlined:")
            lines.extend(skipped)
        return "\n".join(lines).strip() + "\n", record

    def _delivered_skills(self, agent_id: str, grounded: Any) -> tuple[list[str], str, str]:
        """The skills that skill_requests delivered in this prompt's grounded context.

        Returns the folder keys delivered, the grounded context the agent may read, and
        the text of the delivered skill sections. Only a section rendered from a readable
        SKILL.md counts as delivered, never a notice or a knowledge answer. The
        orchestration loop keys requested text to the agent that asked for it, and
        SKILL_ACCESS still decides: a section for a skill the agent is not authorized
        for is dropped and the rest of the context kept. A bridge that fails denies
        nothing, so the context is kept as the caller sent it.
        """
        from core.engine.skill_bridge import SKILL_PROMPT_PREAMBLE

        text = str(grounded or "")
        sections = _grounded_sections(text)
        if not any(kind == _SKILL_SECTION for kind, _name, _text in sections):
            return [], text, ""
        try:
            bridge = self._bridge()
        except Exception:
            bridge = None
        delivered: list[str] = []
        kept: list[str] = []
        skill_parts: list[str] = []
        dropped = False
        for kind, name, section in sections:
            body = section.split("\n", 1)[1].lstrip() if "\n" in section else ""
            if kind != _SKILL_SECTION or not name or not body.startswith(SKILL_PROMPT_PREAMBLE):
                kept.append(section)
                continue
            key, denied = name, False
            if bridge is not None:
                try:
                    skill = bridge.get_skill(name)
                    key = skill.key if skill is not None else name
                    denied = not bridge.is_skill_authorized(agent_id, key)
                except Exception:
                    key, denied = name, False
            if denied:
                logger.warning(
                    "Skill %r delivered to %s, which is not authorized for it; dropped "
                    "from the prompt.", key, agent_id,
                )
                dropped = True
                continue
            kept.append(section)
            skill_parts.append(section)
            if key not in delivered:
                delivered.append(key)
        readable = compose_grounded_context(kept) if dropped else text
        return delivered, readable, "\n\n".join(skill_parts)

    def _skill_allowed(self, agent_id: str, name: str) -> bool:
        """True when SKILL_ACCESS grants the skill to the agent (an uninstalled skill counts)."""
        try:
            bridge = self._bridge()
            skill = bridge.get_skill(name)
            return bool(bridge.is_skill_authorized(agent_id, skill.key if skill else name))
        except Exception:
            return False

    def _skill_recommendations(
        self,
        state: dict,
        extra_context: dict | None,
    ) -> list:
        """Phase-aware skill triggers for this state. Returns [] on any error."""
        try:
            from core.engine.skill_trigger import SkillTriggerPolicy
            project_id = state.get("core_identity", {}).get("project_id", "")
            if project_id:
                from core.utils.config import resolve_project_dir
                project_dir = resolve_project_dir(project_id, projects_root=ROOT / "projects")
            else:
                project_dir = None
            event = None
            changed_paths: list[str] = []
            status = None
            if extra_context:
                event = extra_context.get("runtime_event")
                raw_paths = extra_context.get("changed_paths", [])
                if isinstance(raw_paths, str):
                    changed_paths = [p.strip() for p in raw_paths.splitlines() if p.strip()]
                elif isinstance(raw_paths, list):
                    changed_paths = [str(p) for p in raw_paths]
                status = extra_context.get("runtime_status")
            return SkillTriggerPolicy().recommendations_for(
                state=state,
                project_dir=project_dir,
                event=str(event) if event else None,
                changed_paths=changed_paths,
                status=str(status) if status else None,
            )
        except Exception:
            return []

    def _build_recommended_skill_block(
        self,
        state: dict,
        extra_context: dict | None,
        recommendations: list | None = None,
        inlined: list[str] | None = None,
        delivered: list[str] | None = None,
        request_note: str = "",
    ) -> str:
        """Render phase-aware required/recommended skill triggers.

        ``inlined`` names the skills whose text the inline block carries and
        ``delivered`` those skill_requests put under Grounded Context, so the triggers
        claim included text for those alone. In inline mode the block ends with
        ``request_note``, the sentence _skill_request_terms picks for this exchange.
        """
        try:
            from core.engine.skill_trigger import SkillTriggerPolicy
            if recommendations is None:
                recommendations = self._skill_recommendations(state, extra_context)
            project_id = state.get("core_identity", {}).get("project_id", "")
            return SkillTriggerPolicy.render_block(
                recommendations,
                project_id,
                inline=_inline_skill_delivery(extra_context),
                inlined=inlined,
                delivered=delivered,
                request_note=request_note,
            )
        except Exception:
            return ""

    def _append_missing_context_sections(
        self,
        prompt: str,
        template: str,
        context: dict[str, str],
        served: str = "",
    ) -> str:
        """
        Backward-compatible context injection.
        If templates don't define injected placeholders, append key context blocks.
        """
        # The served task leads. It is appended after the placeholders are filled, so
        # nothing another agent wrote in it can fill one.
        sections: list[str] = [served] if served else []

        if "{injected_project_id}" not in template or "{injected_current_phase}" not in template:
            sections.append(
                "## Runtime Context\n"
                f"- project_id: {context.get('injected_project_id', '')}\n"
                f"- current_phase: {context.get('injected_current_phase', '')}"
            )

        if "{injected_shared_state}" not in template:
            sections.append(
                "## Scoped Shared State\n"
                f"{context.get('injected_shared_state', '')}".rstrip()
            )

        # Preserve inquirer behavior: no wire instruction injection.
        if "{injected_wire_instruction}" not in template:
            wire = context.get("injected_wire_instruction", "").strip()
            if wire:
                sections.append(wire)

        optional_keys = (
            _PLAN_KEY,
            UNIT_RULINGS_KEY,
            "injected_consultation_question",
            "injected_consultation_context",
            "injected_consultation_synthesis",
            "injected_grounded_context",
            "injected_domain_context",
            "injected_recent_events",
            "injected_graph_context",
        )
        for key in optional_keys:
            if f"{{{key}}}" in template:
                continue
            val = (context.get(key) or "").strip()
            if not val:
                continue
            label = key.replace("injected_", "").replace("_", " ").title().replace("Hr ", "HR ")
            sections.append(f"## {label}\n{val}")

        if not sections:
            return prompt
        return f"{prompt.rstrip()}\n\n" + "\n\n".join(sections) + "\n"

    def assemble(self, agent_id: str, state: dict,
                 extra_context: dict | None = None) -> str:
        """
        Assemble a complete prompt for an agent.
        Injects scoped state and any extra context.

        After assembly, self.last_token_count holds the estimated
        token count of the assembled prompt.
        """
        self._assembly.active = True
        self._assembly.bridge = None
        try:
            with reading_only() if self.read_only else nullcontext():
                return self._assemble(agent_id, state, extra_context)
        finally:
            self._assembly.active = False
            self._assembly.bridge = None

    def _assemble(self, agent_id: str, state: dict,
                  extra_context: dict | None = None) -> str:
        canonical_agent_id = normalize_agent_id(agent_id) or agent_id
        if not self.read_only:
            self._ensure_registry_projected()
        template = self.load_template(canonical_agent_id)
        stable_prefix = template.rstrip()
        rules_block = self._standing_rules_block(state, canonical_agent_id)
        if rules_block:
            stable_prefix = f"{stable_prefix}\n\n{rules_block}"
        projected = _project_state(state, canonical_agent_id)
        compact = _compact_projection(projected)
        served, served_texts = _served_task(state, canonical_agent_id, extra_context or {})
        if served_texts and "workflow" in compact:
            compact["workflow"] = _elide(compact["workflow"], served_texts)
        # The master reads HR's plan in its own section.
        plan_section = ""
        if canonical_agent_id == "master_orchestrator":
            plan_section = _deployment_plan_section(state)
            if isinstance(compact.get("capability"), dict):
                compact["capability"] = {k: v for k, v in compact["capability"].items()
                                         if k != "deployment_plan"}

        # Compress large state projections to stay within token budget
        state_yaml = yaml.dump(compact, default_flow_style=False,
                               allow_unicode=True, sort_keys=False)
        if estimate_tokens(state_yaml) > _COMPRESSION_TOKEN_THRESHOLD:
            granted_evaluation = compact.get("evaluation")
            compact = compress(compact, mode="summary")
            if granted_evaluation:
                # The summary fields have no evaluation section; the evaluator and the
                # trainer are granted it because it is the input they work on.
                compact["evaluation"] = granted_evaluation
            state_yaml = yaml.dump(
                compact,
                default_flow_style=False,
                allow_unicode=True,
                sort_keys=False,
            )

        # Wire protocol instruction (agent-to-agent outputs only; never for human-facing)
        # Inquirer is excluded — its output is natural language for humans.
        _WIRE_INSTRUCTION = (
            "\n\n## Output Format\n"
            "For all agent-to-agent outputs (handoff payloads, consultation responses), "
            "use MAS wire protocol v1.0:\n"
            "- Status: compact code, e.g. `\"s\": \"task:complete\"` (this handoff is done, "
            "the phase continues) or `\"s\": \"phase:complete\"` (ends the phase)\n"
            "- Version: `\"_v\": \"1.0\"` in every payload\n"
            "- Omit empty lists and null fields\n"
            "- Optional reasoning (`rsn`): max 100 words\n"
            "- Human-facing text (CHECKPOINT.md, reports) uses expand() — stay structured here.\n"
        ) if canonical_agent_id != "inquirer_agent" else ""

        context = {
            "injected_project_id": state.get("core_identity", {}).get("project_id", ""),
            "injected_current_phase": state.get("core_identity", {}).get("current_phase", ""),
            "injected_shared_state": state_yaml,
            "injected_wire_instruction": _WIRE_INSTRUCTION,
        }

        if plan_section:
            context[_PLAN_KEY] = plan_section

        # Add section-specific convenience keys
        if "workflow" in compact:
            context["injected_pending_items"] = yaml.dump(
                compact["workflow"].get("pending_assignments", []),
                default_flow_style=False, allow_unicode=True,
            )
            context["injected_recent_handoffs"] = yaml.dump(
                compact["workflow"].get("handoff_history", [])[-2:],
                default_flow_style=False, allow_unicode=True,
            )

        if "consultation" in compact:
            context["injected_active_consultation"] = yaml.dump(
                compact["consultation"].get("consultation_requests", [])[-1:],
                default_flow_style=False, allow_unicode=True,
            )

        if "project_definition" in compact:
            spec = compact["project_definition"].get("clarified_specification")
            context["injected_clarified_specification"] = (
                yaml.dump(spec, default_flow_style=False, allow_unicode=True)
                if spec else "(not yet available)"
            )
            context["injected_original_brief"] = (
                compact["project_definition"].get("original_brief") or "(not yet available)"
            )

        # Skill access context (authorization + runtime discoverability)
        authorized_skills = self._authorized_skills(canonical_agent_id)
        context["injected_authorized_skills"] = yaml.dump(
            authorized_skills, default_flow_style=False, allow_unicode=True, sort_keys=False
        )
        context["injected_authorized_skill_names"] = (
            ", ".join(_skill_label(s) for s in authorized_skills if _skill_label(s))
            if authorized_skills else "(none)"
        )
        inline_skills = _inline_skill_delivery(extra_context)
        request_note, arrival = (
            _skill_request_terms(extra_context) if inline_skills else ("", "")
        )
        recommendations = self._skill_recommendations(state, extra_context)
        # A skill the agent is not authorized for is never asked of it, REQUIRED or not.
        not_authorized = [
            r for r in recommendations if not self._skill_allowed(canonical_agent_id, r.skill)
        ]
        all_recommendations = recommendations
        recommendations = [r for r in recommendations if r not in not_authorized]
        required_skills = [
            str(rec.skill) for rec in recommendations if getattr(rec, "required", False)
        ]
        # A skill an earlier skill_request asked for arrives as grounded context. The
        # blocks below count its text as included, so none of them denies it or offers
        # to request it again. An agent the skill is not granted to never sees it.
        delivered_names, readable_grounded, delivered_text = self._delivered_skills(
            canonical_agent_id, (extra_context or {}).get("injected_grounded_context")
        )
        # Inline delivery only: REQUIRED skill text goes in a block of its own, after the
        # stable prefix like every other injected block (prompt-token-contract.md). It is
        # built first, because the blocks that describe it must name what it carries.
        delivery_record: dict[str, Any] | None = None
        context["injected_inlined_skills"] = ""
        if inline_skills:
            context["injected_inlined_skills"], delivery_record = (
                self._build_inline_skill_block(
                    canonical_agent_id,
                    all_recommendations,  # it records each unauthorized skill as not inlined
                    delivered=delivered_names,
                    arrival=arrival,
                )
            )
        inlined_names = [
            str(item["skill"]) for item in (delivery_record or {}).get("inlined", [])
        ]
        context["injected_recommended_skill_use"] = self._build_recommended_skill_block(
            state, extra_context, recommendations, inlined_names, delivered_names,
            request_note,
        )
        if not_authorized:
            context["injected_recommended_skill_use"] = _with_unauthorized_note(
                context["injected_recommended_skill_use"], not_authorized
            )
        skill_access_block = self._build_skill_access_block(
            canonical_agent_id,
            authorized_skills,
            inline=inline_skills,
            required_skills=required_skills,
            inlined=inlined_names,
            delivered=delivered_names,
            request_note="" if context["injected_recommended_skill_use"] else request_note,
        )

        # Graph memory context injection (replaces part of state dump when available)
        # Only used when graph has ≥ 5 nodes — not enough data otherwise.
        graph_context = self._graph_context(canonical_agent_id, state)
        if graph_context:
            context["injected_graph_context"] = graph_context

        # SQLite recent-events injection — agents see what happened before them.
        # Phase is passed as the semantic search query: finds relevant past events
        # from the same phase across projects, not just the most recent ones.
        project_id = state.get("core_identity", {}).get("project_id", "")
        memory_query = self._memory_query(state)
        pending = _unindexed_rows(project_id) if self.read_only else []
        if not self.read_only:
            self._index_rules(project_id)
        sqlite_ctx = (
            self._memory_context(state, canonical_agent_id, extra_context or {}, pending)
            or self._sqlite_context(
                project_id, query=memory_query,
                **({"served_texts": served_texts} if served_texts else {}),
                **({"unindexed": len(pending)} if pending else {}))
        )
        if sqlite_ctx:
            context["injected_recent_events"] = sqlite_ctx

        if extra_context:
            # The delivery flags steer assembly; they are not prompt content.
            context.update({
                key: value for key, value in extra_context.items()
                if key not in (SKILL_DELIVERY_KEY, SKILL_REQUEST_KEY, DISPATCH_KIND_KEY,
                               SKILL_REQUESTS_LEFT_KEY, SERVED_HANDOFF_KEY, "pending_task")
            })
            if "injected_grounded_context" in extra_context:
                context["injected_grounded_context"] = readable_grounded

        prompt = _fill_placeholders(template, context)
        if rules_block:
            prompt = f"{prompt.rstrip()}\n\n{rules_block}\n"
        prompt = self._append_missing_context_sections(prompt, template, context, served)
        if ("{injected_authorized_skills}" not in template and
                "{injected_authorized_skill_names}" not in template):
            prompt = f"{prompt.rstrip()}\n\n{skill_access_block}"
        if ("{injected_recommended_skill_use}" not in template and
                context.get("injected_recommended_skill_use")):
            prompt = f"{prompt.rstrip()}\n\n{context['injected_recommended_skill_use']}\n"
        if ("{injected_inlined_skills}" not in template and
                context.get("injected_inlined_skills")):
            prompt = f"{prompt.rstrip()}\n\n{context['injected_inlined_skills']}"
        self.last_token_count: int = _token_counter.count(prompt)
        skill_text = skill_access_block
        skill_text += context.get("injected_recommended_skill_use", "")
        skill_text += context.get("injected_inlined_skills", "")
        skill_text += delivered_text
        memory_text = "\n".join(
            part for part in (graph_context, sqlite_ctx) if part
        )
        runtime_text = "\n".join(
            part
            for part in (
                served,
                context.get("injected_project_id", ""),
                context.get("injected_current_phase", ""),
                context.get("injected_wire_instruction", ""),
            )
            if part
        )
        components = {
            "static_prefix": _token_counter.count(stable_prefix),
            "state": _token_counter.count(state_yaml),
            "memory": _token_counter.count(memory_text),
            "skills": _token_counter.count(skill_text),
            "runtime": _token_counter.count(runtime_text),
        }
        components["unclassified"] = max(
            0, self.last_token_count - sum(components.values())
        )
        self.last_prompt_metadata: dict[str, Any] = {
            "schema_version": "1.0",
            "measurement": "heuristic_estimate",
            "billable": False,
            "cache_ready": True,
            "total_estimated_tokens": self.last_token_count,
            "components": components,
            "stable_prefix": {
                "sha256": hashlib.sha256(
                    stable_prefix.encode("utf-8")
                ).hexdigest(),
                "characters": len(stable_prefix),
                "estimated_tokens": components["static_prefix"],
            },
            "memory_query": memory_query,
        }
        if delivery_record is not None:
            # Read by the orchestration loop, which audits the inlined skills only once
            # the provider call has returned without error.
            self.last_prompt_metadata["skill_delivery"] = delivery_record
        return prompt

    @staticmethod
    def _standing_rules_block(state: dict, agent_id: str) -> str:
        """Standing Rules section for this agent, from the project's register.

        A malformed register raises StandingRulesError: a broken rule must not
        silently vanish from the envelope.
        """
        project_id = state.get("core_identity", {}).get("project_id", "")
        if not project_id:
            return ""
        from core.engine import standing_rules
        register = _project_dir(project_id) / standing_rules.REGISTER_RELATIVE
        rules = standing_rules.rules_for_agent(standing_rules.load_register(register), agent_id)
        return standing_rules.render_block(
            rules, f"projects/{project_id}/{standing_rules.REGISTER_RELATIVE.as_posix()}")

    @staticmethod
    def _index_rules(project_id: str) -> None:
        """Keep the store's copy of the rules and lessons current; never blocks a prompt."""
        if not project_id:
            return
        try:
            from core.engine import standing_rules
            standing_rules.index_project(project_id, _project_dir(project_id))
        except Exception as exc:
            logger.warning("standing-rule indexing failed: %s", exc)

    @staticmethod
    def _memory_context(state: dict, agent_id: str, extra_context: dict,
                        pending: list | tuple = ()) -> str:
        """Memory chosen for this dispatch: decisions, close summaries, handoffs.

        Consultants and the inquirer get none: they read only what the master gives them.
        "" leaves the section to the event recall below. Never raises.
        """
        paths = _projection_paths(agent_id)
        if not paths or paths == CONSULTANT_PROJECTION or agent_id == "inquirer_agent":
            return ""
        try:
            from core.engine import readers, standing_rules
            history = (state.get("workflow") or {}).get("handoff_history") or []
            wanted = extra_context.get(SERVED_HANDOFF_KEY)
            serving = next((
                h for h in reversed(history)
                if ((h.get("handoff_id") or h.get("id")) == wanted if wanted else
                    normalize_agent_id(h.get("to_agent") or h.get("to")) == agent_id
                    and readers._handoff_status(h) == "pending")), {})
            project_id = state.get("core_identity", {}).get("project_id", "")
            shown = str(extra_context.get(UNIT_RULINGS_KEY) or "")
            searched = re.match(r"Searched for: (.+?)\. Newest first\.", shown)
            if searched:
                unit_terms = searched.group(1).split(", ")
            else:
                task = str(serving.get("task_description") or serving.get("task") or "")
                units, _unit = _board_unit(project_id, "") if project_id else ([], None)
                unit_terms = []
                for unit in units:
                    names = [str(unit.get("unit_id")), *(unit.get("aliases") or [])]
                    if any(readers._term_pattern(n).search(task) for n in names):
                        unit_terms += names
            rule_ids = []
            if project_id:
                register = _project_dir(project_id) / standing_rules.REGISTER_RELATIVE
                rule_ids = [r.id for r in standing_rules.rules_for_agent(
                    standing_rules.load_register(register), agent_id)]
            return readers._task_memory(
                state, agent_id, serving, unit_terms, rule_ids, shown, pending)
        except Exception as exc:
            logger.warning("task memory failed; falling back to recent events: %s", exc)
            return ""

    @staticmethod
    def _memory_query(state: dict) -> str:
        """Build a bounded, project-specific FTS query for episodic recall."""
        ci = state.get("core_identity", {}) or {}
        definition = state.get("project_definition", {}) or {}
        raw = " ".join(
            str(value or "")
            for value in (
                ci.get("current_phase"),
                definition.get("target_area"),
                definition.get("project_goal"),
            )
        )
        stop = {
            "and", "the", "for", "with", "from", "into", "that", "this",
            "project", "current", "phase", "without",
        }
        terms: list[str] = []
        for token in re.findall(r"[A-Za-z0-9_-]{3,}", raw.lower()):
            if token in stop or token in terms:
                continue
            terms.append(token)
            if len(terms) >= 8:
                break
        return " OR ".join(terms)

    @staticmethod
    def _dedupe_memory_events(
        events: list[dict], *, cross_project: bool = False
    ) -> list[dict]:
        """Remove generic cross-project phase noise and repeated event summaries."""
        filtered: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for event in events:
            action = str(event.get("action_type") or "")
            intent = str(event.get("intent") or "").strip()
            if action in HOUSEKEEPING_EVENTS:
                continue
            if cross_project and action == "phase_transition":
                try:
                    payload = json.loads(event.get("payload") or "{}")
                except Exception:
                    payload = {}
                payload = payload.get("params", {}).get("inputs", payload)
                if payload.get("reconciled") or intent.lower().startswith(
                    "phase completed:"
                ):
                    continue
            signature = (action, intent.lower())
            if signature in seen:
                continue
            seen.add(signature)
            filtered.append(event)
            if len(filtered) >= 3:
                break
        return filtered

    def _sqlite_context(
        self,
        project_id: str,
        query: str = "",
        *,
        phase: str | None = None,
        served_texts: set[str] | None = None,
        unindexed: int = 0,
    ) -> str:
        """
        Query relevant agent events from SQLite for prompt injection.

        Strategy:
          1. Search locally with phase + project goal/target terms.
          2. Add recent local events when semantic recall is sparse.
          3. Use at most three deduplicated cross-project results, excluding generic
             reconciled phase-transition noise.

        Returns a compact formatted string, or "" if no events or DB unavailable.
        Never raises — all errors are swallowed to protect prompt assembly.
        `unindexed` counts the rule and lesson events a read-only assembly has not written.
        """
        # ``phase`` is the legacy public keyword. Keep it as a compatibility
        # alias while new callers pass the richer bounded query.
        if phase is not None and not query:
            query = phase
        if not project_id:
            return ""
        try:
            from core.db import semantic_search, query_project_history, format_events_for_prompt
            local = (
                semantic_search(query, project_id=project_id, limit=5)
                if query
                else []
            )
            # Events a normal assembly would index first are never shown, but they do
            # take places among the recent five.
            recent = query_project_history(project_id, limit=max(0, 5 - unindexed))

            def unserved(rows: list[dict]) -> list[dict]:
                # A handoff_created event's intent is its task text.
                return [e for e in rows
                        if _lines(e.get("intent")) not in (served_texts or ())]

            events = self._dedupe_memory_events(unserved([*local, *recent]))
            if len(events) < 2 and query:
                cross = semantic_search(query, project_id=None, limit=8)
                other = unserved([e for e in cross if e.get("project_id") != project_id])
                events.extend(
                    self._dedupe_memory_events(other, cross_project=True)
                )
                events = self._dedupe_memory_events(events)
            return format_events_for_prompt(events[:3])
        except Exception:
            return ""

    def _graph_context(self, agent_id: str, state: dict) -> str:
        """
        Inject agent graph context into the prompt.

        Strategy:
          1. Query ChromaDB-backed vector context when configured.
          2. Otherwise query agent_graph SQLite tables for this agent's node + direct edges,
             keeping only edges that name this project; with none, there is no section.
        Returns a compact string or "" if unavailable.
        Never raises.
        """
        project_id = state.get("core_identity", {}).get("project_id", "")
        phase = state.get("core_identity", {}).get("current_phase", "")
        try:
            from core.runtime_config import get_vector_backend, query_vector_context
            # A read-only assembly does not open a local vector store that does not exist,
            # because opening it creates it.
            backend = get_vector_backend() if self.read_only else None
            unopened = backend and not (backend["host"] or backend["persist_directory"].is_dir())
            vector_ctx = "" if unopened else query_vector_context(project_id, agent_id, phase=phase)
            if vector_ctx:
                return vector_ctx
        except Exception as exc:
            logger.debug("vector-context query failed (non-blocking): %s", exc)

        try:
            from core.db import query_graph_node, query_graph_edges
            node = query_graph_node(agent_id)
            edges = [
                e for e in query_graph_edges(agent_id, limit=500)
                if project_id and project_id in json.dumps(e, default=str)
            ][:5]
            if edges:
                lines = ["## Agent Graph Context"]
                if node:
                    lines.append(f"Node: {node.get('label', agent_id)} (type={node.get('type', '?')})")
                for e in edges:
                    rel = e.get("relation", "?")
                    other = e.get("target") if e.get("source") == agent_id else e.get("source")
                    lines.append(f"  → {rel} → {other}")
                return "\n".join(lines)
        except Exception:
            return ""
        return ""

    def get_state_projection(self, agent_id: str) -> list[str]:
        """Return the list of state paths this agent is authorized to read."""
        canonical_agent_id = normalize_agent_id(agent_id) or agent_id
        return _projection_paths(canonical_agent_id)
