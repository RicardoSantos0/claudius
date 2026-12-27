"""
MAS MCP server (M-d).

Exposes the MAS engine over the Model Context Protocol so ANY MCP client (Claude
Code, Codex, an IDE, ...) can drive governed project state — the surface that makes
"Claude Code as one surface over the package" (d-009 destination) reachable.

Run:  mas-server         (stdio transport)

Tools are thin wrappers over the same engine the CLI uses (SharedStateManager,
OrchestrationLoop, PromptAssembler, manual_loop.apply_ingest), so the MCP surface
and the CLI share one tested code path. `mcp` is an optional dependency
(`pip install 'claudius[server]'` / the `server` extra).
"""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from core.config import get_projects_dir, resolve_project_dir
from core.utils.log_helpers import DB_PATH  # noqa: F401  (tests move this seam)
from core.utils.wire_protocol import encode as wire_encode, decode as wire_decode
from core.engine.metrics_engine import MetricsEngine
from core.engine.training_engine import TrainingEngine, analyze_with_findings
from core.engine.spawn_policy import SpawnPolicyEngine
from core.engine.capability_registry import CapabilityRegistry
from core.engine.intake_checker import IntakeChecker
from core.engine.task_board import TaskBoard
from core.engine.handoff_engine import HandoffEngine
from core.engine.observability import build_slo_report, list_metric_samples
from core.engine.backend_adapters import (
    resolve_relational_backend,
    resolve_vector_backend,
    relational_backend_ready,
    vector_backend_ready,
)

# mcp 2.0 removed mcp.server.fastmcp and renamed FastMCP to MCPServer. Both names are
# accepted so this file stays correct on either release: this repo pins
# mcp>=1.28.1,<2.0.0, and it is synced to the public claudius mirror, which declares a
# floor of mcp>=1.28.1. The API this module uses is identical across the rename:
# .tool() returns the function untouched, so every tool below stays directly callable,
# and .run() still defaults to the stdio transport.
try:
    from mcp.server.mcpserver import MCPServer  # mcp >= 2.0
except ImportError:  # pragma: no cover - exercised only on mcp 1.x
    from mcp.server.fastmcp import FastMCP as MCPServer

mcp = MCPServer("mas-server", instructions=(
    "MAS (Multi-Agent System) engine over MCP. Inspect and drive governed project "
    "state, assemble the next agent prompt, and apply an LLM response from any "
    "provider (the provider-agnostic manual loop)."
))

# --- Loaded-version guard (prop-028, parent observation 27) ----------------
# The server imports some engine modules at start and others lazily, so a core file
# edited on disk while it runs makes a call execute a mixture of old and new code.
# At start it records a content hash of every core/*.py file; each tool call first
# compares the files on disk (a cheap size and mtime check, re-hashing only when that
# differs) and refuses, naming "restart mas-server", when any file was added, removed
# or changed. A restart re-imports from disk and takes a new fingerprint, which clears
# the refusal. A fresh start always matches itself, so it never refuses.

_CORE_DIR = Path(__file__).resolve().parent


def _core_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*.py") if "__pycache__" not in p.parts)


def _core_stat(root: Path) -> tuple:
    stats = [(p, p.stat()) for p in _core_files(root)]
    return tuple((p.relative_to(root).as_posix(), s.st_size, s.st_mtime_ns) for p, s in stats)


def _core_hashes(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in _core_files(root)}


def _take_fingerprint(root: Path) -> dict:
    return {"root": root, "stat": _core_stat(root), "hashes": _core_hashes(root)}


_LOADED = _take_fingerprint(_CORE_DIR)


def core_drift() -> list[str]:
    """Core files whose content on disk differs from what this server loaded at start."""
    root = _LOADED["root"]
    stat = _core_stat(root)
    if stat == _LOADED["stat"]:
        return []
    now, then = _core_hashes(root), _LOADED["hashes"]
    changed = sorted(r for r in now.keys() | then.keys() if now.get(r) != then.get(r))
    if not changed:  # timestamps moved, content did not: stop re-hashing on every call
        _LOADED["stat"] = stat
    return changed


def _refusal(changed: list[str]) -> str:
    shown = ", ".join(changed[:5]) + (f" and {len(changed) - 5} more" if len(changed) > 5 else "")
    return ("Error: the MAS core on disk changed since this server started "
            f"({shown}), so a call could run a mixture of old and new code. "
            "Restart mas-server and retry.")


def _guarded(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        changed = core_drift()
        return _refusal(changed) if changed else fn(*args, **kwargs)
    return wrapper


_register_tool = mcp.tool


def _tool(*args, **kwargs):
    """`mcp.tool()` whose tools refuse while the core on disk differs from the loaded one."""
    register = _register_tool(*args, **kwargs)
    return lambda fn: register(_guarded(fn))


mcp.tool = _tool


def _run_cli(*args: str) -> str:
    """Run a `mas` command in-process and return its output; the twin of that command.

    MCP twins of commands whose logic lives in the command body call this, so the tool
    and the shell run one code path instead of two copies."""
    from click.testing import CliRunner
    from core.cli import main

    result = CliRunner().invoke(main, list(args))
    out = (result.output or "").strip()
    if result.exit_code:
        return f"Error: {out or f'mas {args[0]} exited {result.exit_code}'}"
    return out or "[ok]"


def _sm(project_id: str):
    from core.engine.shared_state_manager import SharedStateManager
    return SharedStateManager(project_id)


def _yaml(obj) -> str:
    import yaml
    return yaml.safe_dump(obj, default_flow_style=False, allow_unicode=True, sort_keys=False)


def _is_pending(h: dict) -> bool:
    acc = h.get("acceptance")
    if isinstance(acc, dict):
        return acc.get("status") == "pending"
    return h.get("acc") == "pending"


@mcp.tool()
def mas_list_projects() -> str:
    """List known MAS project IDs."""
    from core.config import get_projects_dir
    from core.utils.config import iter_project_dirs
    ids = sorted(p.name for p in iter_project_dirs(projects_root=get_projects_dir()))
    return _yaml(ids)


@mcp.tool()
def mas_status(project_id: str) -> str:
    """Status summary for a project: phase, status, mode, owner, pending-handoff count."""
    from core.engine.capability_registry import read_for_status

    st, _ = read_for_status(project_id, lambda pid: _sm(pid).load())
    ci = st.get("core_identity", {})
    wf = st.get("workflow", {})
    pending = [h for h in wf.get("handoff_history", []) if _is_pending(h)]
    from core.engine.lifecycle_guard import (
        cadence_overdue,
        stale_delegations,
        trust_review_due,
    )

    return _yaml({
        "project_id": project_id,
        "phase": ci.get("current_phase"),
        "status": ci.get("status"),
        "mode": wf.get("mode", "standard"),
        "owner": wf.get("current_owner"),
        "completed_phases": wf.get("completed_phases", []),
        "pending_handoffs": len(pending),
        "stale_delegation": stale_delegations(st),
        "cadence_overdue": cadence_overdue(st),
        "trust_review_due": trust_review_due(st),
        "units": TaskBoard(project_id).read_units(),
    })


@mcp.tool()
def mas_state(project_id: str, path: str = "") -> str:
    """Read shared state. Optional dot-path, e.g. 'core_identity.current_phase'."""
    from core.engine import readers

    if not path:
        return _yaml(readers.state(project_id))
    value = readers.state(project_id, [path])[path]
    return f"[not found] {path}" if value is None else _yaml(value)


@mcp.tool()
def mas_state_import(project_id: str = "", all_projects: bool = False,
                     dry_run: bool = False) -> str:
    """Import YAML state into SQL authority (idempotent; online backup first).

    Give a project_id, or all_projects=true for every project with a
    shared_state.yaml. dry_run=true reports without writing. The CLI twin is
    `mas state import --from-yaml`.
    """
    if bool(project_id) == all_projects:
        return "Error: give either project_id or all_projects=true."
    from core.engine.state_import import format_report, import_projects
    from core.engine.store_guard import StoreConflictError

    try:
        report = import_projects(get_projects_dir(), project_id=project_id or None,
                                 dry_run=dry_run)
    except (ValueError, StoreConflictError) as exc:
        return f"Error: {exc}"
    return format_report(report)


@mcp.tool()
def mas_sync(project_id: str = "", dry_run: bool = False) -> str:
    """Repair drift between project state and the queryable stores (idempotent).

    Adds missing canonical events and re-renders hand-edited files from SQL; give a
    project_id for one project, none for all. A project another machine owns is skipped.
    dry_run=true previews. The CLI twin is `mas sync`.
    """
    return _run_cli("sync", *([project_id] if project_id else []),
                    *(["--dry-run"] if dry_run else []))


@mcp.tool()
def mas_project_handover(project_id: str) -> str:
    """Release this machine's ownership of a project and write its handover journal.

    Idempotent. The CLI twin is `mas project handover`. Run on the owner machine,
    then `mas_project_import` on the receiving machine once Syncthing has synced
    the project folder.
    """
    from core.engine.project_handover import HandoverError, OwnerMachineError, format_report, handover
    from core.engine.store_guard import StoreConflictError

    try:
        return format_report(handover(project_id, get_projects_dir()))
    except (ValueError, HandoverError, OwnerMachineError, StoreConflictError) as exc:
        return f"Error: {exc}"


@mcp.tool()
def mas_project_import(project_id: str) -> str:
    """Take ownership of a project from its handover journal (idempotent).

    Inserts the journal's missing events, replaces the state and renders the
    files in one commit. The CLI twin is `mas project import`.
    """
    from core.engine.project_handover import HandoverError, format_report, import_handover
    from core.engine.store_guard import StoreConflictError

    try:
        return format_report(import_handover(project_id, get_projects_dir()))
    except (ValueError, HandoverError, StoreConflictError) as exc:
        return f"Error: {exc}"


@mcp.tool()
def mas_pending(project_id: str, expire_older_than_days: int = 0) -> str:
    """List pending handoffs for a project.

    With expire_older_than_days > 0, first sets status expired (with a reason) on
    pending handoffs at least that old and lists what it expired, as `mas pending
    --expire-older-than` does."""
    expired: list[dict] = []
    if expire_older_than_days > 0:
        from core.engine.handoff_engine import HandoffEngine
        from core.engine.lifecycle_guard import select_expirable_handoffs

        engine, sm = HandoffEngine(), _sm(project_id)
        reason = (f"expired by operator: pending {expire_older_than_days}+ days "
                  f"with no answering handoff")
        for h in select_expirable_handoffs(engine.get_all(sm), expire_older_than_days):
            hid = h.get("handoff_id") or h.get("id")
            if engine.expire(sm, hid, reason):
                expired.append({"handoff_id": hid, "reason": reason})
    from core.engine import readers

    listing = [
        {"handoff_id": h["handoff_id"], "from": h["from_agent"],
         "to": h["to_agent"], "task": h["task_description"]}
        for h in readers.handoffs(project_id, status="pending")
    ]
    return _yaml({"expired": expired, "pending": listing} if expired else listing)


@mcp.tool()
def mas_decisions(project_id: str, filter: str = "") -> str:
    """Return the decision log for a project; filter keeps records containing that text."""
    from core.engine import readers

    return _yaml(readers.decisions(project_id, filter or None))


@mcp.tool()
def mas_dispatches(project_id: str, agent: str = "", since: str = "") -> str:
    """List a project's dispatches (read-only): id, agent, phase, time, route, receipt
    and paired handoffs. The CLI twin is `mas dispatches`."""
    from core.engine import readers

    return _yaml(readers.dispatches(project_id, agent=agent or None, since=since or None))


@mcp.tool()
def mas_events(project_id: str, action_type: str = "", limit: int = 20,
               event_id: str = "") -> str:
    """Recent events (oldest first) with numeric id, action UUID and dispatch id; event_id
    (numeric or UUID) returns that one event. handoff_id and to_agent are null where the
    event carries none. The CLI twins are `mas events` and `mas explain`."""
    from core.cli import handoff_of
    from core.engine import readers

    rows = readers.events(
        project_id, action_type=action_type or None, limit=limit, event_id=event_id or None)
    return _yaml([{**row, **dict(zip(("handoff_id", "to_agent"), handoff_of(row)))}
                  for row in rows])


@mcp.tool()
def mas_query(project_id: str, source: str, fields: list[str] | None = None,
              where: list[dict] | None = None, limit: int = 50, offset: int = 0,
              count_only: bool = False, agent_id: str = "", search: str = "") -> str:
    """Read-only projection and filter over one source, so a large read never floods the context.

    source: state, decisions, handoffs, dispatches, events or memory (memory needs
    search: full-text over the store's indexed events, best match first). fields: dot
    paths to keep, e.g. ["handoff_id", "token_usage.total_tokens"]. where: list of
    {"field": dot path, "op": eq|ne|in|contains|gte|lte, "value": ...}, all must hold
    ("in" takes a list). limit defaults to 50, maximum 500; offset pages. count_only
    returns just the total. agent_id applies that agent's state projection to source
    state. The reply is compact JSON, at most 8,000 characters, with a `truncated`
    notice when rows were dropped. The shell twin is MasReader.query (core/client.py)."""
    from core.engine import readers

    try:
        answer = readers.query(
            project_id, source, fields=fields, where=where, limit=limit, offset=offset,
            count_only=count_only, agent_id=agent_id or None, search=search or None)
    except (ValueError, LookupError) as exc:
        return f"Error: {exc}"
    return json.dumps(answer, default=str, separators=(",", ":"))


@mcp.tool()
def mas_milestones(project_id: str) -> str:
    """Return execution milestones and tasks for a project.

    Prefers the TaskBoard (canonical, matching mas_list_tasks / mas_create_task and
    the evaluator); falls back to the legacy shared_state.execution view only when
    the board is empty. This ends the divergence where mas_milestones showed empty
    while the materialized board was populated. mas_consistency_check flags any
    remaining drift between the two (G3)."""
    from core.engine.task_board import TaskBoard
    board = TaskBoard(project_id)
    milestones = board.list_milestones()
    tasks = board.list_tasks()
    if not milestones and not tasks:
        ex = _sm(project_id).load().get("execution", {}) or {}
        milestones = ex.get("milestones", [])
        tasks = ex.get("tasks", [])
    return _yaml({"milestones": milestones, "tasks": tasks})


@mcp.tool()
def mas_roster(filter_status: str = "") -> str:
    """Capability registry summary: agent_id, trust_tier, status."""
    import yaml
    from core.paths import mas_root
    registry_path = mas_root() / "roster" / "registry_index.yaml"
    if not registry_path.exists():
        return "[error] registry_index.yaml not found"
    with open(registry_path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    agents = data.get("registry", {}).get("agents", [])
    if filter_status:
        agents = [a for a in agents if a.get("status") == filter_status]
    return _yaml([
        {"agent_id": a.get("agent_id"), "trust_tier": a.get("trust_tier"), "status": a.get("status")}
        for a in agents
    ])


@mcp.tool()
def mas_next_agent(project_id: str) -> str:
    """Determine the next agent for the current phase."""
    from core.engine.orchestration_loop import OrchestrationLoop, LoopConfig
    state = _sm(project_id).load()
    loop = OrchestrationLoop(LoopConfig(project_id=project_id))
    return loop._determine_next_agent(state)


@mcp.tool()
def mas_prompt(
    project_id: str, agent_id: str = "", unit: str = "", mentions: list[str] | None = None,
    handoff_id: str = "",
) -> str:
    """Assemble the next agent prompt (or a specific agent's) for manual/MCP execution.

    unit: the delivery unit being worked on; the prompt then lists every recorded decision
    naming the unit, one of its aliases or an id in mentions. A project with units warns,
    in a leading [warn] line, when a delivery agent gets no unit. mentions needs unit.
    handoff_id: the pending handoff to serve, needed when the agent has several."""
    if mentions and not unit:
        return "Error: mentions needs unit (CLI: --mentions needs --unit)"
    from core.engine.orchestration_loop import OrchestrationLoop, LoopConfig
    from core.engine.prompt_assembler import PromptAssembler
    from core.engine.agent_ids import normalize_agent_id
    from core.paths import mas_root
    state = _sm(project_id).load()
    if agent_id:
        aid = normalize_agent_id(agent_id) or agent_id
    else:
        aid = OrchestrationLoop(LoopConfig(project_id=project_id))._determine_next_agent(state)
    agents_dir = mas_root().parent / "agents"
    assembler = PromptAssembler(agents_dir=agents_dir)
    unit_context, warnings = _unit_context(state, aid, unit, mentions)
    from core.engine import prompt_assembler
    from core.engine.handoff_engine import HandoffEngine

    try:
        served = HandoffEngine().serving_handoff(_sm(project_id), aid, handoff_id or None)
    except ValueError as exc:
        return f"Error: {str(exc).replace('--handoff-id', 'handoff_id')}"
    prompt_text = assembler.assemble(
        aid, state, {**(unit_context or {}), prompt_assembler.SERVED_HANDOFF_KEY: served})
    try:
        from core.db import record_prompt_estimate
        record_prompt_estimate(
            project_id,
            aid,
            assembler.last_token_count,
            metadata=assembler.last_prompt_metadata,
            note=f"MCP prompt preview assembled for {aid}",
        )
    except Exception:
        pass
    return "".join(f"[warn] {w}\n" for w in warnings) + prompt_text


def _unit_context(
    state: dict, agent_id: str, unit: str, mentions: list[str] | None
) -> tuple[dict | None, list[str]]:
    """The extra context carrying the unit's rulings, and the warnings for this dispatch."""
    from core.engine import prompt_assembler
    warnings = prompt_assembler.unit_warnings(state, agent_id, unit or None)
    if not unit:
        return None, warnings
    return {prompt_assembler.UNIT_RULINGS_KEY: prompt_assembler.unit_rulings_section(
        state, unit, mentions or ())}, warnings


@mcp.tool()
def mas_prompt_envelope(
    project_id: str,
    agent_id: str = "",
    execution_profile: str = "",
    model_override: str = "",
    provider_override: str = "",
    risk_level: str = "",
    retry_count: int = 0,
    enforcement_capability: str = "",
    surface: str = "generic",
    provider_catalog: str = "",
    available_models: str = "",
    excluded_models: str = "",
    handoff_id: str = "",
    unit: str = "",
    mentions: list[str] | None = None,
    reissue: bool = False,
    preview: bool = False,
) -> str:
    """Return a structured provider-neutral manual execution envelope as YAML.

    The dispatch serves a pending handoff: `handoff_id`, else the oldest pending one
    addressed to the agent. Ingesting against the dispatch completes it. When several
    are pending for the agent, pass `handoff_id`; the reply is an Error naming them.
    unit and mentions add the unit's recorded rulings, as in mas_prompt; the envelope
    carries any warnings under `warnings`. mentions needs unit.
    While a dispatch of this agent and handoff is open in the phase the reply is an
    Error naming it; reissue=True replaces it and its receipt is then refused.
    preview=True returns the same prompt, route, launch arguments and warnings and writes
    nothing: the envelope has kind mas_manual_preview and no dispatch_id, and
    dispatch.open_dispatch says whether a dispatch is open. It excludes reissue."""
    if mentions and not unit:
        return "Error: mentions needs unit (CLI: --mentions needs --unit)"
    if preview and reissue:
        return "Error: preview and reissue exclude each other: a preview replaces no dispatch"
    from core.cli import preview_envelope, preview_state
    from core.engine.agent_ids import normalize_agent_id
    from core.engine.execution_profile_router import (
        ExecutionProfileRouter,
        build_manual_envelope,
    )
    from core.engine.orchestration_loop import LoopConfig, OrchestrationLoop
    from core.engine.prompt_assembler import PromptAssembler
    from core.paths import mas_root

    state = preview_state(project_id) if preview else _sm(project_id).load()
    aid = (
        normalize_agent_id(agent_id) or agent_id
        if agent_id
        else OrchestrationLoop(LoopConfig(project_id=project_id))._determine_next_agent(state)
    )
    phase = state.get("core_identity", {}).get("current_phase", "")
    assembler = PromptAssembler(agents_dir=mas_root().parent / "agents", read_only=preview)
    unit_context, warnings = _unit_context(state, aid, unit, mentions)
    router = ExecutionProfileRouter()
    selection = router.resolve(
        aid,
        phase,
        explicit_profile=execution_profile or None,
        explicit_model=model_override or None,
        explicit_provider=provider_override or None,
        risk_level=(
            risk_level
            or state.get("project_definition", {}).get("risk_classification")
            or None
        ),
        retry_count=max(0, retry_count),
        enforcement_capability=(
            enforcement_capability or router.enforcement_for_surface(surface)
        ),
        surface=surface,
        provider_catalog=provider_catalog or None,
        available_models=(
            [value.strip() for value in available_models.split(",") if value.strip()]
            or None
        ),
        excluded_models=(
            [value.strip() for value in excluded_models.split(",") if value.strip()]
            or None
        ),
    )
    from types import SimpleNamespace
    from core.engine.handoff_engine import HandoffEngine

    try:  # a preview reads the state already loaded: the manager's own load may write
        sm = SimpleNamespace(load=lambda: state) if preview else _sm(project_id)
        served = HandoffEngine().serving_handoff(sm, aid, handoff_id or None)
    except ValueError as exc:
        return f"Error: {str(exc).replace('--handoff-id', 'handoff_id')}"
    from core.engine.dispatch_lookup import (
        open_dispatch_refusal,
        open_dispatches,
        supersede_dispatches,
    )

    open_ids = open_dispatches(project_id, aid, phase, served)
    if open_ids and not reissue and not preview:
        return f"Error: {open_dispatch_refusal(aid, open_ids).replace('--reissue', 'reissue=True')}"
    from core.engine import prompt_assembler
    prompt_text = assembler.assemble(
        aid, state, {**(unit_context or {}), prompt_assembler.SERVED_HANDOFF_KEY: served})
    if not preview:
        router.record_route_selection(
            project_id,
            selection,
            prompt_metadata=assembler.last_prompt_metadata,
            served_handoff_id=served,
        )
        if open_ids:
            supersede_dispatches(project_id, aid, phase, open_ids, selection.dispatch_id)
        try:
            from core.db import record_prompt_estimate
            record_prompt_estimate(
                project_id,
                aid,
                assembler.last_token_count,
                metadata={**assembler.last_prompt_metadata,
                          "dispatch_id": selection.dispatch_id},
                note=f"MCP prompt-envelope preview assembled for {aid}",
            )
        except Exception:
            pass
    envelope = build_manual_envelope(
        project_id,
        aid,
        phase,
        prompt_text,
        selection,
        prompt_metadata=assembler.last_prompt_metadata,
    )
    if warnings:
        envelope["warnings"] = [*envelope.get("warnings", []), *warnings]
    if preview:
        preview_envelope(envelope, bool(open_ids))
    return _yaml(envelope)


@mcp.tool()
def mas_model_catalogs(update: bool = False, name: str = "") -> str:
    """List model catalogs with any age warning, or update them.

    update=True refreshes the catalog `name`, or all of them, from the lists that can be
    read. Setting a date by hand after checking the source page is for a person:
    `mas model-catalogs --update NAME --reviewed`.
    """
    if update:
        from core.engine.catalog_update import update_catalogs

        code, report = update_catalogs(name or None, False)
        return _yaml({"exit_code": code, "report": report.splitlines()})
    if name:
        return "Error: name goes with update=True."
    from core.engine.execution_profile_router import ExecutionProfileRouter
    from core.utils.config import load_config

    catalogs = (load_config().get("llm", {}) or {}).get("provider_catalogs", {}) or {}
    router = ExecutionProfileRouter()
    rows = []
    for name, catalog in sorted(catalogs.items()):
        route = router.resolve(
            "catalog_validator",
            "validation",
            explicit_profile="standard",
            provider_catalog=name,
        )
        rows.append({
            "catalog": name,
            "lifecycle_state": catalog.get("lifecycle_state"),
            "validated_at": catalog.get("validated_at"),
            "provider": route.provider,
            "model": route.model,
            "family": route.family,
            "warnings": route.warnings,
        })
    return _yaml(rows)


@mcp.tool()
def mas_surface_check() -> str:
    """Compare each client surface and tier with the models that client lists (read-only)."""
    from core.engine.surface_check import check_surfaces

    return _yaml(check_surfaces())


@mcp.tool()
def mas_model_canary(catalog_name: str, live: bool = False) -> str:
    """Preview or explicitly run one bounded credentialed provider canary."""
    import os

    from core.engine import agent_runner
    from core.engine.execution_profile_router import ExecutionProfileRouter
    from core.engine.model_canary import run_provider_canary
    from core.utils.config import load_config

    catalogs = (load_config().get("llm", {}) or {}).get("provider_catalogs", {}) or {}
    catalog = catalogs.get(catalog_name)
    if not isinstance(catalog, dict):
        available = ", ".join(sorted(catalogs)) or "<none>"
        return f"[error] unknown provider catalog {catalog_name!r}; available: {available}"

    router = ExecutionProfileRouter()
    route = router.resolve(
        "catalog_validator",
        "validation",
        explicit_profile="standard",
        provider_catalog=catalog_name,
    )
    if not live:
        return _yaml({
            "catalog": catalog_name,
            "provider": route.provider,
            "model": route.model,
            "family": route.family,
            "status": "preview",
        })

    route, route_action_id = router.record_canary_route(catalog_name)
    route_selection = route.to_dict()
    route_selection["route_action_id"] = route_action_id

    def _invoke(**kwargs):
        from core.engine.agent_runner import AgentRunner

        runner = AgentRunner(
            model=str(kwargs["model"]),
            provider=str(kwargs["provider"]),
            route_selection=route_selection,
        )
        if not runner.available:
            raise RuntimeError("provider adapter is unavailable")
        result = runner.run(
            "model_canary",
            str(kwargs["prompt"]),
            project_id="mas-system",
            max_tokens=int(kwargs["max_output_tokens"]),
        )
        if result.get("error"):
            raise RuntimeError("provider canary failed")
        return {
            "reported_provider": result.get("provider"),
            "reported_model": result.get("reported_model"),
        }

    def _audit_sink(event: dict) -> None:
        from core.engine.event_recorder import EventRecorder

        EventRecorder().record_simple(
            project_id="mas-system",
            actor="model_canary",
            action_type="decision_recorded",
            intent="Bounded provider canary completed",
            payload=event,
        )

    return _yaml(run_provider_canary(
        catalog_name,
        catalog,
        credential_lookup=lambda name: os.getenv(name) if name else None,
        invoke=_invoke,
        audit_sink=_audit_sink,
        provider=route.provider,
        model=route.model,
        approved_candidates=route.candidates,
        has_adapter=agent_runner._ADAPTERS.__contains__,
    ))


@mcp.tool()
def mas_route_metrics(provider_catalog: str = "", profile: str = "") -> str:
    """Return privacy-safe aggregate route telemetry for MCP clients."""
    from core.db import aggregate_route_telemetry

    if profile and profile not in {"reasoning", "standard", "economy"}:
        return "[error] profile must be reasoning, standard, or economy"
    return _yaml(aggregate_route_telemetry(
        provider_catalog=provider_catalog or None,
        profile=profile or None,
    ))


@mcp.tool()
def mas_snapshot(project_id: str, phase: str = "") -> str:
    """Save a timestamped snapshot of shared state. Returns the snapshot path."""
    sm = _sm(project_id)
    ph = phase or sm.load().get("core_identity", {}).get("current_phase", "manual")
    return str(sm.snapshot(ph))


@mcp.tool()
def mas_ingest(
    project_id: str,
    response: str,
    agent_id: str = "",
    dispatch_id: str = "",
    reported_provider: str = "",
    reported_model: str = "",
    verification_source: str = "client",
    provider_request_id: str = "",
    input_tokens: int = -1,
    output_tokens: int = -1,
    cached_input_tokens: int = -1,
    cache_creation_input_tokens: int = -1,
    billable_input_tokens: int = -1,
    confirm_large: bool = False,
    note: str = "",
) -> str:
    """Apply an LLM response (from ANY provider) to governed state — the manual loop.

    Parses the wire block, records an accepted handoff, then advances/delegates/etc.
    Returns the structured outcome (phase_before/after, action, handoff_id, ...).
    A prompt count above the configured bound is refused unless it carries a
    cached split (cached_input_tokens) or confirm_large=True with a note.
    """
    from core.engine.manual_loop import apply_ingest
    receipt = None
    if (
        dispatch_id
        or reported_provider
        or reported_model
        or provider_request_id
        or any(
            value >= 0
            for value in (
                input_tokens,
                output_tokens,
                cached_input_tokens,
                cache_creation_input_tokens,
                billable_input_tokens,
            )
        )
    ):
        receipt = {
            "dispatch_id": dispatch_id,
            "reported_provider": reported_provider,
            "reported_model": reported_model,
            "provider_request_id": provider_request_id,
            "input_tokens": input_tokens if input_tokens >= 0 else None,
            "output_tokens": output_tokens if output_tokens >= 0 else None,
            "cached_input_tokens": (
                cached_input_tokens if cached_input_tokens >= 0 else None
            ),
            "cache_creation_input_tokens": (
                cache_creation_input_tokens
                if cache_creation_input_tokens >= 0
                else None
            ),
            "billable_input_tokens": (
                billable_input_tokens if billable_input_tokens >= 0 else None
            ),
            "verification_source": verification_source,
        }
    res = apply_ingest(
        project_id,
        response,
        agent_id or None,
        dispatch_receipt=receipt,
        confirm_large=confirm_large,
        note=note,
    )
    return _yaml(dataclasses.asdict(res))


# ===========================================================================
# FULL GOVERNANCE TOOLSET (harvested from codex-mas, proj-YYYYMMDD-NNN).
#
# The tools above are claude-config's read + provider-agnostic manual loop
# (mas_prompt / mas_ingest). The tools below expose the rest of the governed
# lifecycle — state writes, handoffs, intake, capability/HR, planning,
# evaluation, training, spawn, wire, knowledge, observability — so every MCP
# surface (Codex / Gemini / local / Claude Code) reaches the same engine the
# CLI does. Re-pathed to claude-config's layout; the codex-specific fatal-error
# "incidents" subsystem and the auto/guidance OrchestrationLoop tools were left
# out (they depend on schema/APIs claude-config deliberately does not have, and
# are already covered by mas_next_agent / mas_prompt / `mas run`).
# ===========================================================================


_metrics_engine = MetricsEngine()
_training_engine = TrainingEngine()
_spawn_policy_engine = SpawnPolicyEngine()
_intake_checker = IntakeChecker()
_handoff_engine = HandoffEngine()
mcp_registry = CapabilityRegistry()

_get_sm = _sm  # codex tool bodies use _get_sm

_MAX_SLUG_LEN = 40
_FULL_ID_RE = re.compile(r"^proj-\d{8}-\d{3}-.+$")


def _slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower().strip()).strip("-")
    return s[:_MAX_SLUG_LEN]


def _next_sequence(projects_dir, date_str: str) -> int:
    prefix = f"proj-{date_str}-"
    max_seq = 0
    if projects_dir.exists():
        for d in projects_dir.iterdir():
            if d.is_dir() and d.name.startswith(prefix):
                parts = d.name.split("-", 3)
                if len(parts) >= 3:
                    try:
                        max_seq = max(max_seq, int(parts[2]))
                    except ValueError:
                        pass
    return max_seq + 1


def _generate_project_id(slug: str) -> str:
    date_str = datetime.now(timezone.utc).strftime("%Y%m%d")
    return f"proj-{date_str}-{_next_sequence(get_projects_dir(), date_str):03d}-{slug}"


# --- Evaluation (Evaluator) ------------------------------------------------

@mcp.tool()
def mas_score_project(project_id: str, shared_state_json: str, task_board_json: str) -> str:
    """Compute all project-level metrics. Returns YAML list of MetricResult."""
    import yaml
    try:
        shared_state = json.loads(shared_state_json)
        task_board_data = json.loads(task_board_json)
    except Exception as e:
        return f"Error: Invalid input JSON: {e}"
    results = _metrics_engine.evaluate_project(
        project_id, shared_state, resolve_project_dir(project_id), task_board_data)
    return yaml.dump([r.__dict__ for r in results], default_flow_style=False, allow_unicode=True)


@mcp.tool()
def mas_score_agent(project_id: str, agent_id: str, shared_state_json: str, task_board_json: str) -> str:
    """Compute all agent-level metrics for one agent. Returns YAML AgentEvaluation."""
    import yaml
    try:
        shared_state = json.loads(shared_state_json)
        task_board_data = json.loads(task_board_json)
    except Exception as e:
        return f"Error: Invalid input JSON: {e}"
    result = _metrics_engine.evaluate_agent(
        agent_id, shared_state, task_board_data, apply_floor=True,
        project_dir=resolve_project_dir(project_id))
    return yaml.dump(result.to_dict(), default_flow_style=False, allow_unicode=True)


@mcp.tool()
def mas_eval_report(project_id: str, shared_state_json: str, task_board_json: str, agents_json: str) -> str:
    """Produce a full EvaluationReport for a project. Returns YAML EvaluationReport."""
    import yaml
    try:
        shared_state = json.loads(shared_state_json)
        task_board_data = json.loads(task_board_json)
        agents_to_evaluate = json.loads(agents_json)
    except Exception as e:
        return f"Error: Invalid input JSON: {e}"
    report = _metrics_engine.produce_report(
        project_id, shared_state, resolve_project_dir(project_id), task_board_data, agents_to_evaluate)
    return yaml.dump(report.to_dict(), default_flow_style=False, allow_unicode=True)


# --- Training (Trainer) ----------------------------------------------------

@mcp.tool()
def mas_analyze_training(project_id: str, report_json: str) -> str:
    """Produce training proposals from a single evaluation report. Returns YAML list of TrainingProposal."""
    import yaml
    try:
        report_data = json.loads(report_json)
    except Exception as e:
        return f"Error: Invalid report_json: {e}"
    proposals, notes = analyze_with_findings(
        _training_engine, report_data, project_id,
        resolve_project_dir(project_id), get_projects_dir())
    head = "".join(f"# note: {n}\n" for n in notes)
    return head + yaml.dump([p.__dict__ for p in proposals], default_flow_style=False, allow_unicode=True)


@mcp.tool()
def mas_training_brief(project_id: str, proposals_json: str) -> str:
    """Write training brief to disk for a project. Returns path."""
    try:
        proposals = [type('TP', (), p)() for p in json.loads(proposals_json)]
    except Exception as e:
        return f"Error: Invalid proposals_json: {e}"
    path = _training_engine.produce_training_brief(project_id, proposals, resolve_project_dir(project_id))
    return str(path)


@mcp.tool()
def mas_training_backlog() -> str:
    """Return the current training backlog as YAML."""
    import yaml
    return yaml.dump(_training_engine.load_backlog(), default_flow_style=False, allow_unicode=True)


# --- Spawn policy (Spawner) ------------------------------------------------

@mcp.tool()
def mas_spawn_validate(project_id: str, request_json: str, registry_json: str, gap_cert_json: str = "") -> str:
    """Validate a spawn request against policy. Returns YAML ValidationResult."""
    import yaml
    try:
        request = json.loads(request_json)
        registry = json.loads(registry_json)
        gap_cert = json.loads(gap_cert_json) if gap_cert_json else None
    except Exception as e:
        return f"Error: Invalid input JSON: {e}"
    result = _spawn_policy_engine.validate(request, registry, resolve_project_dir(project_id), gap_cert)
    return yaml.dump(result.__dict__, default_flow_style=False, allow_unicode=True)


# --- Task board / planning (Project Manager) -------------------------------

@mcp.tool()
def mas_create_milestone(project_id: str, milestone_json: str) -> str:
    """Create a milestone. milestone_json is a JSON dict. Required: name,
    completion_criteria. Optional: milestone_id, description, task_ids.
    Returns the new milestone_id, or the validator's message when a field is missing."""
    try:
        milestone_data = json.loads(milestone_json)
    except Exception as e:
        return f"Error: Invalid milestone_json: {e}"
    try:
        return f"[ok] Created milestone: {TaskBoard(project_id).create_milestone(milestone_data)}"
    except ValueError as e:
        return f"Error: {e}"


@mcp.tool()
def mas_create_task(project_id: str, task_json: str) -> str:
    """Add a task to the board. task_json is a JSON dict. Required: description,
    milestone. Optional: task_id, required_inputs, expected_outputs, dependencies,
    assigned_to, estimated_effort. Returns the new task_id, or the validator's message
    when a field is missing or invalid."""
    try:
        task_data = json.loads(task_json)
    except Exception as e:
        return f"Error: Invalid task_json: {e}"
    try:
        return f"[ok] Created task: {TaskBoard(project_id).create_task(task_data)}"
    except ValueError as e:
        return f"Error: {e}"


@mcp.tool()
def mas_update_status(project_id: str, task_id: str, status: str, notes: str = "",
                      blocker_description: str = "", actual_effort: str = "",
                      decision_id: str = "") -> str:
    """Update a task's status. Returns '[ok]' if updated, error otherwise.

    Starting a task of a later delivery unit before the template unit is approved is
    refused unless decision_id records the exception."""
    try:
        found = TaskBoard(project_id).update_status(
            task_id, status, notes=notes or None,
            blocker_description=blocker_description or None, actual_effort=actual_effort or None,
            decision_id=decision_id or None)
    except Exception as e:
        return f"Error: {e}"
    return f"[ok] Status updated for {task_id}" if found else f"[error] Task not found: {task_id}"


@mcp.tool()
def mas_create_unit(project_id: str, unit_json: str) -> str:
    """Add a delivery unit (week, chapter, release) at stage authoring.
    unit_json: {"unit_id": ..., "title": ..., "aliases": [...], "template": true|false}. At most one
    template. aliases are other names the unit goes by in decisions (mas_prompt unit= matches them)."""
    try:
        return f"[ok] Created unit: {TaskBoard(project_id).create_unit(json.loads(unit_json))}"
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
def mas_set_unit_stage(project_id: str, unit_id: str, stage: str, decision_id: str) -> str:
    """Move a delivery unit to a stage (authoring, reliability_review, instructor_review,
    approved, released), recording the decision id of the change."""
    try:
        TaskBoard(project_id).set_unit_stage(unit_id, stage, decision_id)
    except Exception as e:
        return f"Error: {e}"
    return f"[ok] {unit_id} -> {stage} ({decision_id})"


@mcp.tool()
def mas_add_finding(project_id: str, unit_id: str, finding_id: str, file: str, text: str) -> str:
    """Open a finding on a delivery unit: an id, the file it concerns and one line. Shell twin:
    `python -m core.engine.task_board add-finding`. mas_release_check refuses while one is open."""
    try:
        TaskBoard(project_id).add_finding(unit_id, finding_id, file, text)
    except Exception as e:
        return f"Error: {e}"
    return f"[ok] {unit_id}: finding {finding_id} open"


@mcp.tool()
def mas_close_finding(project_id: str, unit_id: str, finding_id: str, decision_id: str) -> str:
    """Close an open finding of a delivery unit, recording the decision id of the closure."""
    try:
        TaskBoard(project_id).close_finding(unit_id, finding_id, decision_id)
    except Exception as e:
        return f"Error: {e}"
    return f"[ok] {unit_id}: finding {finding_id} closed ({decision_id})"


@mcp.tool()
def mas_set_reviewed_commit(project_id: str, unit_id: str, sha: str) -> str:
    """Record the commit a unit's review covered (7 to 64 hex characters)."""
    try:
        TaskBoard(project_id).set_reviewed_commit(unit_id, sha)
    except Exception as e:
        return f"Error: {e}"
    return f"[ok] {unit_id}: reviewed commit {sha.strip().lower()}"


@mcp.tool()
def mas_list_tasks(project_id: str, status: str = "", milestone: str = "", assigned_to: str = "") -> str:
    """List tasks, optionally filtered by status, milestone, or assignee. Returns YAML list."""
    import yaml
    tasks = TaskBoard(project_id).list_tasks(
        status=status or None, milestone=milestone or None, assigned_to=assigned_to or None)
    return yaml.dump(tasks, default_flow_style=False, allow_unicode=True)


@mcp.tool()
def mas_show_task(project_id: str, task_id: str) -> str:
    """Show a task in detail as YAML."""
    import yaml
    task = TaskBoard(project_id).get_task(task_id)
    if not task:
        return f"[error] Task not found: {task_id}"
    return yaml.dump(task, default_flow_style=False, allow_unicode=True)


@mcp.tool()
def mas_blocked_tasks(project_id: str) -> str:
    """Show all blocked tasks as YAML."""
    import yaml
    return yaml.dump(TaskBoard(project_id).get_blocked(), default_flow_style=False, allow_unicode=True)


@mcp.tool()
def mas_milestone_status(project_id: str, milestone_id: str) -> str:
    """Show milestone completion status as YAML."""
    import yaml
    return yaml.dump(TaskBoard(project_id).get_milestone_status(milestone_id),
                     default_flow_style=False, allow_unicode=True)


@mcp.tool()
def mas_progress_report(project_id: str, milestone_id: str = "") -> str:
    """Generate a progress report. If milestone_id is given, scope to that milestone. Returns YAML."""
    import yaml
    report = TaskBoard(project_id).produce_progress_report(milestone_id=milestone_id or None)
    return yaml.dump(report, default_flow_style=False, allow_unicode=True)


@mcp.tool()
def mas_deps(project_id: str, task_id: str) -> str:
    """Show full dependency chain for a task as YAML."""
    import yaml
    try:
        deps = TaskBoard(project_id).get_dependency_chain(task_id)
    except Exception as e:
        return f"Error: {e}"
    return yaml.dump(deps, default_flow_style=False, allow_unicode=True)


@mcp.tool()
def mas_plan(project_id: str, product_plan_path: str) -> str:
    """Compile and write the execution plan. Returns YAML plan."""
    import yaml
    return yaml.dump(TaskBoard(project_id).produce_execution_plan(product_plan_path),
                     default_flow_style=False, allow_unicode=True)


# --- Capability registry (HR) ----------------------------------------------

@mcp.tool()
def mas_capability_search(tags: str, min_score: float = 0.0) -> str:
    """Search for agents by capability tags (comma-separated). Returns YAML list of matches."""
    import yaml
    tag_list = [t.strip() for t in tags.split(",") if t.strip()]
    results = [r for r in mcp_registry.search(tag_list) if r.score >= min_score]
    return yaml.dump([{
        "agent_id": r.agent_id, "name": r.name, "trust_tier": r.trust_tier,
        "status": r.status, "capabilities": r.capabilities, "score": r.score,
        "match_type": r.match_type, "recommendation": r.recommendation,
    } for r in results], default_flow_style=False, allow_unicode=True)


@mcp.tool()
def mas_capability_gap_cert(project_id: str, requested_by: str, need: str, tags: str, save: bool = True) -> str:
    """Produce a Capability Gap Certificate. Returns YAML certificate and saves to disk if save=True."""
    import yaml
    tag_list = [t.strip() for t in tags.split(",") if t.strip()]
    cert = mcp_registry.produce_gap_certificate(need, tag_list, project_id, requested_by)
    out = yaml.dump(cert.to_dict(), default_flow_style=False, allow_unicode=True)
    if save:
        return f"{out}\n[ok] Certificate saved: {mcp_registry.save_gap_certificate(cert, project_id)}"
    return out


@mcp.tool()
def mas_capability_register(entry_json: str, authorized_by: str = "master_orchestrator") -> str:
    """Register a new agent entry in the capability registry. entry_json is a JSON dict.
    Required: agent_id, name, version, trust_tier, status, capabilities. A missing
    field returns the validator's message."""
    try:
        entry = json.loads(entry_json)
    except Exception as e:
        return f"Error: Invalid entry_json: {e}"
    try:
        mcp_registry.register_agent(entry, authorized_by=authorized_by)
    except ValueError as e:
        return f"Error: {e}"
    return f"[ok] Registered: {entry.get('agent_id','?')}"


@mcp.tool()
def mas_capability_retire(agent_id: str, reason: str, authorized_by: str = "master_orchestrator") -> str:
    """Retire an agent in the capability registry."""
    found = mcp_registry.retire_agent(agent_id, reason, authorized_by=authorized_by)
    return f"[ok] Retired: {agent_id}" if found else f"[error] Agent not found: {agent_id}"


@mcp.tool()
def mas_capability_show(agent_id: str) -> str:
    """Show a specific agent's registry entry as YAML."""
    import yaml
    agent = mcp_registry.get_agent(agent_id)
    if agent is None:
        return f"[error] Agent not found: {agent_id}"
    return yaml.dump(agent, default_flow_style=False, allow_unicode=True)


# --- Intake (Inquirer) -----------------------------------------------------

@mcp.tool()
def mas_intake_analyze(spec_json: str) -> str:
    """Analyze a project specification for completeness and readiness. Returns YAML."""
    import yaml
    try:
        spec = json.loads(spec_json)
    except Exception as e:
        return f"Error: Invalid spec_json: {e}"
    r = _intake_checker.analyze(spec)
    return yaml.dump({
        "complete": r.complete, "score": r.score, "ready_for_handoff": r.ready_for_handoff,
        "required_present": r.required_present, "required_missing": r.required_missing,
        "recommended_present": r.recommended_present, "recommended_missing": r.recommended_missing,
        "ambiguous": r.ambiguous,
        "artifact_fields_missing": r.artifact_fields_missing,
    }, default_flow_style=False, allow_unicode=True)


@mcp.tool()
def mas_intake_questions(spec_json: str, round_number: int = 1, max_questions: int = 7) -> str:
    """Generate clarification questions for a spec. Returns YAML list of questions."""
    import yaml
    try:
        spec = json.loads(spec_json)
    except Exception as e:
        return f"Error: Invalid spec_json: {e}"
    result = _intake_checker.analyze(spec)
    questions = _intake_checker.generate_questions(result, round_number, max_questions)
    return yaml.dump(questions, default_flow_style=False, allow_unicode=True)


@mcp.tool()
def mas_intake_record_qa(project_id: str, round_number: int, qa_json: str) -> str:
    """Record a Q&A round for intake clarification. qa_json is a JSON array of Q&A dicts."""
    try:
        qa_entries = json.loads(qa_json)
    except Exception as e:
        return f"Error: Invalid qa_json: {e}"
    return f"OK {_intake_checker.record_qa(project_id, round_number, qa_entries)}"


@mcp.tool()
def mas_intake_write_spec(project_id: str, spec_json: str) -> str:
    """Write the clarified specification to disk and return the path, score and readiness."""
    try:
        spec = json.loads(spec_json)
    except Exception as e:
        return f"Error: Invalid spec_json: {e}"
    result = _intake_checker.analyze(spec)
    path = _intake_checker.write_spec(project_id, spec, result)
    return f"OK {path} score={result.score:.4f} ready={result.ready_for_handoff}"


# --- Project init + backend status -----------------------------------------

@mcp.tool()
def mas_init(name_or_id: str, request_id: str = "", mode: str = "standard") -> str:
    """Initialize a new MAS project. Provide a slug (e.g. 'website-redesign')
    or a full project ID. Returns the created project ID and path."""
    if _FULL_ID_RE.match(name_or_id):
        project_id = name_or_id
    else:
        slug = _slugify(name_or_id)
        if not slug:
            return "Error: Invalid slug — must contain at least one alphanumeric character."
        project_id = _generate_project_id(slug)

    if not request_id:
        request_id = f"req-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"
    mode = mode.lower() if isinstance(mode, str) else "standard"
    if mode not in {"standard", "lite"}:
        mode = "standard"

    sm = _get_sm(project_id)
    if sm.project_dir.exists():
        return f"Project '{project_id}' already exists at {sm.project_dir}"
    sm.initialize(request_id=request_id, mode=mode)
    from core.utils.config import load_config
    if load_config().get("storage", {}).get("new_projects_sql_authority"):
        sm.adopt_sql_authority()
    return (f"Project initialized.\n  Project ID : {project_id}\n"
            f"  State file : {sm.state_path}\n  Request ID : {request_id}\n  Mode       : {mode}")


@mcp.tool()
def mas_backend_status() -> str:
    """Show configured relational/vector backend targets and readiness (sqlite default)."""
    rel = resolve_relational_backend()
    vec = resolve_vector_backend()
    rel_ok, rel_msg = relational_backend_ready()
    vec_ok, vec_msg = vector_backend_ready()
    return (
        "Backend status\n"
        f"  relational.provider : {rel.provider}\n"
        f"  relational.url      : {rel.url}\n"
        f"  relational.ready    : {rel_ok} ({rel_msg})\n"
        f"  vector.provider     : {vec.provider}\n"
        f"  vector.enabled      : {vec.enabled}\n"
        f"  vector.sqlite_url   : {vec.sqlite_url}\n"
        f"  vector.chroma_dir   : {vec.chroma_persist_directory}\n"
        f"  vector.collection   : {vec.chroma_collection}\n"
        f"  vector.ready        : {vec_ok} ({vec_msg})"
    )


# --- State management ------------------------------------------------------

@mcp.tool()
def mas_state_read(project_id: str, path: str) -> str:
    """Read a value from shared state by dot-notation path,
    e.g. mas_state_read('proj-001', 'core_identity.current_phase')."""
    sm = _get_sm(project_id)
    if not sm.exists():
        return f"Error: Project '{project_id}' not found."
    value = sm.read(path)
    if isinstance(value, (dict, list)):
        return _yaml(value)
    return str(value) if value is not None else "(null)"


@mcp.tool()
def mas_state_write(project_id: str, agent_id: str, section: str, field: str, value: str) -> str:
    """Write a value to a shared state field (access control enforced).
    value is a JSON-encoded string for complex types, or a plain string for scalars."""
    sm = _get_sm(project_id)
    if not sm.exists():
        return f"Error: Project '{project_id}' not found."
    try:
        parsed_value = json.loads(value)
    except (json.JSONDecodeError, TypeError):
        parsed_value = value
    result = sm.write(agent_id, section, field, parsed_value)
    return f"OK: {section}.{field} updated." if result else f"DENIED: {getattr(result, 'reason', 'denied')}"


@mcp.tool()
def mas_state_append(project_id: str, agent_id: str, section: str, field: str, item: str) -> str:
    """Append an item to an append-only list field. The item is JSON-encoded."""
    sm = _get_sm(project_id)
    if not sm.exists():
        return f"Error: Project '{project_id}' not found."
    try:
        parsed_item = json.loads(item)
    except (json.JSONDecodeError, TypeError):
        parsed_item = item
    result = sm.append(agent_id, section, field, parsed_item)
    return f"OK: item appended to {section}.{field}." if result else f"DENIED: {getattr(result, 'reason', 'denied')}"


@mcp.tool()
def mas_decide(
    project_id: str,
    value: str,
    rationale: str,
    alternatives_considered: list[str] | None = None,
    related_to: list[str] | None = None,
    decision_id: str = "",
    source: str = "",
    unit: str = "",
    supersedes_acceptance: list[str] | None = None,
    criteria_unchanged: bool = False,
) -> str:
    """Record a decision in shared state and decisions/decision_log.yaml together.

    The documented way to record a decision (parity with `mas decide`). The id is
    minted from the higher of both stores unless given. `source` is required:
    instructor, master_orchestrator, user_authorized_bypass or measurement.
    `supersedes_acceptance` entries are "<id>" or "<id>:<remainder still owed>"; a
    task in related_to that cites open criteria needs those or criteria_unchanged.
    Returns the id, plus a warning when alternatives_considered or related_to is missing."""
    sm = _get_sm(project_id)
    if not sm.exists():
        return f"Error: Project '{project_id}' not found."
    entry, result = sm.record_decision(
        value, rationale, alternatives_considered or [], related_to or [],
        decision_id=decision_id or None, source=source or None, unit=unit or None,
        supersedes_acceptance=supersedes_acceptance, criteria_unchanged=criteria_unchanged,
        require_source=True,
    )
    if not result:
        return f"DENIED: {result.reason}" + (f". {result.guidance}" if result.guidance else "")
    note = f" Warning: {result.guidance}" if result.guidance else ""
    return f"OK: decision {entry['decision_id']} recorded in both stores.{note}"


@mcp.tool()
def mas_check_dispatch(agent_type: str, prompt: str = "", cwd: str = "", surface: str = "mcp") -> str:
    """Decide whether launching a roster agent carries an engine dispatch (parity with `mas check-dispatch`).

    Returns JSON with verdict (allow | block | override), reason, project_id, agent_id and, on a
    block, the `mas prompt` command to run. A surface with no pre-launch hook calls this before
    launching a roster agent. MAS_BYPASS_DECISION is read from the server environment."""
    import json
    import os

    from core.engine.dispatch_guard import check_dispatch

    decision = check_dispatch(agent_type, prompt, cwd or os.getcwd(), os.environ, surface=surface)
    return json.dumps(dataclasses.asdict(decision))


@mcp.tool()
def mas_state_approve(project_id: str, agent_id: str, section: str, field: str) -> str:
    """Approve (lock) a field so it becomes immutable. Only master_orchestrator can do this."""
    sm = _get_sm(project_id)
    if not sm.exists():
        return f"Error: Project '{project_id}' not found."
    result = sm.approve(agent_id, section, field)
    return f"OK: {section}.{field} approved and locked." if result else f"DENIED: {getattr(result, 'reason', 'denied')}"


@mcp.tool()
def mas_state_snapshot(project_id: str, phase: str) -> str:
    """Save a timestamped snapshot of the current shared state for a phase boundary."""
    sm = _get_sm(project_id)
    if not sm.exists():
        return f"Error: Project '{project_id}' not found."
    return f"Snapshot saved: {sm.snapshot(phase)}"


@mcp.tool()
def mas_state_show(project_id: str) -> str:
    """Show the full shared state for a project as YAML."""
    sm = _get_sm(project_id)
    if not sm.exists():
        return f"Error: Project '{project_id}' not found."
    return _yaml(sm.load())


# --- Knowledge retrieval (authoritative DB index) --------------------------

def _knowledge_query(sql: str, params: tuple):
    from core.utils.log_helpers import connect_readonly
    from core.utils.registry_seed import default_db_path

    try:
        with connect_readonly(default_db_path()) as conn:
            return conn.execute(sql, params).fetchall()
    except Exception:
        return None


@mcp.tool()
def mas_search_knowledge(query: str, category: str = "", codebase: str = "") -> str:
    """Search indexed repository knowledge (policies/foundation/domains/roster/code) by keyword.
    The knowledge_index is the authoritative reference; populate it with sync_all_knowledge."""
    import yaml
    sql = "SELECT codebase, path_id, category, metadata FROM knowledge_index WHERE (content LIKE ? OR path_id LIKE ?)"
    params = [f"%{query}%", f"%{query}%"]
    if category:
        sql += " AND category = ?"
        params.append(category)
    if codebase:
        sql += " AND codebase = ?"
        params.append(codebase)
    rows = _knowledge_query(sql, tuple(params))
    if rows is None:
        return "No knowledge index found. Run sync_all_knowledge first."
    results = [{"codebase": r[0], "path_id": r[1], "category": r[2],
                "metadata": json.loads(r[3] or "{}")} for r in rows]
    if not results:
        return f"No knowledge results found for query: {query}"
    return yaml.dump(results, default_flow_style=False, allow_unicode=True)


@mcp.tool()
def mas_read_knowledge(path_id: str, codebase: str = "") -> str:
    """Read the full content of an indexed knowledge document (e.g. 'mas/policies/governance_policy.yaml')."""
    sql = "SELECT codebase, content FROM knowledge_index WHERE path_id = ?"
    params = [path_id]
    if codebase:
        sql += " AND codebase = ?"
        params.append(codebase)
    rows = _knowledge_query(sql, tuple(params))
    if not rows:
        return f"Error: Knowledge document '{path_id}' not found in DB index."
    if len(rows) > 1 and not codebase:
        return ("Error: Multiple documents matched this path_id across codebases. "
                f"Provide codebase. Matches: {', '.join(r[0] for r in rows)}")
    return rows[0][1]


@mcp.tool()
def mas_list_codebases() -> str:
    """List distinct codebase identifiers available in the knowledge_index."""
    import yaml
    rows = _knowledge_query(
        "SELECT codebase, COUNT(*) FROM knowledge_index GROUP BY codebase ORDER BY COUNT(*) DESC", ())
    if not rows:
        return "No codebases found in knowledge index. Run sync_all_knowledge first."
    return yaml.dump([{"codebase": r[0], "row_count": r[1]} for r in rows],
                     default_flow_style=False, allow_unicode=True)


# --- Handoffs --------------------------------------------------------------

@mcp.tool()
def mas_handoff_create(project_id: str, from_agent: str, to_agent: str, phase: str,
                       task_description: str, payload_json: str,
                       authorized_by: str = "master_orchestrator") -> str:
    """Create a formal agent-to-agent handoff. payload_json is a JSON object with keys:
    summary, artifacts_produced, decisions_made, open_questions,
    constraints_for_next, shared_state_fields_modified."""
    sm = _get_sm(project_id)
    if not sm.exists():
        return f"Error: Project '{project_id}' not found."
    try:
        payload = json.loads(payload_json)
    except json.JSONDecodeError as e:
        return f"Error: Invalid payload JSON: {e}"
    handoff = _handoff_engine.create(
        sm, from_agent=from_agent, to_agent=to_agent, phase=phase,
        task_description=task_description, payload=payload, authorized_by=authorized_by)
    return (f"Handoff created.\n  ID       : {handoff['handoff_id']}\n  From     : {from_agent}\n"
            f"  To       : {to_agent}\n  Phase    : {phase}\n  Task     : {task_description}\n  Status   : pending")


@mcp.tool()
def mas_handoff_accept(project_id: str, handoff_id: str, follow_up_questions: str = "") -> str:
    """Accept a pending handoff. Optionally provide follow-up questions as a JSON array."""
    sm = _get_sm(project_id)
    if not sm.exists():
        return f"Error: Project '{project_id}' not found."
    questions = None
    if follow_up_questions:
        try:
            questions = json.loads(follow_up_questions)
        except json.JSONDecodeError:
            return "Error: Invalid follow_up_questions JSON."
    ok = _handoff_engine.accept(sm, handoff_id, follow_up_questions=questions)
    return f"Handoff {handoff_id} accepted." if ok else f"Error: Handoff {handoff_id} not found or already resolved."


@mcp.tool()
def mas_handoff_reject(project_id: str, handoff_id: str, reason: str) -> str:
    """Reject a pending handoff with a reason."""
    sm = _get_sm(project_id)
    if not sm.exists():
        return f"Error: Project '{project_id}' not found."
    ok = _handoff_engine.reject(sm, handoff_id, reason)
    return f"Handoff {handoff_id} rejected: {reason}" if ok else f"Error: Handoff {handoff_id} not found or already resolved."


@mcp.tool()
def mas_handoff_pending(project_id: str, to_agent: str = "") -> str:
    """List all pending handoffs for a project, optionally filtered by recipient agent."""
    sm = _get_sm(project_id)
    if not sm.exists():
        return f"Error: Project '{project_id}' not found."
    pending = _handoff_engine.get_pending(sm, to_agent=to_agent or None)
    if not pending:
        return "No pending handoffs."
    lines = [f"Pending handoffs ({len(pending)}):"]
    for h in pending:
        lines.append(f"  [{h['handoff_id']}] {h['from_agent']} → {h['to_agent']}: {h.get('task_description', '')}")
    return "\n".join(lines)


@mcp.tool()
def mas_handoff_complete(project_id: str, handoff_id: str, reason: str,
                         by_handoff: str = "", decision: str = "") -> str:
    """Complete a pending handoff with a link and a reason: give by_handoff (the handoff
    that answered it) or decision (the decision that disposes of it), not both. Never
    touches an accepted or completed handoff. CLI twin: `mas handoff-complete`."""
    sm = _get_sm(project_id)
    if not sm.exists():
        return f"Error: Project '{project_id}' not found."
    from core.engine.close_preflight import complete_handoff
    try:
        return complete_handoff(sm, handoff_id, reason, by_handoff, decision)
    except ValueError as exc:
        return f"Error: {exc}"


@mcp.tool()
def mas_approve_plan(project_id: str, decision_id: str) -> str:
    """Mark the execution plan approved, citing the approving decision (it must be in the decision
    log). Keeps every other byte of the plan file. Standard mode enters execution only on a plan
    approved this way. CLI twin: `mas approve-plan`."""
    sm = _get_sm(project_id)
    if not sm.exists():
        return f"Error: Project '{project_id}' not found."
    from core.engine.lifecycle_guard import approve_plan, decision_ids_in
    try:
        path = approve_plan(sm.project_dir, decision_id, decision_ids_in(sm.load(), sm.project_dir))
    except ValueError as exc:
        return f"Error: {exc}"
    return f"[ok] {path} approved by {decision_id}"


@mcp.tool()
def mas_release_check(project_id: str, unit_id: str, commit: str, decision_id: str = "") -> str:
    """Read-only: say whether a unit may be released, listing every reason it may not (not on the
    board, stage short of approved, an open finding no decision accepts, another commit than the
    reviewed one). decision_id must name each open finding it accepts. CLI twin: `mas release-check`."""
    sm = _get_sm(project_id)
    if not sm.exists():
        return f"Error: Project '{project_id}' not found."
    from core.engine.task_board import release_check
    reasons = release_check(project_id, unit_id, commit, decision_id or None,
                            projects_root=sm.projects_root)
    if reasons:
        return "\n".join(f"[refused] {r}" for r in reasons)
    return f"[ok] unit {unit_id} may be released at {commit}"


@mcp.tool()
def mas_close_preflight(project_id: str) -> str:
    """Read-only: list what blocks `mas close` (pending handoffs, open questions older than
    30 days, released units without an approvals row, memory_routing.yaml, repair debt,
    acceptance criteria that are missing or neither superseded nor met with evidence,
    missing intake fields of a project still in intake).
    CLI twin: `mas close --preflight-only`."""
    from pathlib import Path
    from core.engine.close_preflight import run_preflight
    sm = _get_sm(project_id)
    if not sm.exists():
        return f"Error: Project '{project_id}' not found."
    from core.engine.intake_checker import close_findings
    state = sm.load()
    findings = run_preflight(project_id, state, sm.project_dir, Path(get_projects_dir()))
    findings += close_findings(state, sm.project_dir)
    if not findings:
        return "Preflight clear."
    return "\n".join(f"[{'blocks' if f.blocking else 'warn'}] {f.condition}: {f.detail}. {f.hint}"
                     for f in findings)


@mcp.tool()
def mas_flag_evidence(project_id: str, agent_id: str = "master_orchestrator") -> str:
    """Read-only: the five checks that withdraw or keep an agent probation flag (approvals
    complete, pending handoffs answered or fresh, dispatch_guard.log clean, releases covered
    by a self-dispatch, no wrong-path writes). CLI twin: `mas flag-evidence`."""
    from core.engine import readers
    from core.engine.flag_evidence import format_checks, run_flag_evidence
    sm = _get_sm(project_id)
    if not sm.exists():
        return f"Error: Project '{project_id}' not found."
    return format_checks(run_flag_evidence(readers.state(project_id), sm.project_dir, agent_id))


# --- CLI twins (prop-028): one code path with the shell command -------------

@mcp.tool()
def mas_log_tokens(project_id: str, agent_id: str = "master_orchestrator",
                   prompt_tokens: int = 0, completion_tokens: int = 0,
                   cached_input_tokens: int = 0, cache_write_tokens: int = 0,
                   billable_input_tokens: int = 0, dispatch_id: str = "",
                   note: str = "") -> str:
    """Record manual-mode token usage for a project (give prompt_tokens or
    completion_tokens). dispatch_id is a full id or its first 8 characters, as in
    `mas dispatches`. The CLI twin is `mas log-tokens`."""
    args = ["log-tokens", project_id, "--agent", agent_id,
            "--prompt", str(prompt_tokens), "--completion", str(completion_tokens),
            "--cached-input", str(cached_input_tokens), "--cache-write", str(cache_write_tokens),
            "--billable-input", str(billable_input_tokens), "--note", note]
    return _run_cli(*args, *(["--dispatch-id", dispatch_id] if dispatch_id else []))


@mcp.tool()
def mas_tokens(project_id: str) -> str:
    """Token usage summary for a project. The CLI twin is `mas tokens`."""
    return _run_cli("tokens", project_id)


@mcp.tool()
def mas_check_artifacts(project_id: str, phase: str = "") -> str:
    """Check that the required artifacts of a phase (default: the current one) exist on
    disk. The CLI twin is `mas check-artifacts`."""
    return _run_cli("check-artifacts", project_id, *(["--phase", phase] if phase else []))


@mcp.tool()
def mas_skill_usage(project_id: str) -> str:
    """Per-project skill recommendation and invocation history. The CLI twin is
    `mas skill-usage`."""
    return _run_cli("skill-usage", project_id)


@mcp.tool()
def mas_reopen(project_id: str, phase: str = "execution", reason: str = "") -> str:
    """Reopen a closed project into a phase. The CLI twin is `mas reopen`."""
    return _run_cli("reopen", project_id, "--phase", phase, "--reason", reason)


@mcp.tool()
def mas_close(project_id: str, force: bool = False, decision_id: str = "") -> str:
    """Finalize a project through the same preflight as `mas close`. force=true closes
    past the preflight findings and needs decision_id, a logged decision that authorises
    it. `mas_close_preflight` lists the findings without closing. The close records the
    commit, cleanliness and record-file hashes of each delivery tree (governed_paths; a
    relative path is read from the repository root and recorded as absolute).
    An error that says the close is incomplete means the project is closed but its
    project_closed event is not recorded: call this again."""
    return _run_cli("close", project_id, *(["--force"] if force else []),
                    *(["--decision", decision_id] if decision_id else []))


# --- Wire protocol ---------------------------------------------------------

@mcp.tool()
def mas_wire_encode(payload_json: str) -> str:
    """Encode an expanded payload to compact wire-protocol format."""
    try:
        payload = json.loads(payload_json)
    except json.JSONDecodeError as e:
        return f"Error: Invalid JSON: {e}"
    return json.dumps(wire_encode(payload), indent=2, ensure_ascii=False)


@mcp.tool()
def mas_wire_decode(wire_json: str) -> str:
    """Decode a compact wire-protocol payload back to expanded format."""
    try:
        wire = json.loads(wire_json)
    except json.JSONDecodeError as e:
        return f"Error: Invalid JSON: {e}"
    return json.dumps(wire_decode(wire), indent=2, ensure_ascii=False)


# --- Observability ---------------------------------------------------------

@mcp.tool()
def mas_observability_recent(project_id: str, operation: str = "", limit: int = 50) -> str:
    """Return recent observability metric samples for a project as JSON."""
    op = operation.strip() or None
    samples = list_metric_samples(project_id=project_id, operation=op, limit=max(1, min(limit, 500)))
    return json.dumps({
        "project_id": project_id, "operation_filter": op, "count": len(samples),
        "samples": [s.to_dict() for s in samples],
    }, indent=2, ensure_ascii=False)


@mcp.tool()
def mas_slo_report(project_id: str, operation: str = "", limit: int = 500) -> str:
    """Return a summarized SLO report (p95/p99, success-rate, breaches) for a project as JSON."""
    op = operation.strip() or None
    return json.dumps(build_slo_report(project_id=project_id, operation=op, limit=limit), indent=2)


# --- Lifecycle / lint / skill / consultation -------------------------------

@mcp.tool()
def mas_lifecycle_check(project_id: str, phase: str) -> str:
    """Check lifecycle artifact invariants for a project phase. Returns YAML: passed, violations, warnings.

    For phase == 'execution' this also runs the G1 task-board gate: a project may
    not enter execution with an empty task board (blocks in standard mode, warns
    in lite). Surfaced here so every provider surface gates on it identically.
    """
    import yaml
    from core.engine.lifecycle_guard import (
        LifecycleGuard,
        check_execution_entry,
        check_plan_approval,
    )
    result = LifecycleGuard().check_phase_artifacts(phase, resolve_project_dir(project_id))
    violations = list(result.violations)
    warnings = list(result.warnings)
    passed = result.passed

    if phase == "execution":
        try:
            from core.engine.lifecycle_guard import _project_mode
            from core.engine.task_board import TaskBoard
            sm = _sm(project_id)
            state = sm.load()
            mode = _project_mode(state)
            # The plan check reads no board, so it runs first and survives an unreadable one.
            plan = check_plan_approval(sm.project_dir, mode, state)
            violations.extend(plan.violations)
            warnings.extend(plan.warnings)
            passed = passed and plan.passed
            entry = check_execution_entry({"tasks": TaskBoard(project_id).list_tasks()}, mode=mode)
            violations.extend(entry.violations)
            warnings.extend(entry.warnings)
            passed = passed and entry.passed
        except Exception as exc:  # a gate that cannot run does not pass
            violations.append({"invariant": "execution-entry-gate",
                               "detail": f"gate check failed: {exc}", "severity": "block"})
            passed = False

    return yaml.dump({"passed": passed, "violations": violations, "warnings": warnings},
                     default_flow_style=False, allow_unicode=True)


@mcp.tool()
def mas_consistency_check(
    project_id: str,
    repair_preview: bool = False,
) -> str:
    """Check decision/task store consistency for a project (G3). Returns YAML: ok, findings.

    Flags decisions present on disk but missing from canonical state (high; data-loss
    risk), divergence between shared_state.execution tasks and the TaskBoard, and
    (G4 soft gate) standard-mode completed phases with no recorded handoff (low; warn)."""
    import yaml
    from core.engine.consistency_check import check_project
    report = check_project(project_id)
    payload = {"ok": report.ok, "findings": report.findings}
    if repair_preview:
        payload["repair_preview"] = report.repair_preview
    return yaml.dump(
        payload,
        default_flow_style=False,
        allow_unicode=True,
    )


@mcp.tool()
def mas_output_lint(agent_output: str) -> str:
    """Lint an agent-output string for verbosity / wire-protocol issues. Returns YAML: passed, findings."""
    import yaml
    from core.engine.output_linter import OutputLinter
    result = OutputLinter().lint(agent_output)
    return yaml.dump({"passed": result.passed, "findings": result.findings},
                     default_flow_style=False, allow_unicode=True)


@mcp.tool()
def mas_skill_recommendations(project_id: str, phase: str = "") -> str:
    """Skill recommendations triggered by a project's current state/phase. Returns YAML list."""
    import yaml
    from core.engine.skill_trigger import SkillTriggerPolicy
    sm = _get_sm(project_id)
    if not sm.exists():
        return f"Error: Project '{project_id}' not found."
    recs = SkillTriggerPolicy().recommendations_for(
        state=sm.load(), phase=phase or None, project_dir=resolve_project_dir(project_id))
    return yaml.dump([{"skill": r.skill, "reason": r.reason, "required": r.required, "rule_id": r.rule_id}
                      for r in recs], default_flow_style=False, allow_unicode=True)


def _skill_bridge(projects_root=None):
    """SkillBridge factory; a seam so tests can point mas_skill at a temporary tree."""
    from core.engine.skill_bridge import SkillBridge
    return SkillBridge(projects_root=projects_root)


def _one_line(text: str, limit: int = 160) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 3].rstrip() + "..."


def _on_disk_project_id(project_dir) -> str:
    """The project folder's name exactly as the filesystem stores it, or "" if unknown.

    A case-insensitive filesystem opens projects/PROJ-X for a project stored as
    projects/proj-x, so a variant spelling passes exists(). Events and audit logs are
    keyed by the exact id, and `mas doctor` and `mas skill-usage` match it exactly, so a
    use recorded under a variant never reaches the project's own reports.
    """
    import os

    try:
        siblings = list(project_dir.parent.iterdir())
    except OSError:
        return ""
    if any(child.name == project_dir.name for child in siblings):
        return project_dir.name
    for child in siblings:
        try:
            if child.is_dir() and os.path.samefile(child, project_dir):
                return child.name
        except OSError:
            continue
    return ""


@mcp.tool()
def mas_skill(agent_id: str, skill_name: str = "", query: str = "", project_id: str = "") -> str:
    """Load an authorized skill's text, for a client that has no skill loader of its own.

    With no skill_name, lists the skills agent_id is authorized for, one line each, and
    needs no project. Loading a skill needs project_id, the exact id of an existing
    project, because SkillBridge authorizes the call and audits it, granted or denied,
    in that project's skill audit log and event stream. Only an authorized, installed
    skill returns its SKILL.md text and the absolute path of its folder, so a client
    that can read files can open the references/ and scripts/ files the skill names. A
    denial or an unknown skill returns the reason and never the text.
    """
    import os

    from core.engine.agent_ids import normalize_agent_id
    from core.engine.skill_bridge import is_plain_name

    aid = normalize_agent_id(agent_id) or agent_id
    name = (skill_name or "").strip()
    pid = (project_id or "").strip()
    # Both names are checked before anything touches the filesystem. A skill name is
    # only ever a catalogue key, and a project id becomes the audit log's folder, so
    # neither may carry a separator, a drive, a leading dot or a trailing dot.
    if name and not is_plain_name(name):
        return ("[error] skill_name must be a plain skill folder name such as "
                "'mas-plan', with no path separator, drive, leading dot or trailing dot.")
    # SkillBridge records nothing for a call with no project, so a load without one
    # would hand out skill text, or probe authorization, with no trace. Listing reads
    # only the access table and the catalogue, so it stays open.
    if name and not pid:
        return ("[error] project_id is required to load a skill, because each load is "
                "audited in that project's skill log. Call mas_skill(agent_id) with no "
                "skill_name to list the authorized skills without a project.")
    audit_root = None
    if pid:
        if not is_plain_name(pid):
            return "[error] project_id must be a plain project id, not a path."
        sm = _get_sm(pid)
        if not sm.exists():
            return f"Error: Project '{pid}' not found."
        # A variant spelling that the filesystem resolves to a real project would file
        # the audit where `mas doctor` never looks, so only the exact id is accepted.
        stored = _on_disk_project_id(sm.project_dir)
        if stored != pid:
            hint = f" Its folder is named '{stored}'; pass that id exactly." if stored else ""
            return (f"[error] project_id '{pid}' is not the project's exact id, so the use "
                    f"would be audited under a name its reports never read.{hint}")
        # Audit beside the project's own state, whether its folder is flat or nested.
        audit_root = sm.project_dir.parent

    bridge = _skill_bridge(audit_root)
    if not name:
        # Listed by folder name, the catalogue key this tool loads by. The declared name
        # follows only where a skill's frontmatter sets a different one.
        skills = sorted(bridge.authorized_skills(aid), key=lambda s: s.key)
        if not skills:
            return f"Agent '{aid}' has no authorized skills."
        lines = [f"Skills authorized for {aid} ({len(skills)}):"]
        for s in skills:
            label = s.key if s.name == s.key else f"{s.key} ({s.name})"
            if not s.installed:
                label += " [not installed]"
            lines.append(f"- {label}: {_one_line(s.description)}")
        lines.append("Load one with mas_skill(agent_id, skill_name, project_id=...).")
        return "\n".join(lines)

    # The bridge resolves a folder name or a declared name to the folder key, and
    # authorizes and audits under that key, the name SKILL_ACCESS grants.
    result = bridge.invoke(aid, name, query, project_id=pid, delivery="mas_skill")
    if not result.success:
        return f"[{result.outcome}] {result.message}"
    skill = bridge.get_skill(result.skill_name)
    try:
        # Read only from skills/<key>/SKILL.md, checked again at read time.
        text = bridge.read_skill_text(skill)
    except (AttributeError, OSError, UnicodeDecodeError) as exc:
        return f"[error] Skill '{name}' is authorized but its SKILL.md could not be read: {exc}"
    folder = os.path.abspath(str(skill.path.parent))
    header = [
        f"# Skill: {skill.key}",
        f"Agent: {aid}",
        f"Folder: {folder}",
        "Files the skill names under references/ or scripts/ are in that folder.",
    ]
    if query:
        header.append(f"Query: {query}")
    return "\n".join(header) + "\n\n" + text


@mcp.tool()
def mas_consultation_required(project_id: str) -> str:
    """Return the consultation requirements triggered by a project's current state. Returns YAML list."""
    import yaml
    from core.engine.consultation_gate import ConsultationGate
    sm = _get_sm(project_id)
    if not sm.exists():
        return f"Error: Project '{project_id}' not found."
    reqs = ConsultationGate().required_for(state=sm.load())
    return yaml.dump([{"rule_id": r.rule_id, "decision_type": r.decision_type,
                       "consultants": r.consultants, "required": r.required} for r in reqs],
                     default_flow_style=False, allow_unicode=True)


def main() -> None:
    """Console entrypoint for the `mas-server` script (MCP stdio transport)."""
    # prop-032: re-project the capability registry once at start when its sources
    # changed; never block the server on a projection failure.
    try:
        from core.engine.registry_projection import ensure_projected
        ensure_projected()
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning("registry projection at start failed: %s", exc)
    mcp.run()


if __name__ == "__main__":
    main()
