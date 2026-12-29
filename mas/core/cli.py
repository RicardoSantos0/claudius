"""
MAS CLI — Governed Multi-Agent Delivery System
Entry point: uv run mas <command>

Commands
--------
  init      Create and initialize a new project
  doctor    Run runtime and environment diagnostics
  resume    Resume a project from checkpoint/state
  status    Show project status and workflow state
  state     Read a value from shared state
  pending   List pending handoffs
  snapshot  Save a timestamped snapshot of shared state
  roster    Show the capability registry summary
"""

import re
import os
import hashlib
import subprocess
import sys
import json
import logging
import importlib.util
from pathlib import Path
from datetime import datetime, timezone

import click
import yaml

from core.paths import mas_root, repo_root
ROOT = mas_root()
REPO_ROOT = repo_root()

# Load .env at the REPO ROOT (ROOT is mas/; the .env lives one level up) so
# ANTHROPIC_API_KEY is available to agent_runner / `mas run`. (Previously loaded
# ROOT/.env = mas/.env which never exists, so the key was never read from .env.)
try:
    from dotenv import load_dotenv as _load_dotenv
    _load_dotenv(ROOT.parent / ".env")
except Exception:
    pass  # optional dependency / no .env present — proceed without it

# Ensure CLI output (which uses — / → / box chars) doesn't crash on a Windows
# cp1252 console. Reconfigure stdio to UTF-8 with replacement as a safe fallback.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass  # best-effort console UTF-8; older streams lack reconfigure()

# Max slug length (lowercase alphanum + hyphens)
_MAX_SLUG_LEN = 40
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*[a-z0-9]$|^[a-z0-9]$")
_FULL_ID_RE = re.compile(r"^proj-\d{8}-\d{3}-.+$")

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _get_projects_dir() -> Path:
    from core.config import get_projects_dir
    return get_projects_dir()


def _resolve_project_dir(project_id: str) -> Path:
    """Resolve a project_id to its dir (flat or family-nested). See config.resolve_project_dir."""
    from core.utils.config import resolve_project_dir
    return resolve_project_dir(project_id, projects_root=_get_projects_dir())


def _default_execution_route():
    from core.engine.execution_profile_router import ExecutionProfileRouter

    return ExecutionProfileRouter().resolve("master_orchestrator", "intake")


def _provider_readiness(selection) -> dict:
    """Describe credentials and optional adapter needed for one autonomous route."""
    provider = selection.provider
    model = selection.model
    base_url = os.getenv("MAS_OPENAI_BASE_URL", "")
    if provider == "anthropic":
        credential_names = ["ANTHROPIC_API_KEY"]
        credential_ready = bool(os.getenv("ANTHROPIC_API_KEY"))
        package = "anthropic"
    elif provider in {"openai", "azure"}:
        credential_names = ["OPENAI_API_KEY"]
        credential_ready = bool(os.getenv("OPENAI_API_KEY") or base_url)
        package = "openai"
    elif provider == "litellm":
        credential_names = (
            ["GEMINI_API_KEY", "GOOGLE_API_KEY"]
            if model.startswith("gemini/")
            else ["provider-specific API key"]
        )
        credential_ready = (
            bool(os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY"))
            if model.startswith("gemini/")
            else True
        )
        package = "litellm"
    else:
        credential_names = [f"credentials for {provider}"]
        credential_ready = False
        package = provider
    return {
        "credential_names": credential_names,
        "credential_ready": credential_ready,
        "package": package,
        "package_ready": importlib.util.find_spec(package) is not None,
    }


def _execution_mode_label() -> str:
    """Provider/catalog-aware label for manual and autonomous execution readiness."""
    try:
        route = _default_execution_route()
    except ValueError as exc:
        return f"manual available; autonomous route configuration invalid: {exc}"
    readiness = _provider_readiness(route)
    ready = readiness["credential_ready"] and readiness["package_ready"]
    state = "ready" if ready else "not ready"
    return (
        "manual (no API calls); autonomous "
        f"catalog={route.provider_catalog or 'legacy'} profile={route.profile} "
        f"provider={route.provider} model={route.family or route.model} is {state}"
    )


def _slugify(text: str) -> str:
    """Turn free-form text into a URL-safe slug (max _MAX_SLUG_LEN chars)."""
    s = text.lower().strip()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    s = s.strip("-")
    return s[:_MAX_SLUG_LEN]


def _next_sequence(projects_dir: Path, date_str: str) -> int:
    """Scan existing project dirs for today's date prefix and return max+1.

    Walks both flat and family-nested layouts so sequence numbers stay unique
    regardless of how folders are organized (F2b)."""
    from core.utils.config import iter_project_dirs
    prefix = f"proj-{date_str}-"
    max_seq = 0
    for d in iter_project_dirs(projects_root=projects_dir):
        if d.name.startswith(prefix):
            # Extract sequence: proj-YYYYMMDD-NNN-slug → NNN
            parts = d.name.split("-", 3)  # ['proj', 'YYYYMMDD', 'NNN', 'slug...']
            if len(parts) >= 3:
                try:
                    max_seq = max(max_seq, int(parts[2]))
                except ValueError:
                    pass
    return max_seq + 1


def _generate_project_id(slug: str) -> str:
    """Generate proj-YYYYMMDD-NNN-slug from a slug."""
    date_str = datetime.now(timezone.utc).strftime("%Y%m%d")
    seq = _next_sequence(_get_projects_dir(), date_str)
    return f"proj-{date_str}-{seq:03d}-{slug}"


def _require_project(project_id: str) -> Path:
    """Return project dir or exit with a clear error. Resolves flat or family-nested."""
    from core.utils.config import resolve_project_dir
    p = resolve_project_dir(project_id, projects_root=_get_projects_dir())
    if not p.exists():
        click.echo(f"[error] Project '{project_id}' not found in {_get_projects_dir()}", err=True)
        sys.exit(1)
    return p


def _load_state(project_id: str) -> dict:
    from core.engine.shared_state_manager import SharedStateManager
    sm = SharedStateManager(project_id)
    return sm.load()


def _handoff_acceptance_status(handoff: dict) -> str:
    """Read handoff acceptance status across expanded and compact variants."""
    acceptance = handoff.get("acceptance")
    if isinstance(acceptance, dict):
        status = acceptance.get("status")
        if isinstance(status, str) and status:
            return status
    compact = handoff.get("acc")
    if isinstance(compact, str) and compact:
        return compact
    status = handoff.get("status")
    if isinstance(status, str):
        return status
    return ""


def _pending_handoffs_from_state(state: dict) -> list[dict]:
    wf = state.get("workflow", {})
    history = wf.get("handoff_history", [])
    return [h for h in history if _handoff_acceptance_status(h) == "pending"]


def _serving_handoff(project_id: str, agent_id: str, explicit: str | None = None) -> str | None:
    """Pending handoff a dispatch to `agent_id` serves (prop-002); a bad --handoff-id is an error."""
    from core.engine.handoff_engine import HandoffEngine
    from core.engine.shared_state_manager import SharedStateManager

    sm = SharedStateManager(project_id)
    if not sm.exists():
        return None
    try:
        return HandoffEngine().serving_handoff(sm, agent_id, explicit)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc


def _open_dispatch_ids(
    project_id: str, agent_id: str, phase: str, served_handoff_id: str | None
) -> list[str]:
    from core.engine.agent_ids import normalize_agent_id
    from core.engine.dispatch_lookup import open_dispatches

    agent = normalize_agent_id(agent_id) or agent_id
    return open_dispatches(project_id, agent, phase, served_handoff_id)


def preview_state(project_id: str) -> dict:
    """The state a prompt is built from, read without touching the store or a project file."""
    from core.engine import readers
    from core.runtime_config import get_database_backend

    if get_database_backend()["active_provider"] == "postgresql":
        from core.db import get_shared_state

        # SharedStateManager.load reads this row and also writes it back to the file.
        state = get_shared_state(project_id)
        if state:
            return state
    return readers.state(project_id)


def preview_envelope(envelope: dict, open_dispatch: bool) -> dict:
    """Turn a manual envelope into one that cannot be taken for a dispatch."""
    envelope["kind"] = "mas_manual_preview"
    envelope["preview"] = True
    del envelope["routing"]["dispatch_id"]
    del envelope["dispatch"]["dispatch_id"]
    envelope["dispatch"].update(
        status="preview", receipt_status="none", open_dispatch=open_dispatch)
    envelope["enforcement"]["instruction"] = (
        "Preview only, not a dispatch: nothing was recorded, so run nothing and ingest "
        "nothing from it. The real call would say: " + envelope["enforcement"]["instruction"])
    return envelope


def handoff_of(event: dict) -> tuple[str | None, str | None]:
    """The handoff id and recipient an event record carries; None for each it does not."""
    payload = event.get("payload")
    payload = payload if isinstance(payload, dict) else {}
    inputs = (payload.get("params") or {}).get("inputs") or payload
    inputs = inputs if isinstance(inputs, dict) else {}
    of_a_handoff = str(event.get("action_type") or "").startswith("handoff_")
    selection = inputs.get("route_selection")
    handoff = inputs.get("handoff_id") or inputs.get("hid") or (
        selection.get("served_handoff_id") if isinstance(selection, dict) else None)
    if not handoff and of_a_handoff:  # an older event names its handoff in the intent only
        named = re.match(r"(ho-\S+) (?:status=|completed by |reason=)", str(event.get("intent")))
        handoff = named.group(1) if named else None
    # `to` outside a handoff event is something else, such as the phase a transition enters.
    recipient = inputs.get("to_agent") or (inputs.get("to") if of_a_handoff else None)
    return (str(handoff) if handoff else None, str(recipient) if recipient else None)


def _stale_block_lines(state: dict) -> list[str]:
    from core.engine.lifecycle_guard import (
        format_stale_delegation_block,
        stale_delegations,
    )

    return format_stale_delegation_block(stale_delegations(state))


def _assemble_prompt(
    project_id: str,
    agent_id: str,
    state: dict,
    include_metadata: bool = False,
    extra_context: dict | None = None,
    dispatch_id: str | None = None,
    preview: bool = False,
) -> str | tuple[str, dict]:
    agents_dir = ROOT.parent / "agents"
    from core.engine.prompt_assembler import PromptAssembler
    from core.engine.agent_ids import normalize_agent_id
    canonical_agent_id = normalize_agent_id(agent_id) or agent_id
    assembler = PromptAssembler(agents_dir=agents_dir, read_only=preview)
    try:
        prompt = (assembler.assemble(canonical_agent_id, state, extra_context)
                  if extra_context else assembler.assemble(canonical_agent_id, state))
    except FileNotFoundError:
        click.echo(f"[error] Agent template not found for '{canonical_agent_id}' in {agents_dir}", err=True)
        sys.exit(1)
    if preview:
        return prompt, getattr(assembler, "last_prompt_metadata", {}) or {}
    # Assembly is a preview, not proof of a provider call. Record its local estimate
    # separately so capacity telemetry never masquerades as observed/billable usage.
    try:
        from core.db import record_prompt_estimate
        prompt_tokens = int(getattr(assembler, "last_token_count", 0) or 0)
        prompt_metadata = getattr(assembler, "last_prompt_metadata", {}) or {}
        record_prompt_estimate(
            project_id, canonical_agent_id,
            estimated_prompt_tokens=prompt_tokens,
            metadata=({**prompt_metadata, "dispatch_id": dispatch_id}
                      if dispatch_id else prompt_metadata),
            note=f"prompt preview assembled for {canonical_agent_id}",
        )
    except Exception as exc:  # never block prompt assembly on telemetry
        logger.debug("prompt-estimate capture failed (non-blocking): %s", exc)
    metadata = getattr(assembler, "last_prompt_metadata", {}) or {}
    return (prompt, metadata) if include_metadata else prompt


def _emit_prompt(project_id: str, agent_id: str, assembled: str, selection=None,
                 preview_open: bool | None = None) -> None:
    """Print the prompt under its header; `preview_open` not None marks a preview."""
    preview = preview_open is not None
    header = f"# Agent: {agent_id}  |  Project: {project_id}\n# Prompt length: {len(assembled)} chars"
    if preview:
        header = ("# PREVIEW: not a dispatch. Nothing was recorded; do not run this prompt or "
                  "ingest a reply to it.\n" + header)
    if selection is not None:
        for warning in selection.warnings:
            header += f"\n# Warning: {warning}"
        header += (
            f"\n# Route: {selection.surface}/{selection.profile}/"
            f"{selection.provider}/{selection.model}/"
            f"{selection.enforcement_capability}"
        )
        hints = []
        if selection.reasoning_effort:
            hints.append(f"reasoning_effort={selection.reasoning_effort}")
        if selection.launch_args:
            hints.append("launch=" + " ".join(selection.launch_args))
        if selection.launch_args_replacement:
            hints.append(f"launch_args_replacement={selection.launch_args_replacement}")
        if hints:
            header += "\n# Route hint: " + " | ".join(hints)
        approved = [c for c in selection.candidates if not c.get("excluded")]
        accepted = ",".join(str(candidate["model"]) for candidate in approved)
        families = sorted({
            f"{c['provider']}/{c['accepts']['family']}" for c in approved if c.get("accepts")
        })
        if families:
            accepted += f" | accepted_families={','.join(families)} (report the exact version)"
        if preview_open:
            header += ("\n# Note: a dispatch for this agent and handoff is open in this phase "
                       f"(see `mas dispatches {project_id}`)")
        header += (
            f"\n# Dispatch: {'none (preview)' if preview else selection.dispatch_id} | "
            f"receipt={'required' if selection.verification_required else 'optional'}"
            f" | accepted_models={accepted}"
        )
    header += "\n#" + "-" * 60
    out = sys.stdout.buffer if hasattr(sys.stdout, "buffer") else sys.stdout
    out.write((header + "\n" + assembled + "\n").encode("utf-8", errors="replace"))


def _resolve_sqlite_path(db_url: str) -> Path:
    raw = db_url.replace("sqlite:///", "", 1)
    # sqlite:////C:/db leaves a slash before a Windows drive; a POSIX
    # absolute path such as /tmp/db keeps its slash.
    if raw.startswith("/") and Path(raw[1:]).is_absolute():
        raw = raw[1:]
    p = Path(raw)
    if not p.is_absolute():
        p = (REPO_ROOT / p).resolve()
    return p


# ---------------------------------------------------------------------------
# CLI group
# ---------------------------------------------------------------------------

class _MasGroup(click.Group):
    """CLI group that turns 'workspace not initialized' into friendly guidance.

    In installed (pip) mode the framework's config lives in a workspace created by
    `mas init-workspace`. Before that exists, config loads raise FileNotFoundError
    on system_config.yaml; convert those to a clean message, not a traceback.
    """

    def invoke(self, ctx):
        try:
            return super().invoke(ctx)
        except FileNotFoundError as exc:
            from core.paths import is_installed, workspace_root
            if is_installed() and "system_config.yaml" in str(exc):
                raise click.ClickException(
                    "No MAS workspace found. Run `mas init-workspace` to create one "
                    f"(default {workspace_root()}, or set MAS_HOME), then retry."
                ) from exc
            raise


@click.group(cls=_MasGroup)
@click.version_option("0.8.0", prog_name="mas")
def main():
    """Governed Multi-Agent Delivery System."""


# ---------------------------------------------------------------------------
# mas db (subgroup)
# ---------------------------------------------------------------------------

@main.group()
def db():
    """Database maintenance commands."""


# ---------------------------------------------------------------------------
# mas init
# ---------------------------------------------------------------------------

@main.command()
@click.argument("name_or_id")
@click.option("--request-id", default=None,
              help="Optional request ID (auto-generated if omitted)")
@click.option("--mode", default="lite",
              type=click.Choice(["standard", "lite"], case_sensitive=False),
              help="Project mode: 'lite' (default — 3-phase: intake → execution → "
                   "closed, no consultation; best for small/well-scoped tasks) or "
                   "'standard' (9-phase, full governance; escalate for high-risk, "
                   "multi-deliverable, or ambiguous work).")
@click.option("--target-area", default=None, metavar="AREA",
              help="Repo area this project mainly touches (e.g. mas/core/engine, "
                   "skills/notebooklm, docs). Enables `mas rollup --area <AREA>` "
                   "grouping/filtering so related work is easy to find.")
def init(name_or_id: str, request_id: str, mode: str, target_area: str | None):
    """Initialize a new project and its shared state.

    NAME_OR_ID can be either a human-readable slug (e.g. 'website-redesign')
    or a full project ID (e.g. 'proj-YYYYMMDD-NNN-website-redesign').

    If a slug is provided, the system generates the full project ID
    with today's date and next available sequence number.

    Examples:
        mas init session-scheduler
        mas init --mode=lite quick-fix
        mas init proj-YYYYMMDD-NNN-session-scheduler
    """
    from core.engine.shared_state_manager import SharedStateManager

    # Determine project_id: if it looks like a full ID, use as-is; else generate
    if _FULL_ID_RE.match(name_or_id):
        project_id = name_or_id
    else:
        slug = _slugify(name_or_id)
        if not slug:
            click.echo("[error] Invalid slug — must contain at least one alphanumeric character.", err=True)
            sys.exit(1)
        project_id = _generate_project_id(slug)

    if request_id is None:
        ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        request_id = f"req-{ts}"

    # Auto-allocate into a family subfolder so new projects don't drift back to flat
    # (Q1). Family = target_area > theme keyword > slug heuristic. Nest when the family
    # folder already exists OR a target_area was given; otherwise stay flat (singleton).
    projects_root = _get_projects_dir()
    slug_for_family = project_id.split("-", 3)[-1] if project_id.startswith("proj-") else project_id
    try:
        from core.engine.cross_project import family_for
        family = family_for(slug_for_family, target_area=target_area)
        family_dir = projects_root / family
        if target_area or family_dir.is_dir():
            projects_root = family_dir   # create the project nested under its family
    except Exception:
        pass

    sm = SharedStateManager(project_id, projects_root=projects_root)
    if sm.project_dir.exists():
        click.echo(f"[warn] Project '{project_id}' already exists — skipping init.", err=True)
        sys.exit(0)

    sm.initialize(request_id=request_id, mode=mode)
    from core.utils.config import load_config
    if load_config().get("storage", {}).get("new_projects_sql_authority"):
        sm.adopt_sql_authority()

    # Record the target repo area (if given) so projects can be grouped/queried by
    # where they make changes — `mas rollup --area <AREA>` (F2).
    if target_area:
        sm.write("master_orchestrator", "project_definition", "target_area", target_area)

    # Mirror `close`: record an init event to the queryable event store so the
    # project lifecycle is symmetric in episodic.db (not only in the flat audit.log).
    try:
        from core.engine.event_recorder import EventRecorder
        EventRecorder().record_simple(
            project_id=project_id,
            actor="master_orchestrator",
            action_type="project_initialized",
            intent=f"Project initialized in {mode} mode",
            phase="intake",
            payload={"request_id": request_id, "mode": mode, "target_area": target_area},
        )
    except Exception as exc:
        click.echo(f"[warn] init event not recorded to DB: {exc}", err=True)

    # Lineage → reuse (P4): if a prior project in the same family has a PROJECT_SUMMARY,
    # surface it so the new project builds on prior work instead of cold re-deriving.
    # Recorded as an informational assumption (NOT an open_question) so it never trips
    # the close-time open-questions lifecycle guard — it's a hint, not a blocker.
    predecessor = None
    try:
        from core.engine.cross_project import find_predecessor
        predecessor = find_predecessor(project_id)
        if predecessor:
            sm.append("master_orchestrator", "decisions", "assumptions", {
                "assumption_id": "lineage-reuse",
                "stated_by": "master_orchestrator",
                "description": (f"Related prior work available: latest sibling in family "
                                f"'{predecessor['family']}' is {predecessor['project_id']} "
                                f"— review {predecessor['summary_path']} during intake to "
                                f"reuse context instead of re-deriving."),
                "context": "lineage_reuse",
            })
    except Exception:
        predecessor = None

    mode_tag = f" [{mode}]" if mode == "lite" else ""
    click.echo(f"[ok] Project initialized{mode_tag}: {sm.project_dir}")
    click.echo(f"     Project ID  : {project_id}")
    click.echo(f"     State file  : {sm.state_path}")
    click.echo(f"     Request ID  : {request_id}")
    click.echo(f"     Mode        : {mode}")
    click.echo(f"     Execution   : {_execution_mode_label()}")
    if predecessor:
        click.echo(f"     Related     : {predecessor['project_id']} "
                   f"(family '{predecessor['family']}') — reuse {predecessor['summary_path']}")


# ---------------------------------------------------------------------------
# mas init-workspace — scaffold a writable workspace from the installed wheel
# ---------------------------------------------------------------------------

# Read-only framework assets a workspace needs, grouped by their source root.
_WORKSPACE_REPO_ITEMS = [
    "agents", "skills", "AGENTS.md", "CLAUDE.md",
]                                                              # under repo root
_WORKSPACE_MAS_ITEMS = [
    "system_config.yaml", "policies", "templates",
    "roster", "foundation", "domains", "AGENTS.md", "CLAUDE.md",
]                                                             # under mas/
_WORKSPACE_RUNTIME_DIRS = ["projects", "data", "logs", "working_state"]  # writable, empty


@main.command("init-workspace")
@click.option("--path", "target", default=None, metavar="DIR",
              help="Workspace directory (default: $MAS_HOME, else ~/.mas).")
@click.option("--force", is_flag=True, default=False,
              help="Overwrite framework files that already exist in the workspace.")
def init_workspace(target: str | None, force: bool):
    """Create a writable MAS workspace from the framework's bundled files.

    A pip-installed wheel ships agents, skills, canonical AGENTS.md instructions,
    Claude import shims, policies, templates, and roster data as read-only package
    assets. This copies them into a workspace ($MAS_HOME, default ~/.mas) that
    mirrors the source-tree layout and creates the runtime dirs, so
    `mas init/status/prompt/doctor` work outside a git clone. Safe to re-run:
    existing files are kept unless --force is given.

    Example: mas init-workspace
             mas init-workspace --path ./my-workspace --force
    """
    import shutil
    from core.paths import bundled_dir, workspace_root, mas_root, repo_root

    dest = Path(target).expanduser().resolve() if target else workspace_root()

    bundled = bundled_dir()
    if bundled.exists():
        repo_src, mas_src = bundled, bundled / "mas"
        source_label = f"bundled package data ({bundled})"
    else:
        repo_src, mas_src = repo_root(), mas_root()
        source_label = f"source tree ({repo_src})"

    if dest == repo_src or dest == mas_src.parent:
        click.echo(f"[error] Workspace target {dest} is the source itself — choose another --path.", err=True)
        sys.exit(1)

    # Never copy runtime/secret junk that may sit on disk in a source-tree copy.
    ignore = shutil.ignore_patterns(
        "__pycache__", "*.pyc", "*.pyo", ".venv", "browser_state",
        "auth_info.json", "*.db", "*.sqlite", "*.sqlite3", "*.log",
    )

    click.echo(f"[mas init-workspace] dest : {dest}")
    click.echo(f"                     from : {source_label}")
    dest.mkdir(parents=True, exist_ok=True)

    copied: list[Path] = []
    skipped: list[Path] = []
    missing: list[str] = []

    def _place(src: Path, dst: Path) -> None:
        if not src.exists():
            missing.append(src.name)
            return
        if dst.exists() and not force:
            skipped.append(dst)
            return
        if src.is_dir():
            shutil.copytree(src, dst, dirs_exist_ok=True, ignore=ignore)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        copied.append(dst)

    for name in _WORKSPACE_REPO_ITEMS:
        _place(repo_src / name, dest / name)
    for name in _WORKSPACE_MAS_ITEMS:
        _place(mas_src / name, dest / "mas" / name)
    for name in _WORKSPACE_RUNTIME_DIRS:
        (dest / "mas" / name).mkdir(parents=True, exist_ok=True)

    click.echo(f"[ok] copied {len(copied)} item(s); skipped {len(skipped)} existing; runtime dirs ready.")
    if skipped and not force:
        click.echo("     (re-run with --force to overwrite existing framework files)")
    if missing:
        click.echo(f"[warn] source missing: {', '.join(sorted(set(missing)))}", err=True)

    if (dest / "mas" / "system_config.yaml").exists():
        click.echo("[ok] workspace ready.")
        if target:
            click.echo(f"     Point MAS at it: set MAS_HOME={dest}, then run `mas doctor`.")
        else:
            click.echo("     Run `mas doctor` to verify.")
    else:
        click.echo("[error] system_config.yaml missing after init — workspace incomplete.", err=True)
        sys.exit(1)


# ---------------------------------------------------------------------------
# mas doctor
# ---------------------------------------------------------------------------

def _doctor_project_health(project_id: str) -> list[tuple[str, str, str]]:
    """Return health check tuples (status, name, detail) for a project."""
    from core.utils.log_helpers import query_events as _qe
    checks: list[tuple[str, str, str]] = []

    def add(status: str, name: str, detail: str) -> None:
        checks.append((status, name, detail))

    from core.utils.config import resolve_project_dir
    projects_dir = _get_projects_dir()
    project_dir = resolve_project_dir(project_id, projects_root=projects_dir)

    # 1. Project exists
    if not project_dir.exists():
        add("fail", "project_exists", f"Project directory not found: {project_dir}")
        return checks
    add("ok", "project_exists", str(project_dir))

    # 2. Load shared state
    state_path = project_dir / "shared_state.yaml"
    try:
        with state_path.open(encoding="utf-8") as f:
            state = yaml.safe_load(f) or {}
    except Exception as exc:
        add("fail", "shared_state", f"Cannot read shared_state.yaml: {exc}")
        return checks
    add("ok", "shared_state", "shared_state.yaml readable")

    phase = state.get("core_identity", {}).get("current_phase", "unknown")
    status_val = state.get("core_identity", {}).get("status", "unknown")
    add("ok", "phase", f"phase={phase}  status={status_val}")

    # 3. Artifact contracts check
    contracts_path = ROOT / "policies" / "artifact_contracts.yaml"
    if contracts_path.exists():
        try:
            with contracts_path.open(encoding="utf-8") as f:
                contracts = yaml.safe_load(f) or {}
            phase_contract = contracts.get("phases", {}).get(phase, {})
            required = phase_contract.get("required", [])
            missing = [r for r in required if not (project_dir / r).exists()]
            if missing:
                for m in missing:
                    add("fail", "artifact", f"Missing required artifact: {m}")
            else:
                add("ok", "artifacts", f"All {len(required)} required artifacts present for phase={phase}")
        except Exception as exc:
            add("warn", "artifacts", f"Cannot check artifact contracts: {exc}")
    else:
        add("warn", "artifacts", "artifact_contracts.yaml not found")

    # 4. Open handoffs
    pending_handoffs = state.get("workflow", {}).get("pending_handoffs", [])
    if pending_handoffs:
        add("warn", "open_handoffs", f"{len(pending_handoffs)} open handoff(s): {[h.get('handoff_id','?') for h in pending_handoffs]}")
    else:
        add("ok", "open_handoffs", "No open handoffs")

    # 4b. Standard-mode handoff trace integrity.
    try:
        from core.engine.lifecycle_guard import check_standard_handoff_trace
        wf = state.get("workflow", {}) or {}
        trace_relevant = (
            status_val == "closed"
            or bool(wf.get("completed_phases"))
            or phase not in ("", "intake", "unknown")
        )
        if trace_relevant:
            trace_result = check_standard_handoff_trace(state)
            if trace_result.passed:
                add("ok", "handoff_trace", "Standard handoff trace present")
            else:
                for violation in trace_result.violations:
                    add(
                        "fail",
                        "handoff_trace",
                        f"{violation.get('invariant')}: {violation.get('detail', '')}",
                    )
        else:
            add("ok", "handoff_trace", "Not required before intake progression")
    except Exception as exc:
        add("warn", "handoff_trace", f"Cannot check handoff trace: {exc}")

    # 5. Snapshots after close
    if status_val == "closed":
        snapshots = list(project_dir.glob("shared_state_snapshot_*.yaml"))
        if snapshots:
            add("warn", "snapshots_after_close", f"{len(snapshots)} snapshot(s) remain after close")
        else:
            add("ok", "snapshots_after_close", "No stale snapshots")
        final = project_dir / "final_shared_state.yaml"
        if final.exists():
            add("ok", "final_state", "final_shared_state.yaml present")
        else:
            add("warn", "final_state", "final_shared_state.yaml missing for closed project")

    # 6. Required consultation from episodic.db
    try:
        req_events = _qe(project_id=project_id, action_type="consultation_required", limit=20)
        synth_events = _qe(project_id=project_id, action_type="consultation_synthesis", limit=20)
        if req_events and not synth_events:
            add("warn", "consultation", f"{len(req_events)} required consultation(s) with no synthesis recorded")
        elif req_events:
            add("ok", "consultation", f"{len(req_events)} required, {len(synth_events)} synthesis recorded")
        else:
            add("ok", "consultation", "No required consultation events recorded")
    except Exception as exc:
        add("warn", "consultation", f"Cannot query consultation events: {exc}")

    # 7. Required skills skipped
    try:
        rec_events = _qe(project_id=project_id, action_type="skill_recommended", limit=50)
        used_events = _qe(project_id=project_id, action_type="skill_invoked", limit=50)
        skipped_events = _qe(project_id=project_id, action_type="skill_skipped", limit=50)
        from core.engine.manual_loop import _event_inputs
        required_rec = [e for e in rec_events if _event_inputs(e).get("required")]
        if required_rec and not used_events:
            add("warn", "skills", f"{len(required_rec)} required skill(s) recommended but none invoked")
        elif skipped_events:
            add("warn", "skills", f"{len(skipped_events)} skill invocation(s) skipped")
        else:
            add("ok", "skills", f"{len(rec_events)} recommended, {len(used_events)} invoked")
    except Exception as exc:
        add("warn", "skills", f"Cannot query skill events: {exc}")

    # 8. Decision / task store consistency (G3)
    try:
        from core.engine.consistency_check import check_project as _consistency
        report = _consistency(project_id, projects_root=projects_dir)
        if report.ok:
            add("ok", "consistency", "decision and task stores consistent")
        else:
            for f in report.findings:
                sev = "fail" if f.get("severity") == "high" else "warn"
                if f.get("check") == "decisions":
                    add(sev, "consistency", f"{f['direction']} decisions {f.get('ids')}: {f['detail']}")
                elif f.get("check") == "manual_loop_discipline":
                    add(sev, "consistency", f"phases without handoffs {f.get('phases')}: {f['detail']}")
                elif f.get("check") == "plan_board_identifier_drift":
                    candidate_ids = [
                        item.get("board_id") for item in f.get("candidates", [])
                    ]
                    add(
                        sev,
                        "consistency",
                        f"semantic {f.get('entity_type')} ID drift "
                        f"plan={f.get('plan_id')} board={candidate_ids} "
                        f"ambiguous={bool(f.get('ambiguous'))}: {f['detail']}",
                    )
                elif f.get("check") == "decision_record_quality":
                    add(
                        sev,
                        "consistency",
                        f"incomplete decision records {f.get('decisions')}: {f['detail']}",
                    )
                else:
                    add(sev, "consistency",
                        f"task store drift state_only={f.get('state_only')} board_only={f.get('board_only')}")
    except Exception as exc:
        add("warn", "consistency", f"Cannot check consistency: {exc}")

    return checks


def _doctor_next_action(checks: list[tuple[str, str, str]], project_id: str, state: dict | None = None) -> str:
    """Return one recommended next action based on health checks."""
    fails = [name for s, name, _ in checks if s == "fail"]
    warns = [name for s, name, _ in checks if s == "warn"]
    if "project_exists" in fails:
        return f"Run `mas init {project_id}` or check the project ID."
    if "artifact" in fails:
        return "Create missing required artifacts before advancing the phase."
    if "handoff_trace" in fails:
        return "Restore governed handoff evidence or reopen and rerun through `mas prompt`/`mas ingest`."
    if "consistency" in fails:
        return "Reconcile decision/task store drift (decisions on disk are missing from canonical state)."
    if "consultation" in warns:
        return "Trigger required consultation: add `consultation_trigger` to next Master response."
    if "skills" in warns:
        return "Run recommended required skill(s) before the next phase action."
    if "open_handoffs" in warns:
        return "Resolve or accept pending handoffs via `mas pending`."
    if "snapshots_after_close" in warns:
        return "Run `mas close` again or manually delete stale snapshot files."
    if "final_state" in warns:
        return "Re-run `mas close` to write final_shared_state.yaml."
    if warns:
        return f"Address warnings: {', '.join(warns[:3])}."
    return "Project looks healthy. Continue with the current phase."


def _doctor_project_owner(project_id: str) -> tuple[str, str, str]:
    """(status, name, detail) naming the machine that owns a project, for `mas doctor <id>`."""
    from core.engine.project_handover import PENDING, delivered_state, machine_id
    from core.engine.shared_state_manager import SharedStateManager
    from core.engine.state_reconciler import describe_owner

    sm = SharedStateManager(project_id)
    owner = str((delivered_state(sm, sm.load()).get("core_identity") or {}).get("owner_machine") or "")
    me = machine_id()
    if not owner:
        return "ok", "project_owner", f"no owner recorded; every machine may write (this machine is '{me}')"
    if owner.startswith(PENDING) or owner.casefold() != me.casefold():
        return "warn", "project_owner", describe_owner(project_id, owner)
    return "ok", "project_owner", f"'{owner}' (this machine)"


@main.command()
@click.argument("project_id", required=False, default=None)
def doctor(project_id: str | None):
    """Run runtime and environment diagnostics for MAS CLI usage.

    When PROJECT_ID is provided, also performs project-health checks:
    artifact contracts, open handoffs, consultation requirements,
    skill usage, and post-close state.

    Example: mas doctor
             mas doctor proj-YYYYMMDD-NNN-my-project
    """
    checks: list[tuple[str, str, str]] = []

    def add(status: str, name: str, detail: str) -> None:
        checks.append((status, name, detail))

    # Default execution path: manual remains available without provider credentials.
    add("ok", "execution_mode", _execution_mode_label())

    # Resolve the configured autonomous catalog and report its actual adapter/key.
    try:
        route = _default_execution_route()
        add(
            "ok",
            "execution_route",
            f"catalog={route.provider_catalog or 'legacy'} profile={route.profile} "
            f"provider={route.provider} model={route.family or route.model}",
        )
        readiness = _provider_readiness(route)
        credential_label = " or ".join(readiness["credential_names"])
        add(
            "ok" if readiness["credential_ready"] else "warn",
            "provider_credentials",
            (
                f"{credential_label} detected"
                if readiness["credential_ready"]
                else f"{credential_label} missing (required for this `mas run` route; "
                     "manual `mas prompt` remains available)"
            ),
        )
        add(
            "ok" if readiness["package_ready"] else "warn",
            "provider_adapter",
            (
                f"Python package {readiness['package']!r} available"
                if readiness["package_ready"]
                else f"Python package {readiness['package']!r} missing; install the "
                     "matching optional dependency"
            ),
        )
    except ValueError as exc:
        add("fail", "execution_route", str(exc))

    env_path = ROOT.parent / ".env"
    if env_path.exists():
        add("ok", "env_file", f"Found {env_path}")
    else:
        add("warn", "env_file", f"Missing {env_path}; copy from .env.example if needed")

    # Required paths for CLI/project flow.
    projects_dir = _get_projects_dir()
    required_paths = [
        ("projects_dir", projects_dir),
        ("policies_dir", ROOT / "policies"),
        ("templates_dir", ROOT / "templates"),
        ("foundation_dir", ROOT / "foundation"),
        ("agents_dir", ROOT.parent / "agents"),
    ]
    for name, path in required_paths:
        if path.exists() and path.is_dir():
            add("ok", name, str(path))
        else:
            add("fail", name, f"Missing required directory: {path}")

    master_template = ROOT.parent / "agents" / "master_orchestrator.md"
    if master_template.exists():
        add("ok", "master_template", str(master_template))
    else:
        add("fail", "master_template", f"Missing required agent template: {master_template}")

    # Registry + inventory + runtime mode (P5 enrichment — all non-fatal)
    registry_path = ROOT / "roster" / "registry_index.yaml"
    try:
        _reg = yaml.safe_load(registry_path.read_text(encoding="utf-8")) or {}
        _ra = len(_reg.get("registry", {}).get("agents", []))
        _rs = _reg.get("counts", {}).get("active_skills", 0)
        add("ok", "registry", f"{_ra} agents, {_rs} skills registered")
    except Exception:
        add("warn", "registry", f"registry_index.yaml not readable at {registry_path}")
    try:
        from core.engine.capability_registry import CapabilityRegistry

        projection_drift = CapabilityRegistry().capability_projection_drift()
        if projection_drift:
            add(
                "warn",
                "capability_registry_projection",
                f"{len(projection_drift)} agent capability projection(s) differ "
                "between YAML and SQLite; run capability registry sync after backup",
            )
        else:
            add(
                "ok",
                "capability_registry_projection",
                "YAML and SQLite agent capabilities agree",
            )
    except Exception as exc:
        add(
            "warn",
            "capability_registry_projection",
            f"projection check failed: {exc}",
        )

    agents_dir = ROOT.parent / "agents"
    skills_dir = ROOT.parent / "skills"
    _da = len([p for p in agents_dir.glob("*.md") if p.name != "_utilities.md"]) if agents_dir.is_dir() else 0
    _ds = len(list(skills_dir.glob("*/SKILL.md"))) if skills_dir.is_dir() else 0
    add("ok", "inventory", f"{_da} agent docs, {_ds} skill packages on disk")

    # Project-folder layout audit (non-fatal): surface ungrouped, split-brain,
    # and stub project dirs so they can be cleaned up deliberately.
    try:
        from core.utils.config import audit_project_layout
        layout = audit_project_layout(Path(projects_dir))
        nfam = len(layout["families"])
        add("ok", "project_layout",
            f"{nfam} family folder(s); {len(layout['ungrouped'])} ungrouped project(s)")
        if layout["split_brain"]:
            add("warn", "project_split_brain",
                f"{len(layout['split_brain'])} project id(s) in multiple locations: "
                f"{layout['split_brain']}")
        if layout["stubs"]:
            add("warn", "project_stubs",
                f"{len(layout['stubs'])} project dir(s) with no shared_state.yaml: "
                f"{layout['stubs']}")
    except Exception as exc:
        add("warn", "project_layout", f"layout audit failed: {exc}")

    # SQL authority (prop-030): hand edits of rendered files and unmigrated projects.
    try:
        from core.engine.state_import import authority_status, owner_summary
        auth = authority_status(Path(projects_dir))
        if auth["drifted"]:
            add("warn", "state_render_hash",
                f"{len(auth['drifted'])} migrated project(s) have rendered files that differ "
                f"from SQL (hand edit); `mas sync <project>` re-renders and keeps a copy: "
                f"{auth['drifted']}")
        else:
            add("ok", "state_render_hash",
                f"{auth['migrated']} migrated project(s), rendered files match SQL")
        if auth["unmigrated"]:
            add("warn", "state_unmigrated",
                f"{len(auth['unmigrated'])} project(s) still use YAML authority; "
                f"`mas state import --from-yaml --all` migrates them: {auth['unmigrated']}")
        else:
            add("ok", "state_unmigrated", "every project with state is migrated")
        owners = owner_summary(Path(projects_dir))
        add("ok", "machine_ownership",
            f"this machine is '{owners['machine']}': it owns {owners['mine']} project(s), "
            f"other machine(s) own {owners['others']}, {owners['waiting']} wait for an owner, "
            f"{owners['unowned']} have no owner")
    except Exception as exc:
        add("warn", "state_authority", f"authority check failed: {exc}")

    # Runtime mode: source-tree clone, or installed wheel backed by a workspace.
    from core.paths import is_installed, is_workspace_initialized, workspace_root
    if not is_installed():
        add("ok", "runtime_mode", "source-tree (run via uv / activated venv from repo root)")
    elif is_workspace_initialized():
        add("ok", "runtime_mode", f"installed wheel + workspace at {workspace_root()}")
    else:
        add("warn", "runtime_mode",
            f"installed wheel but no workspace — run `mas init-workspace` (creates {workspace_root()})")

    # Backend checks
    active_db_path: Path | None = None
    try:
        from core.runtime_config import get_database_backend, get_vector_backend
        db_backend = get_database_backend()
        vector_backend = get_vector_backend()
    except Exception as exc:
        add("fail", "runtime_config", str(exc))
        db_backend = {"active_provider": "sqlite", "url": "sqlite:///mas/data/episodic.db"}
        vector_backend = {"enabled": False, "provider": "chromadb"}

    try:
        from core.utils.log_helpers import init_db
        provider = db_backend.get("active_provider")
        url = db_backend.get("url", "")
        if provider == "sqlite":
            db_path = _resolve_sqlite_path(url)
            active_db_path = db_path
            init_db(db_path=db_path)
            add("ok", "database_backend", f"sqlite ready at {db_path}")
            from core.db import _get_connection
            with _get_connection(db_path) as conn:
                integrity = conn.execute("PRAGMA quick_check").fetchone()[0]
            if integrity == "ok":
                add("ok", "database_integrity", "PRAGMA quick_check=ok")
            else:
                add("fail", "database_integrity", str(integrity))
            size = sum(f.stat().st_size for f in (db_path, Path(f"{db_path}-wal")) if f.exists())
            add("ok", "database_size", f"{size / 1_048_576:.1f} MiB ({size} bytes, incl. WAL)")
            from core.engine.store_guard import default_audit_path, find_conflict_copies
            copies = find_conflict_copies(db_path, default_audit_path())
            if copies:
                from core.engine.store_guard import conflict_message
                add("fail", "store_conflicts", conflict_message(copies))
            else:
                add("ok", "store_conflicts", "no Syncthing conflict copies beside the store")
        elif provider == "postgresql":
            from core.adapters import postgres_store
            with postgres_store.connect(url) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_database_size(current_database())")
                    size = cur.fetchone()[0]
            add("ok", "database_backend", "postgresql reachable")
            add("ok", "database_size", f"{size / 1_048_576:.1f} MiB ({size} bytes)")
        else:
            add("warn", "database_backend", f"Unknown provider '{provider}'")
    except Exception as exc:
        add("fail", "database_backend", str(exc))

    try:
        provider = vector_backend.get("provider")
        enabled = bool(vector_backend.get("enabled"))
        if not enabled:
            add("ok", "vector_backend", "disabled")
        elif provider != "chromadb":
            add("warn", "vector_backend", f"enabled with unsupported provider '{provider}'")
        else:
            import chromadb  # type: ignore
            host = vector_backend.get("host")
            if host:
                client = chromadb.HttpClient(host=host, port=vector_backend.get("port") or 8000)
                client.list_collections()
                add("ok", "vector_backend", f"chromadb http reachable at {host}:{vector_backend.get('port') or 8000}")
            else:
                persist = Path(vector_backend.get("persist_directory"))
                persist.mkdir(parents=True, exist_ok=True)
                client = chromadb.PersistentClient(path=str(persist))
                client.get_or_create_collection(vector_backend.get("collection", "mas-agent-context"))
                add("ok", "vector_backend", f"chromadb persistent store ready at {persist}")
    except Exception as exc:
        add("fail", "vector_backend", str(exc))

    # Client surfaces against the models their clients list, and old catalogs.
    from core.engine.catalog_update import catalog_checks
    from core.engine.surface_check import doctor_checks

    checks.extend(doctor_checks())
    try:
        checks.extend(catalog_checks())
    except Exception as exc:
        add("warn", "model_catalog_lifecycle", f"check failed: {exc}")

    # Project-health checks (only when project_id supplied)
    project_state: dict | None = None
    health_checks: list[tuple[str, str, str]] = []
    if project_id:
        health_checks = _doctor_project_health(project_id)
        try:
            health_checks.append(_doctor_project_owner(project_id))
        except Exception as exc:
            health_checks.append(("warn", "project_owner", f"owner check failed: {exc}"))
        # Extract state for next-action recommendation
        from core.utils.config import resolve_project_dir
        state_path2 = resolve_project_dir(project_id, projects_root=_get_projects_dir()) / "shared_state.yaml"
        try:
            with state_path2.open(encoding="utf-8") as f:
                project_state = yaml.safe_load(f) or {}
        except Exception:
            project_state = None
        if project_state is not None and active_db_path is not None:
            try:
                from core.engine.state_reconciler import reconcile_project

                debt = reconcile_project(
                    project_id,
                    project_state,
                    db_path=active_db_path,
                    dry_run=True,
                )
                missing = int(debt.get("added", 0) or 0)
                kinds = ", ".join(debt.get("kinds", []) or []) or "none"
                health_checks.append(
                    (
                        "warn" if missing else "ok",
                        "event_reconciliation",
                        (
                            f"{missing} canonical event(s) missing; kinds={kinds}; "
                            "dry-run only"
                            if missing
                            else "canonical event projection synchronized (dry-run)"
                        ),
                    )
                )
            except Exception as exc:
                health_checks.append(
                    (
                        "warn",
                        "event_reconciliation",
                        f"dry-run reconciliation check failed: {exc}",
                    )
                )

    status_icons = {"ok": "[ok]", "warn": "[warn]", "fail": "[fail]"}
    ok_count = warn_count = fail_count = 0
    click.echo("\nMAS Doctor — Environment")
    for status, name, detail in checks:
        if status == "ok":
            ok_count += 1
        elif status == "warn":
            warn_count += 1
        else:
            fail_count += 1
        click.echo(f"{status_icons.get(status, '[?]')} {name}: {detail}")

    if health_checks:
        click.echo(f"\nProject Health — {project_id}")
        h_ok = h_warn = h_fail = 0
        for status, name, detail in health_checks:
            if status == "ok":
                h_ok += 1
            elif status == "warn":
                h_warn += 1
            else:
                h_fail += 1
            click.echo(f"{status_icons.get(status, '[?]')} {name}: {detail}")

        overall = "ok" if h_fail == 0 and h_warn == 0 else ("degraded" if h_fail == 0 else "critical")
        click.echo(f"\nProject health: {overall}  ok={h_ok} warn={h_warn} fail={h_fail}")

        next_action = _doctor_next_action(health_checks, project_id, project_state)
        click.echo(f"Suggested next action: {next_action}")

        ok_count += h_ok
        warn_count += h_warn
        fail_count += h_fail

    click.echo(f"\nSummary: ok={ok_count} warn={warn_count} fail={fail_count}")
    if fail_count:
        sys.exit(1)


# ---------------------------------------------------------------------------
# mas resume
# ---------------------------------------------------------------------------

@main.command()
@click.argument("project_id")
@click.option("--show-prompt", is_flag=True, default=False,
              help="Print the assembled prompt for the next suggested agent.")
def resume(project_id: str, show_prompt: bool):
    """Resume a project from checkpoint + shared state with a concrete next step."""
    project_dir = _require_project(project_id)
    checkpoint_path = project_dir / "CHECKPOINT.md"
    generated_checkpoint = False
    if not checkpoint_path.exists():
        try:
            from core.engine.checkpoint_writer import CheckpointWriter
            checkpoint_path = CheckpointWriter(project_id).write()
            generated_checkpoint = True
        except Exception as exc:
            click.echo(f"[warn] Could not generate checkpoint: {exc}")

    state = _load_state(project_id)
    _record_resume_skill_recommendations(project_id, state, project_dir)
    ci = state.get("core_identity", {})
    phase = ci.get("current_phase", "—")
    status = ci.get("status", "—")
    pending_handoffs = _pending_handoffs_from_state(state)

    click.echo(f"\n[mas resume] {project_id}")
    click.echo(f"  checkpoint: {checkpoint_path}")
    if generated_checkpoint:
        click.echo("  checkpoint generated from current shared state")
    click.echo(f"  status    : {status}")
    click.echo(f"  phase     : {phase}")
    click.echo(f"  pending   : {len(pending_handoffs)}")

    stale_lines = _stale_block_lines(state)
    if stale_lines:
        click.echo("\n" + "\n".join(stale_lines))

    from core.engine.close_preflight import STALE_QUESTION_DAYS, stale_open_questions
    old_questions = stale_open_questions(state)
    if old_questions:
        click.echo(f"\nOpen questions older than {STALE_QUESTION_DAYS} days ({len(old_questions)}):")
        for q in old_questions:
            click.echo(f"  [{q['id']}] {q['age_days']}d  {q['question'][:90]}")

    if pending_handoffs:
        click.echo("\nPending handoffs:")
        for h in pending_handoffs:
            handoff_id = h.get("handoff_id") or h.get("id") or "unknown"
            from_agent = h.get("from_agent") or h.get("from") or "—"
            to_agent = h.get("to_agent") or h.get("to") or "—"
            task_description = h.get("task_description") or h.get("task") or ""
            click.echo(f"  [{handoff_id}] {from_agent} → {to_agent} ({task_description})")
        click.echo("\nNext action: resolve pending handoff(s) before progressing phases.")
        return

    if status == "closed":
        click.echo("\nNext action: project is already closed; no further orchestration required.")
        return

    from core.engine.orchestration_loop import OrchestrationLoop, LoopConfig
    loop = OrchestrationLoop(LoopConfig(project_id=project_id))
    next_agent = loop._determine_next_agent(state)
    click.echo(f"\nNext action: invoke {next_agent}.")

    if show_prompt:
        phase = state.get("core_identity", {}).get("current_phase", "")
        open_ids = _open_dispatch_ids(project_id, next_agent, phase, None)
        if open_ids:
            from core.engine.dispatch_lookup import open_dispatch_refusal
            raise click.ClickException(open_dispatch_refusal(next_agent, open_ids).replace(
                "--reissue", f"`mas prompt {project_id} {next_agent} --reissue`"))
        assembled_result = _assemble_prompt(
            project_id, next_agent, state, True
        )
        if isinstance(assembled_result, tuple):
            assembled, prompt_metadata = assembled_result
        else:
            assembled, prompt_metadata = assembled_result, {}
        from core.engine.execution_profile_router import ExecutionProfileRouter
        router = ExecutionProfileRouter()
        selection = router.resolve(
            next_agent,
            phase,
            risk_level=state.get("project_definition", {}).get("risk_classification"),
            surface="generic",
        )
        router.record_route_selection(
            project_id,
            selection,
            prompt_metadata=prompt_metadata,
        )
        _emit_prompt(project_id, next_agent, assembled, selection)


def _record_resume_skill_recommendations(project_id: str, state: dict, project_dir: Path) -> None:
    """Record project-resume skill recommendations as typed DB events."""
    try:
        from core.engine.skill_trigger import SkillTriggerPolicy
        from core.engine.event_recorder import EventRecorder
        policy = SkillTriggerPolicy()
        recs = policy.recommendations_for(
            state=state,
            project_dir=project_dir,
            event="project_resume",
        )
        recorder = EventRecorder()
        phase = state.get("core_identity", {}).get("current_phase", "")
        for rec in recs:
            recorder.record_simple(
                project_id=project_id,
                actor="system",
                action_type="skill_recommended",
                intent=f"Recommended skill on resume: {rec.skill}",
                phase=phase,
                rule_id=rec.rule_id,
                payload={
                    "skill": rec.skill,
                    "required": rec.required,
                    "reason": rec.reason,
                    "event": "project_resume",
                },
            )
    except Exception as exc:
        logger.debug("resume event recording failed (non-blocking): %s", exc)


# ---------------------------------------------------------------------------
# mas status
# ---------------------------------------------------------------------------

@main.command()
@click.argument("project_id")
def status(project_id: str):
    """Show the current status and phase of a project.

    Example: mas status proj-YYYYMMDD-NNN
    """
    _require_project(project_id)
    from core.engine.capability_registry import read_for_status
    state, usage = read_for_status(project_id, _load_state)
    store_was_busy = usage is None
    usage = usage or {}

    ci = state.get("core_identity", {})
    wf = state.get("workflow", {})
    meta = state.get("_meta", {})

    phase = ci.get("current_phase", "—")
    owner = wf.get("current_owner", "—")
    proj_status = ci.get("status", "—")
    updated = ci.get("updated_at") or meta.get("updated_at", "—")
    proj_mode = wf.get("mode", "standard")

    pending_handoffs = _pending_handoffs_from_state(state)
    completed_phases = wf.get("completed_phases", [])
    violations = state.get("_meta", {}).get("governance_violations", [])

    mode_tag = " [lite]" if proj_mode == "lite" else ""
    # Token usage summary (D1/D3)
    calls     = usage.get("calls", 0)
    total_tok = usage.get("total", 0)
    try:
        from core.runtime_config import get_database_backend, get_vector_backend
        db_backend = get_database_backend()
        vector_backend = get_vector_backend()
    except Exception:
        db_backend = {"active_provider": "sqlite"}
        vector_backend = {"enabled": False, "provider": "chromadb"}

    click.echo(f"\nProject  : {project_id}")
    click.echo(f"Status   : {proj_status}")
    click.echo(f"Phase    : {phase}{mode_tag}")
    click.echo(f"Mode     : {proj_mode}")
    click.echo(f"Owner    : {owner}")
    click.echo(f"Updated  : {updated}")
    _phase_names = [
        p.get("phase", "?") if isinstance(p, dict) else str(p)
        for p in completed_phases
    ]
    click.echo(f"Completed phases : {', '.join(_phase_names) or 'none'}")
    click.echo(f"Pending handoffs : {len(pending_handoffs)}")
    click.echo(f"Violations       : {len(violations)}")
    vector_label = vector_backend["provider"] if vector_backend.get("enabled") else "disabled"
    click.echo(f"Storage          : db={db_backend['active_provider']} vector={vector_label}")

    if calls > 0:
        click.echo(f"Agent calls      : {calls}")
    total_label = "unavailable (store busy)" if store_was_busy else f"{total_tok:,}"
    click.echo(f"Tokens (total)   : {total_label}")
    if usage.get("cached_input_tokens") or usage.get("cache_creation_input_tokens"):
        click.echo(
            f"Uncached input   : {usage.get('derived_uncached_input_tokens', 0):,} (derived)"
        )
    from core.engine.lifecycle_guard import cadence_overdue, format_cadence_line

    for line in format_cadence_line(cadence_overdue(state)):
        click.echo(line)
    from core.engine.lifecycle_guard import format_trust_review_lines, trust_review_due

    for line in format_trust_review_lines(trust_review_due(state)):
        click.echo(line)
    from core.engine.task_board import format_unit_table, load_units

    unit_lines = format_unit_table(
        load_units(_resolve_project_dir(project_id) / "execution" / "task_board.yaml")
    )
    if unit_lines:
        click.echo("\nUnits:\n" + "\n".join(unit_lines))
    stale_lines = _stale_block_lines(state)
    if stale_lines:
        click.echo("\n" + "\n".join(stale_lines))
    if pending_handoffs:
        click.echo("\nPending handoffs:")
        for h in pending_handoffs:
            handoff_id = h.get("handoff_id") or h.get("id") or "unknown"
            from_agent = h.get("from_agent") or h.get("from") or "—"
            to_agent = h.get("to_agent") or h.get("to") or "—"
            task_description = h.get("task_description") or h.get("task") or ""
            click.echo(
                f"  [{handoff_id}] "
                f"{from_agent} → {to_agent} "
                f"({task_description})"
            )


# ---------------------------------------------------------------------------
# mas consistency — read-only canonical-store and identifier-drift diagnostics
# ---------------------------------------------------------------------------

@main.command("consistency")
@click.argument("project_id")
@click.option(
    "--repair-preview",
    is_flag=True,
    default=False,
    help="Include explicit plan/board ID-alignment candidates; never writes.",
)
@click.option(
    "--json", "as_json", is_flag=True, default=False,
    help="Print the full report as one JSON line instead of the summary.",
)
def consistency(project_id: str, repair_preview: bool, as_json: bool):
    """Check canonical stores and semantic plan/board identifier drift.

    Exits 1 when a finding is above low severity; low advisories are printed only.
    """
    _require_project(project_id)
    from core.engine.consistency_check import check_project

    report = check_project(project_id, projects_root=_get_projects_dir())
    payload: dict[str, object] = {
        "project_id": project_id,
        "ok": report.ok,
        "findings": report.findings,
    }
    if repair_preview:
        payload["repair_preview"] = report.repair_preview
    # Low-severity findings are advisories: printed, but they do not fail the gate.
    blocking = [f for f in report.findings if f.get("severity") != "low"]
    if as_json:
        click.echo(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    else:
        click.echo(f"{project_id}: {'NOT OK' if blocking else 'ok'}, "
                   f"{len(report.findings)} finding(s)")
        for finding in report.findings:
            label = finding.get("direction") or finding.get("check") or "finding"
            ids = finding.get("ids") or finding.get("phases") or []
            suffix = f" {', '.join(map(str, ids[:5]))}" if ids else ""
            click.echo(f"  [{finding.get('severity', '?')}] {label}{suffix}: "
                       f"{finding.get('detail', '')}")
        if report.findings:
            click.echo("Run with --json for the full report.")
    if blocking:
        sys.exit(1)


# ---------------------------------------------------------------------------
# mas decide
# ---------------------------------------------------------------------------

@main.command("decide")
@click.argument("project_id")
@click.option("--value", required=True, help="The decision, stated once.")
@click.option("--rationale", required=True, help="Why this was chosen.")
@click.option("--alternative", "alternatives", multiple=True,
              help="An option considered and not chosen. Repeat for several.")
@click.option("--related-to", "related", multiple=True,
              help="A decision or proposal this one follows from. Repeat for several.")
@click.option("--id", "decision_id", default=None,
              help="Decision id; default is the next numeric id over both stores.")
@click.option("--source", required=True,
              type=click.Choice(["instructor", "master_orchestrator",
                                 "user_authorized_bypass", "measurement"]),
              help="Who ruled.")
@click.option("--unit", default=None, help="The unit this decision rules on.")
@click.option("--supersedes-acceptance", "supersedes", multiple=True,
              help="<criterion-id>[:<remainder still owed>]. Repeat for several.")
@click.option("--criteria-unchanged", is_flag=True,
              help="State that the criteria a related task cites stay as they are.")
def decide(project_id: str, value: str, rationale: str, alternatives: tuple,
           related: tuple, decision_id: str | None, source: str, unit: str | None,
           supersedes: tuple, criteria_unchanged: bool):
    """Record a decision in shared state and decisions/decision_log.yaml together."""
    _require_project(project_id)
    from core.engine.shared_state_manager import SharedStateManager

    entry, result = SharedStateManager(project_id).record_decision(
        value, rationale, list(alternatives), list(related), decision_id=decision_id,
        source=source, unit=unit, supersedes_acceptance=list(supersedes),
        criteria_unchanged=criteria_unchanged, require_source=True,
    )
    if not result:
        click.echo(f"[error] decision not recorded: {result.reason}"
                   + (f". {result.guidance}" if result.guidance else ""), err=True)
        sys.exit(1)
    click.echo(f"[ok] decision {entry['decision_id']} recorded in both stores")
    if result.guidance:
        click.echo(f"[warn] {result.guidance}", err=True)


# ---------------------------------------------------------------------------
# mas approve-plan / mas release-check (release 3: plan approval gate, release check)
# ---------------------------------------------------------------------------

@main.command("approve-plan")
@click.argument("project_id")
@click.option("--decision", "decision_id", required=True,
              help="The decision that approves the plan; it must be in the decision log.")
def approve_plan_cmd(project_id: str, decision_id: str):
    """Mark the execution plan approved, citing the approving decision.

    Writes approval_status, approval_decision and today's date into the plan file and keeps
    every other byte. Standard mode enters execution only on a plan approved this way.
    """
    _require_project(project_id)
    from core.engine.lifecycle_guard import approve_plan, decision_ids_in
    from core.engine.shared_state_manager import SharedStateManager

    sm = SharedStateManager(project_id)
    try:
        path = approve_plan(sm.project_dir, decision_id, decision_ids_in(sm.load(), sm.project_dir))
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"[ok] {path} approved by {decision_id}")


@main.command("release-check")
@click.argument("project_id")
@click.option("--unit", "unit_id", required=True, help="The delivery unit to release.")
@click.option("--commit", required=True, help="The commit to release, in full or short form.")
@click.option("--decision", "decision_id", default=None,
              help="A decision that names every open finding it accepts.")
def release_check_cmd(project_id: str, unit_id: str, commit: str, decision_id: str | None):
    """Read-only: say whether a unit may be released, with every reason it may not.

    Exits 1 when the unit is not on the board, is not approved or released, has an open
    finding no decision accepts, or was reviewed at another commit. It informs the
    release decision and does not replace it.
    """
    _require_project(project_id)
    from core.engine.shared_state_manager import SharedStateManager
    from core.engine.task_board import release_check

    reasons = release_check(project_id, unit_id, commit, decision_id,
                            projects_root=SharedStateManager(project_id).projects_root)
    for reason in reasons:
        click.echo(f"[refused] {reason}")
    if reasons:
        sys.exit(1)
    click.echo(f"[ok] unit {unit_id} may be released at {commit}")


# ---------------------------------------------------------------------------
# mas check-dispatch
# ---------------------------------------------------------------------------

@main.command("check-dispatch")
@click.option("--agent-type", required=True,
              help="Surface agent-type string; hyphen and underscore roster names both map.")
@click.option("--prompt", default="", help="Launch prompt text; '-' reads stdin.")
@click.option("--cwd", default=None, help="Working directory of the launch (default: current).")
@click.option("--surface", default="cli", help="Surface name used in the suggested command.")
@click.option("--json", "as_json", is_flag=True, help="Emit the decision as JSON.")
def check_dispatch_cmd(agent_type: str, prompt: str, cwd: str | None, surface: str, as_json: bool):
    """Decide whether launching a roster agent carries an engine dispatch.

    Exits 2 on a block so a surface's pre-launch hook can refuse the launch."""
    import dataclasses

    from core.engine.dispatch_guard import check_dispatch

    if prompt == "-":
        prompt = sys.stdin.read()
    decision = check_dispatch(agent_type, prompt, cwd or os.getcwd(), os.environ, surface=surface)
    if as_json:
        click.echo(json.dumps(dataclasses.asdict(decision)))
    else:
        click.echo(f"[{decision.verdict}] {decision.reason}")
    if decision.verdict == "block":
        sys.exit(2)


# ---------------------------------------------------------------------------
# mas state
# ---------------------------------------------------------------------------

class _StateGroup(click.Group):
    """`mas state import ...` is a subcommand; any other first word is a project id.

    Keeps `mas state <project> <path>` working as the read command.
    """

    def resolve_command(self, ctx, args):
        if args and args[0] not in self.commands:
            args = ["read", *args]
        return super().resolve_command(ctx, args)


@main.group(cls=_StateGroup)
def state():
    """Read shared state, or import YAML state into SQL authority.

    Example: mas state proj-YYYYMMDD-NNN project_definition.project_goal
             mas state import --from-yaml --all --dry-run
    """


@state.command("read")
@click.argument("project_id")
@click.argument("path")
def state_read(project_id: str, path: str):
    """Read a value from shared state using dot-notation path.

    Example: mas state proj-YYYYMMDD-NNN project_definition.project_goal
    """
    _require_project(project_id)
    from core.engine import readers

    value = readers.state(project_id, [path])[path]

    if value is None:
        click.echo(f"[none] {path} not set")
    else:
        click.echo(yaml.dump({path: value}, default_flow_style=False,
                              allow_unicode=True).strip())


@state.command("import")
@click.argument("project_id", required=False, default=None)
@click.option("--from-yaml", "from_yaml", is_flag=True, default=False,
              help="Required: import shared_state.yaml and the decision file into SQL.")
@click.option("--all", "all_projects", is_flag=True, default=False,
              help="Import every project with a shared_state.yaml.")
@click.option("--dry-run", is_flag=True, default=False,
              help="Report what would be imported without writing.")
@click.option("--backup-dir", default=None, type=click.Path(file_okay=False),
              help="Where the pre-import online backup goes (default: beside the database).")
def state_import(project_id: str | None, from_yaml: bool, all_projects: bool,
                 dry_run: bool, backup_dir: str | None):
    """Import a project's YAML state into SQL authority (idempotent).

    Takes an online backup first, then makes the SQL row authoritative and
    renders the YAML from it. A second import adds nothing.

    Example: mas state import --from-yaml proj-YYYYMMDD-NNN
             mas state import --from-yaml --all --dry-run
    """
    if not from_yaml:
        click.echo("[error] Pass --from-yaml: it is the only import source.", err=True)
        sys.exit(1)
    if bool(project_id) == all_projects:
        click.echo("[error] Give either a PROJECT_ID or --all.", err=True)
        sys.exit(1)
    from core.engine.state_import import format_report, import_projects
    from core.engine.store_guard import StoreConflictError

    try:
        report = import_projects(
            _get_projects_dir(), project_id=project_id, dry_run=dry_run,
            backup_dir=Path(backup_dir) if backup_dir else None)
    except (ValueError, StoreConflictError) as exc:
        click.echo(f"[error] {exc}", err=True)
        sys.exit(1)
    click.echo(format_report(report))
    if report["errors"]:
        sys.exit(1)


@main.group()
def project():
    """Move a project's ownership between machines (one SQLite database per machine)."""


@project.command("handover")
@click.argument("project_id")
def project_handover(project_id: str):
    """Release this machine's ownership and write handover/handover.json (idempotent).

    Run on the owner machine; let Syncthing deliver the project folder, then run
    `mas project import <id>` on the receiving machine.
    """
    from core.engine.project_handover import HandoverError, OwnerMachineError, format_report, handover
    from core.engine.store_guard import StoreConflictError

    try:
        click.echo(format_report(handover(project_id, _get_projects_dir())))
    except (ValueError, HandoverError, OwnerMachineError, StoreConflictError) as exc:
        click.echo(f"[error] {exc}", err=True)
        sys.exit(1)


@project.command("import")
@click.argument("project_id")
def project_import(project_id: str):
    """Take ownership from handover/handover.json: events, state and render in one commit.

    Idempotent: a second run adds nothing.
    """
    from core.engine.project_handover import HandoverError, format_report, import_handover
    from core.engine.store_guard import StoreConflictError

    try:
        click.echo(format_report(import_handover(project_id, _get_projects_dir())))
    except (ValueError, HandoverError, StoreConflictError) as exc:
        click.echo(f"[error] {exc}", err=True)
        sys.exit(1)


@main.command("projects")
def projects_list():
    """List known project ids.

    Example: mas projects
    """
    from core.utils.config import iter_project_dirs

    for path in sorted(iter_project_dirs(projects_root=_get_projects_dir()), key=lambda p: p.name):
        click.echo(path.name)


# ---------------------------------------------------------------------------
# mas pending
# ---------------------------------------------------------------------------

@main.command()
@click.argument("project_id")
@click.option("--expire-older-than", "expire_days", type=click.IntRange(min=1), default=None,
              help="Set status expired, with a reason, on pending handoffs at least "
                   "this many days old. Prints each one; accepted and completed "
                   "handoffs are never touched.")
def pending(project_id: str, expire_days: int | None):
    """List all pending handoffs for a project.

    Example: mas pending proj-YYYYMMDD-NNN
    """
    _require_project(project_id)
    from core.engine.handoff_engine import HandoffEngine
    from core.engine.lifecycle_guard import select_expirable_handoffs
    from core.engine.shared_state_manager import SharedStateManager

    sm = SharedStateManager(project_id)
    engine = HandoffEngine()
    if expire_days is not None:
        reason = f"expired by operator: pending {expire_days}+ days with no answering handoff"
        for h in select_expirable_handoffs(engine.get_all(sm), expire_days):
            hid = h.get("handoff_id") or h.get("id")
            if engine.expire(sm, hid, reason):
                click.echo(f"[expired] {hid} to {h.get('to_agent') or h.get('to')}: {reason}")
    from core.engine import readers

    pending_list = readers.handoffs(project_id, status="pending")

    if not pending_list:
        click.echo("[ok] No pending handoffs.")
        return

    click.echo(f"\n{len(pending_list)} pending handoff(s):")
    for h in pending_list:
        click.echo(
            f"\n  ID      : {h['handoff_id']}"
            f"\n  From    : {h['from_agent']}"
            f"\n  To      : {h['to_agent']}"
            f"\n  Phase   : {h.get('phase', '—')}"
            f"\n  Task    : {h.get('task_description', '—')}"
            f"\n  Created : {h.get('created_at', '—')}"
        )


# ---------------------------------------------------------------------------
# mas snapshot
# ---------------------------------------------------------------------------

@main.command()
@click.argument("project_id")
@click.option("--phase", default="manual",
              help="Phase label for the snapshot filename (default: manual)")
def snapshot(project_id: str, phase: str):
    """Save a timestamped snapshot of shared state.

    Example: mas snapshot proj-YYYYMMDD-NNN --phase pre-planning
    """
    _require_project(project_id)
    from core.engine.shared_state_manager import SharedStateManager

    sm = SharedStateManager(project_id)
    snap_path = sm.snapshot(phase=phase)
    click.echo(f"[ok] Snapshot saved: {snap_path}")


# ---------------------------------------------------------------------------
# mas close
# ---------------------------------------------------------------------------

def _summary_entry(item, fields: tuple[str, ...]) -> str:
    """Render one compact, searchable project-memory entry."""
    if not isinstance(item, dict):
        return str(item).strip()
    if not fields:
        return json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
    values = []
    for field in fields:
        value = item.get(field)
        if value in (None, "", [], {}):
            continue
        if isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
        text = " ".join(str(value).split())
        if text and text not in values:
            values.append(text)
    return " — ".join(values)


def _append_summary_section(
    lines: list[str],
    title: str,
    items,
    fields: tuple[str, ...],
) -> None:
    entries = [_summary_entry(item, fields) for item in (items or [])]
    entries = [entry for entry in entries if entry]
    lines.extend(["", f"## {title}", ""])
    if not entries:
        lines.append("- None recorded.")
        return
    lines.extend(f"- {entry}" for entry in entries)


def _render_project_summary(state: dict, project_id: str, closed_at: str) -> str:
    """Build the provider-neutral memory projection written by ``mas close``."""
    identity = state.get("core_identity", {})
    definition = state.get("project_definition", {})
    workflow = state.get("workflow", {})
    decisions = state.get("decisions", {})
    artifacts = state.get("artifacts", {})
    evaluation = state.get("evaluation", {})

    goal = (
        definition.get("project_goal")
        or definition.get("problem_statement")
        or definition.get("original_brief")
        or "Not recorded."
    )
    goal_text = _summary_entry(goal, ())

    outcome = ""
    for phase in reversed(workflow.get("completed_phases", []) or []):
        if isinstance(phase, dict) and phase.get("outcome"):
            outcome = _summary_entry(phase.get("outcome"), ())
            break
    if not outcome:
        outcome = "Project closed; see final_shared_state.yaml for the complete projection."

    lines = [
        "# Project Summary",
        "",
        f"- project_id: {project_id}",
        f"- closed_at: {closed_at}",
        f"- status: {identity.get('status', 'closed')}",
        f"- mode: {workflow.get('mode', 'not recorded')}",
        f"- target_area: {definition.get('target_area', 'not recorded')}",
        "",
        "## Objective",
        "",
        goal_text,
        "",
        "## Outcome",
        "",
        outcome,
    ]

    _append_summary_section(
        lines,
        "Decisions",
        decisions.get("decision_log"),
        ("decision_id", "description", "value", "rationale", "impact"),
    )
    _append_summary_section(
        lines,
        "Deliverables and artifacts",
        [*(artifacts.get("deliverables") or []), *(artifacts.get("documents") or [])],
        ("artifact_id", "name", "path", "status"),
    )
    _append_summary_section(
        lines,
        "Evaluation findings and approved improvements",
        [
            *(evaluation.get("quality_findings") or []),
            *(evaluation.get("approved_updates") or []),
        ],
        ("finding_id", "description", "finding", "evidence", "recommendation", "status"),
    )
    _append_summary_section(
        lines,
        "Open questions",
        decisions.get("open_questions"),
        ("question_id", "question", "description", "resolution", "status"),
    )
    return "\n".join(lines).rstrip() + "\n"


def _delivery_git(folder: Path, *args: str, stdin: bytes | None = None) -> bytes | None:
    """Read-only git in a delivery tree; None when git cannot answer there."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
    try:
        return subprocess.run(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args],
            cwd=folder, input=stdin, env=env, capture_output=True, timeout=60, check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None


def _is_record_file(path: str) -> bool:
    """A governance file, or a release manifest."""
    *folders, name = path.lower().split("/")
    return "governance" in folders or ("manifest" in name and "release" in path.lower())


def _delivery_manifest(folder: Path) -> list[dict] | None:
    """sha256 of the committed bytes of each record file HEAD holds under `folder`."""
    listing = _delivery_git(folder, "ls-tree", "-r", "-z", "--full-name", "HEAD")
    if listing is None:
        return None
    entries = []
    for line in listing.decode("utf-8", "replace").split("\0"):
        if line:
            meta, path = line.split("\t", 1)
            _, kind, sha = meta.split()
            if kind == "blob" and _is_record_file(path):
                entries.append((path, sha))
    blobs = _delivery_git(folder, "cat-file", "--batch",
                          stdin="".join(f"{sha}\n" for _, sha in entries).encode())
    if blobs is None:
        return None
    manifest, at = [], 0
    for path, _ in entries:
        start = blobs.index(b"\n", at) + 1
        size = int(blobs[at:start].split()[2])
        manifest.append({"path": path,
                         "sha256": hashlib.sha256(blobs[start:start + size]).hexdigest()})
        at = start + size + 1
    return manifest


def _delivery_tree(path: str) -> dict:
    folder = Path(path)
    # None too for a path that is missing or is a file: git cannot run there.
    top = _delivery_git(folder, "rev-parse", "--show-toplevel")
    if top is None:
        return {"path": path, "repository": False}
    head = _delivery_git(folder, "rev-parse", "--verify", "HEAD")
    status = _delivery_git(folder, "status", "--porcelain", "--", ".")
    return {
        "path": path,
        "repository": True,
        "root": top.decode("utf-8", "replace").strip(),
        "commit": head.decode().strip() if head else None,
        "clean": None if status is None else not status.strip(),
        "manifest": _delivery_manifest(folder) if head else [],
    }


def _from_repo_root(path: str) -> str:
    return path if Path(path).is_absolute() else os.path.normpath(REPO_ROOT / path)


_TREES_START = "<!-- delivery-trees recorded by mas close -->"
_TREES_END = "<!-- /delivery-trees -->"
# Whole lines and the heading, so a summary that only quotes a marker is left alone.
_TREES_SECTION = re.compile(
    rf"^{_TREES_START}\r?\n## Delivery trees\r?\n.*?^{_TREES_END}(?=\r?$)", re.M | re.S)


def _record_delivery_trees(summary_path: Path, state: dict, closed_at: str,
                           already_closed: bool) -> list[dict]:
    """Write the commit each delivery tree was closed at into the summary (prop-015).

    The trees are `governed_paths`, plus `target_area` when it is a directory (it is
    otherwise a family label). A relative path is read from the MAS tree's repository
    root, never from the working directory, and recorded as absolute. Closing a closed
    project again keeps the first record.
    """
    text = summary_path.read_bytes().decode("utf-8")
    found = list(_TREES_SECTION.finditer(text))
    if found and already_closed:
        return []
    definition = state.get("project_definition") or {}
    paths = [_from_repo_root(str(p)) for p in definition.get("governed_paths") or [] if p]
    area = str(definition.get("target_area") or "")
    if area and Path(_from_repo_root(area)).is_dir():
        paths.append(_from_repo_root(area))
    trees = [_delivery_tree(p) for p in dict.fromkeys(paths)]
    if not trees:
        return []
    lines = [_TREES_START, "## Delivery trees", "", f"Recorded at {closed_at}."]
    for tree in trees:
        lines += ["", f"- path: {tree['path']}"]
        if not tree["repository"]:
            lines.append("  - not a git repository")
            continue
        clean = {True: "yes", False: "no", None: "unknown"}[tree["clean"]]
        lines += [f"  - root: {tree['root']}",
                  f"  - commit: {tree['commit'] or 'none'}",
                  f"  - clean: {clean}"]
        if tree["manifest"] is None:
            lines.append("  - manifest: unreadable")
        lines += [f"  - {f['sha256']}  {f['path']}" for f in tree["manifest"] or []]
    lines.append(_TREES_END)
    eol = "\r\n" if "\r\n" in text else "\n"
    section = eol.join(lines)
    if found:
        text = text[:found[-1].start()] + section + text[found[-1].end():]
    else:
        text += ("" if text.endswith("\n") else eol) + eol + section + eol
    summary_path.write_bytes(text.encode("utf-8"))
    return trees


@main.command()
@click.argument("project_id")
@click.option("--preflight-only", is_flag=True, default=False,
              help="Report what blocks the close and exit; writes nothing.")
@click.option("--force", is_flag=True, default=False,
              help="Close past the preflight findings; needs --decision.")
@click.option("--decision", "decision_id", default=None,
              help="Decision id that authorises --force; recorded as a close_forced event.")
def close(project_id: str, preflight_only: bool, force: bool, decision_id: str | None):
    """Finalize a project and sync its provider-neutral memory summary.

    The preflight (pending handoffs, old open questions, released units without
    an approvals row, memory_routing.yaml, repair debt, acceptance criteria that
    are missing or neither superseded nor met with evidence, and the required
    intake fields of a project still in intake) must be clear, or
    --force --decision <id> records why it was not.

    For each delivery tree (governed_paths, and target_area when it is a directory)
    the summary and the project_closed event record the repository root, HEAD,
    whether the tree was clean, and the sha256 of its governance and release
    manifest files as committed.

    Example: mas close proj-YYYYMMDD-NNN-mas-run-fixes-db-consolidation
    """
    if force and not decision_id:
        raise click.UsageError("--force needs --decision <decision id>")
    project_dir = _require_project(project_id)
    from core.engine.close_preflight import has_decision, run_preflight
    from core.engine.shared_state_manager import SharedStateManager

    sm = SharedStateManager(project_id)
    state = sm.load()
    if not preflight_only:
        from core.engine.project_handover import OwnerMachineError, assert_owner, delivered_state
        try:
            assert_owner(project_id, delivered_state(sm, state))
        except OwnerMachineError as exc:
            click.echo(f"[error] {exc}", err=True)
            sys.exit(1)

    current_phase = state.get("core_identity", {}).get("current_phase", "")
    current_status = state.get("core_identity", {}).get("status", "active")

    findings = []
    if preflight_only or current_status != "closed":
        findings = run_preflight(project_id, state, project_dir, Path(_get_projects_dir()))
        from core.engine.intake_checker import close_findings
        findings += close_findings(state, project_dir)
    blocking = [f for f in findings if f.blocking]
    if preflight_only:
        for f in findings:
            click.echo(f"[{'blocks' if f.blocking else 'warn'}] {f.condition}: {f.detail}. {f.hint}")
        click.echo("[ok] Preflight clear." if not findings else
                   f"{len(blocking)} blocking finding(s), {len(findings) - len(blocking)} warning(s).")
        sys.exit(1 if blocking else 0)
    forced = bool(force and blocking)
    if force and not has_decision(state, decision_id):
        click.echo(f"[error] --decision {decision_id} is not in the decision log.", err=True)
        sys.exit(1)
    for f in findings:
        if not f.blocking:
            click.echo(f"[warn] Before close: {f.detail}. {f.hint}", err=True)
    if blocking and not forced:
        for f in blocking:
            click.echo(f"[error] Cannot close project with {f.detail}. {f.hint}", err=True)
        click.echo("Close past these with --force --decision <decision id>.", err=True)
        sys.exit(1)
    if current_status != "closed":
        try:
            from core.engine.lifecycle_guard import check_standard_handoff_trace
            trace_result = check_standard_handoff_trace(state)
            if trace_result.blocked:
                for violation in trace_result.violations:
                    click.echo(
                        f"[error] {violation.get('invariant')}: "
                        f"{violation.get('detail', '')}",
                        err=True,
                    )
                sys.exit(1)
        except SystemExit:
            raise
        except Exception as exc:
            click.echo(f"[warn] Pre-close trace check failed: {exc}", err=True)

    if forced:
        from core.engine.event_recorder import EventRecorder
        EventRecorder().record_simple(
            project_id=project_id, actor="master_orchestrator", action_type="close_forced",
            intent=f"Close forced past the preflight under {decision_id}",
            phase=current_phase,
            payload={"decision_id": decision_id,
                     "findings": [{"condition": f.condition, "detail": f.detail}
                                  for f in blocking]},
        )
        click.echo(f"[warn] Closing past {len(blocking)} finding(s) under {decision_id}.", err=True)

    if current_status == "closed":
        click.echo("[info] Project is already closed — ensuring final artifacts and cleanup.")
    else:
        sm.snapshot(current_phase or "pre-close")
        # The phase moves first: if it cannot be committed, nothing has changed.
        if current_phase not in ("closed", ""):
            moved = sm.write("master_orchestrator", "core_identity", "current_phase", "closed",
                             transition={"source": "close"})
            if not moved:
                click.echo(f"[error] {moved.guidance or moved.reason}", err=True)
                sys.exit(1)
            sm.system_append("workflow", "completed_phases", current_phase)
        closed = sm.write("master_orchestrator", "core_identity", "status", "closed")
        if not closed:
            click.echo(f"[error] {closed.guidance or closed.reason}", err=True)
            sys.exit(1)
        click.echo("[ok] Project closed.")

    # Reload state after writes and preserve final human/readable artifacts.
    from core.engine.shared_state_manager import dump_yaml

    state = sm.load()
    closed_at = datetime.now(timezone.utc).isoformat()
    try:
        from core.utils.config import load_config
        storage_cfg = load_config().get("storage", {})
    except Exception:
        storage_cfg = {}
    retention = storage_cfg.get("snapshot_retention", {}) or {}

    if retention.get("write_final_state_copy", True):
        final_state_path = sm.project_dir / "final_shared_state.yaml"
        with final_state_path.open("w", encoding="utf-8") as f:
            dump_yaml(state, f, default_flow_style=False,
                      allow_unicode=True, sort_keys=False)
        click.echo(f"[ok] Final state written: {final_state_path}")

    closed_path = sm.project_dir / "CLOSED.md"
    if not closed_path.exists():
        closed_path.write_text(
            "\n".join([
                "# Project Closed",
                "",
                f"- project_id: {project_id}",
                f"- closed_at: {closed_at}",
                f"- final_phase: {state.get('core_identity', {}).get('current_phase', 'closed')}",
                f"- status: {state.get('core_identity', {}).get('status', 'closed')}",
                "",
            ]),
            encoding="utf-8",
        )
    click.echo(f"[ok] Closure report: {closed_path}")

    # Provider-neutral memory sync: preserve a hand-authored summary when present,
    # otherwise create a compact projection. Embedding the same content in the
    # project_closed event makes it searchable through the shared SQL/FTS path used
    # by Claude, Codex, OpenCode, Copilot, and every other MAS surface.
    summary_path = sm.project_dir / "PROJECT_SUMMARY.md"
    summary_text = ""
    trees: list[dict] = []
    try:
        if not summary_path.exists():
            summary_path.write_text(
                _render_project_summary(state, project_id, closed_at), encoding="utf-8")
        trees = _record_delivery_trees(
            summary_path, state, closed_at, current_status == "closed")
    except Exception as exc:
        click.echo(f"[warn] Project summary not written or delivery trees not recorded: {exc}",
                   err=True)
    # Its own step: a failure above must not empty the summary in the project_closed event.
    try:
        summary_text = summary_path.read_text(encoding="utf-8")
        click.echo(f"[ok] Shared memory summary: {summary_path}")
    except Exception as exc:
        click.echo(f"[warn] Shared memory summary sync failed: {exc}", err=True)
    try:
        from core.engine import standing_rules
        standing_rules.index_project(project_id, sm.project_dir)
    except Exception as exc:
        click.echo(f"[warn] standing rules and routed lessons not indexed: {exc}", err=True)

    # imp-002: surface task-board drift — warn (do not block) when tasks remain
    # in a non-terminal state at close, so evaluation metrics stay honest.
    try:
        from core.engine.task_board import TaskBoard

        _terminal = {"completed", "failed", "cancelled"}
        _open_tasks = [
            t for t in TaskBoard(project_id).list_tasks()
            if str(t.get("status")) not in _terminal
        ]
        if _open_tasks:
            _example = _open_tasks[0]
            click.echo(
                f"[warn] task-board: {len(_open_tasks)} task(s) not in a terminal "
                f"state at close (e.g. {_example.get('task_id')}="
                f"{_example.get('status')}). Reconcile statuses to keep evaluation "
                "metrics accurate.",
                err=True,
            )
    except Exception as exc:
        click.echo(f"[warn] task-board reconciliation check skipped: {exc}", err=True)

    try:
        from core.engine.lifecycle_guard import LifecycleGuard
        guard_result = LifecycleGuard().check_close(sm.project_dir, state)
        for warning in guard_result.warnings:
            click.echo(f"[warn] {warning.get('invariant')}: {warning.get('detail', '')}", err=True)
        # A forced close already carries its decision past the pending-handoff finding, and
        # a closed project got past it: closing again is how a lost event is recorded.
        violations = [v for v in guard_result.violations
                      if not ((forced or current_status == "closed")
                              and v.get("invariant") == "no-close-with-open-handoffs")]
        if violations:
            for violation in violations:
                click.echo(f"[error] {violation.get('invariant')}: {violation}", err=True)
            sys.exit(1)
    except SystemExit:
        raise
    except Exception as exc:
        click.echo(f"[warn] Close invariant check failed: {exc}", err=True)

    # The clean-up and the event are separate steps: a failed clean-up loses no event.
    try:
        from core.engine.event_recorder import EventRecorder
        delete_on_close = retention.get("delete_on_close", True)
        keep_latest = int(retention.get("keep_latest_after_close", 0) or 0)
        deleted = sm.cleanup_snapshots(keep_latest=keep_latest) if delete_on_close else []
        EventRecorder().record_simple(
            project_id=project_id,
            actor="master_orchestrator",
            action_type="snapshots_cleaned",
            intent=f"Cleaned {len(deleted)} snapshot(s) on project close",
            payload={
                "deleted_count": len(deleted),
                "deleted_paths": [str(p) for p in deleted],
                "keep_latest": keep_latest,
            },
        )
        if deleted:
            click.echo(f"[ok] Cleaned {len(deleted)} snapshot(s).")
    except Exception as exc:
        click.echo(f"[warn] Snapshot clean-up failed: {exc}", err=True)

    recorded, cause = "", "the event store refused the write"
    try:
        from core.engine.event_recorder import EventRecorder
        # record_simple returns "" rather than raise when the write fails.
        recorded = EventRecorder().record_simple(
            project_id=project_id,
            actor="master_orchestrator",
            action_type="project_closed",
            intent="Project finalized and closed",
            phase="closed",
            payload={
                "closed_at": closed_at,
                "closed_path": str(closed_path),
                "final_state_path": str(sm.project_dir / "final_shared_state.yaml"),
                "project_summary_path": str(summary_path),
                "project_summary": summary_text,
                **({"delivery_trees": trees} if trees else {}),
            },
        )
    except Exception as exc:
        cause = str(exc)

    try:
        from core.utils.registry_seed import default_db_path, seed
        seed(db_path=default_db_path())
        click.echo("[ok] DB registry re-seeded.")
    except Exception as exc:
        logger.debug("registry re-seed failed (best-effort; close not blocked): %s", exc)

    if not recorded:
        click.echo(
            f"[error] The close is incomplete: the project is closed, but its project_closed "
            f"event was not recorded ({cause}), so the shared memory does not hold "
            f"PROJECT_SUMMARY.md. Run `mas close {project_id}` again to record it.", err=True)
        sys.exit(1)


@main.command("handoff-complete")
@click.argument("project_id")
@click.argument("handoff_id")
@click.option("--by-handoff", default="", help="Id of the handoff that answered it.")
@click.option("--decision", default="", help="Id of the decision that disposes of it.")
@click.option("--reason", required=True, help="Why the handoff is complete.")
def handoff_complete(project_id: str, handoff_id: str, by_handoff: str, decision: str,
                     reason: str):
    """Complete a pending handoff with a link and a reason.

    Never touches an accepted or completed handoff; with a ledger id that
    appears twice, only the pending record changes.

    Example: mas handoff-complete proj-x ho-proj-x-002 --by-handoff ho-proj-x-005 --reason "answered"
    """
    _require_project(project_id)
    from core.engine.close_preflight import complete_handoff
    from core.engine.shared_state_manager import SharedStateManager

    try:
        click.echo(f"[completed] {complete_handoff(SharedStateManager(project_id), handoff_id, reason, by_handoff, decision)}")
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc


# ---------------------------------------------------------------------------
# mas rebuild-state
# ---------------------------------------------------------------------------

@main.command("rebuild-state")
@click.argument("project_id")
@click.option("--limit", default=25, show_default=True,
              help="Number of recent DB events to project into shared state.")
def rebuild_state(project_id: str, limit: int):
    """Rebuild compact working-state projection from DB events and artifacts.

    This preserves the existing shared_state.yaml schema and adds/refreshes
    compact `current` and `recent` projection sections.
    """
    _require_project(project_id)
    from core.engine.shared_state_manager import SharedStateManager
    from core.db import query_project_history, query_events
    import json

    sm = SharedStateManager(project_id)
    state = sm.load()
    ci = state.get("core_identity", {})
    pd = state.get("project_definition", {})
    wf = state.get("workflow", {})
    decisions = state.get("decisions", {})
    artifacts = state.get("artifacts", {})
    execution = state.get("execution", {})

    recent_events = query_project_history(project_id, limit=limit)

    def _payload(row: dict) -> dict:
        try:
            raw = json.loads(row.get("payload") or "{}")
            return raw.get("params", {}).get("inputs", raw)
        except Exception:
            return {}

    skill_rows = query_events(project_id=project_id, action_type="skill_recommended", limit=50)
    required_skills = []
    for row in skill_rows:
        payload = _payload(row)
        if payload.get("required"):
            required_skills.append({
                "skill": payload.get("skill"),
                "rule_id": payload.get("rule_id") or payload.get("rule"),
                "reason": payload.get("reason", ""),
            })

    consult_rows = query_events(project_id=project_id, action_type="consultation_required", limit=50)
    required_consultations = []
    for row in consult_rows:
        payload = _payload(row)
        if not payload.get("satisfied", False):
            required_consultations.append({
                "rule_id": payload.get("rule_id") or _payload(row).get("rule"),
                "decision_type": payload.get("decision_type", ""),
                "consultants": payload.get("consultants", []),
            })

    pending_handoffs = _pending_handoffs_from_state(state)
    state["current"] = {
        "objective": pd.get("project_goal") or pd.get("problem_statement") or "",
        "next_action": "resolve pending handoffs" if pending_handoffs else "continue orchestration",
        "active_agent": wf.get("current_owner", "master_orchestrator"),
        "active_handoffs": pending_handoffs,
        "open_questions": decisions.get("open_questions", []),
        "active_risks": execution.get("delivery_risks", []),
        "required_consultations": required_consultations,
        "required_skills": required_skills,
    }
    state["recent"] = {
        "last_checkpoint": str((_resolve_project_dir(project_id) / "CHECKPOINT.md")),
        "last_decision": (decisions.get("decision_log") or [])[-1] if decisions.get("decision_log") else None,
        "last_artifacts": (artifacts.get("documents") or [])[-5:],
        "last_events": [
            {
                "timestamp": row.get("timestamp"),
                "actor": row.get("agent_id"),
                "action_type": row.get("action_type"),
                "intent": row.get("intent"),
            }
            for row in recent_events[-5:]
        ],
    }
    state.setdefault("_meta", {})["rebuilt_at"] = datetime.now(timezone.utc).isoformat()
    sm._save(state)

    try:
        from core.engine.event_recorder import EventRecorder
        EventRecorder().record_simple(
            project_id=project_id,
            actor="system",
            action_type="shared_state_rebuilt",
            intent="Rebuilt compact shared-state projection from episodic events",
            payload={"event_count": len(recent_events), "limit": limit},
            phase=ci.get("current_phase"),
        )
    except Exception as exc:
        logger.debug("events-command telemetry failed (non-blocking): %s", exc)

    click.echo(f"[ok] Rebuilt shared_state.yaml projection for {project_id}")


# ---------------------------------------------------------------------------
# mas roster
# ---------------------------------------------------------------------------

@main.command()
@click.option("--status", "filter_status", default=None,
              help="Filter by status: active | probation | retired")
def roster(filter_status: str):
    """Show the capability registry summary.

    Example: mas roster
             mas roster --status active
    """
    registry_path = ROOT / "roster" / "registry_index.yaml"
    if not registry_path.exists():
        click.echo("[error] registry_index.yaml not found", err=True)
        sys.exit(1)

    with open(registry_path, encoding="utf-8") as f:
        data = yaml.safe_load(f)

    reg = data.get("registry", {})
    counts = data.get("counts", {})

    click.echo(f"\nRoster Registry  v{reg.get('version', '?')}")
    click.echo(f"Last updated     : {reg.get('last_updated') or '—'}")
    click.echo(f"Active agents    : {counts.get('active_agents', 0)}")
    click.echo(f"Active skills    : {counts.get('active_skills', 0)}")
    click.echo(f"Retired agents   : {counts.get('retired_agents', 0)}")
    click.echo(f"Spawned total    : {counts.get('spawned_total', 0)}")

    agents = reg.get("agents", [])
    if filter_status:
        agents = [a for a in agents if a.get("status") == filter_status]

    if agents:
        click.echo(f"\nAgents ({len(agents)}):")
        for a in agents:
            perf = a.get("performance_score")
            perf_str = f"  score={perf:.1f}" if perf is not None else ""
            click.echo(
                f"  [{a.get('status', '?'):10}] {a['agent_id']}  "
                f"{a.get('trust_tier', '?')}{perf_str}"
            )
    else:
        click.echo("\nNo agents registered yet.")


# ---------------------------------------------------------------------------
# mas events
# ---------------------------------------------------------------------------

@main.command()
@click.argument("project_id")
@click.option("--limit", default=20, show_default=True, help="Max events to show")
@click.option("--action-type", default=None, metavar="TYPE",
              help="Filter by action type (e.g. handoff_created)")
def events(project_id: str, limit: int, action_type: str | None):
    """Show recent agent events for a project.

    Prints the numeric id, the action UUID and, where the event carries one, the
    dispatch id; `mas explain` accepts either id. The last two columns are the
    recipient and id of the handoff, where the event carries them.

    Example: mas events proj-YYYYMMDD-NNN
             mas events proj-YYYYMMDD-NNN --action-type handoff_created --limit 5
    """
    _require_project(project_id)
    from core.engine import readers

    rows = readers.events(project_id, action_type=action_type, limit=limit)

    if not rows:
        click.echo("[ok] No events found.")
        return

    click.echo(f"\nEvents — {project_id}  ({len(rows)} shown)")
    click.echo(f"{'Id':<7} {'Action UUID':<36} {'Dispatch':<9} {'Timestamp':<20} "
               f"{'Actor':<25} {'Action Type':<30} {'Intent':<50} {'To':<25} Handoff")
    click.echo("-" * 230)
    for e in rows:
        ts = str(e.get("timestamp") or e.get("created_at") or "—")[:19]
        actor = str(e.get("agent_id") or "—")[:24]
        atype = str(e.get("action_type") or "—")[:29]
        intent = " ".join(str(e.get("intent") or "").split())[:50]  # one row per event
        handoff, recipient = handoff_of(e)
        dispatch = str(e.get("dispatch_id") or "—")[:8]
        click.echo(f"{e.get('id', '—'):<7} {e.get('action_id') or '—':<36} {dispatch:<9} "
                   f"{ts:<20} {actor:<25} {atype:<30} {intent:<50} "
                   f"{recipient or '—':<25} {handoff or '—'}")


# ---------------------------------------------------------------------------
# mas dispatches, mas decisions
# ---------------------------------------------------------------------------

@main.command("flag-evidence")
@click.argument("project_id")
@click.option("--agent", default="master_orchestrator", show_default=True,
              help="Agent whose probation flag the checks speak to.")
def flag_evidence(project_id: str, agent: str):
    """Run the five checks that withdraw or keep an agent probation flag.

    Read-only. Exit 1 when any check fails, so a flag is withdrawn on data, never on
    the agent's own argument (prop-007).
    """
    project_dir = _require_project(project_id)
    from core.engine import readers
    from core.engine.flag_evidence import format_checks, run_flag_evidence

    try:
        state = readers.state(project_id)
    except LookupError as exc:
        click.echo(f"[error] {exc}", err=True)
        sys.exit(1)
    checks = run_flag_evidence(state, project_dir, agent)
    click.echo(format_checks(checks))
    sys.exit(0 if all(c.passed for c in checks) else 1)


@main.command()
@click.argument("project_id")
@click.option("--agent", default=None, help="Only dispatches served to this agent.")
@click.option("--since", default=None, metavar="ISO_TIME",
              help="Only dispatches at or after this time (e.g. 2026-11-24).")
@click.option("--json", "as_json", is_flag=True, default=False, help="Print full records as JSON.")
def dispatches(project_id: str, agent: str | None, since: str | None, as_json: bool):
    """List a project's dispatches: id, agent, phase, time, route, receipt, handoffs.

    Read-only. `mas log-tokens --dispatch-id` takes the id (or its first 8 characters).

    Example: mas dispatches proj-YYYYMMDD-NNN --agent integration_engineer
    """
    _require_project(project_id)
    from core.engine import readers

    rows = readers.dispatches(project_id, agent=agent, since=since)
    if as_json:
        click.echo(json.dumps(rows, indent=2, default=str))
        return
    if not rows:
        click.echo("[ok] No dispatches found.")
        return
    click.echo(f"\nDispatches — {project_id}  ({len(rows)} shown)")
    click.echo(f"{'Dispatch':<9} {'Agent':<25} {'Phase':<12} {'Timestamp':<20} "
               f"{'Route':<34} {'Receipt':<18} Handoff (served -> answered by)")
    click.echo("-" * 150)
    for d in rows:
        route = f"{d['route'].get('provider') or '—'}/{d['route'].get('model') or '—'}"
        receipt = (d["receipt"] or {}).get("status") or "none"
        pair = f"{d['served_handoff_id'] or '—'} -> {d['handoff_id'] or '—'}"
        click.echo(f"{d['dispatch_id'][:8]:<9} {str(d['agent_id'])[:24]:<25} "
                   f"{str(d['phase'] or '—'):<12} {str(d['timestamp'])[:19]:<20} "
                   f"{route[:33]:<34} {receipt:<18} {pair}")


@main.command()
@click.argument("project_id")
@click.option("--filter", "text", default=None, metavar="TEXT",
              help="Only decisions containing this text (case-insensitive).")
def decisions(project_id: str, text: str | None):
    """Print a project's decision log (read-only).

    Example: mas decisions proj-YYYYMMDD-NNN --filter d-016
    """
    _require_project(project_id)
    from core.engine import readers

    click.echo(yaml.dump(readers.decisions(project_id, text), default_flow_style=False,
                         allow_unicode=True, sort_keys=False).rstrip())


# ---------------------------------------------------------------------------
# mas tokens
# ---------------------------------------------------------------------------

@main.command()
@click.argument("project_id")
def tokens(project_id: str):
    """Show token usage summary for a project.

    Example: mas tokens proj-YYYYMMDD-NNN
    """
    _require_project(project_id)
    from core.db import query_token_usage

    usage = query_token_usage(project_id)
    total      = usage.get("total", 0)
    prompt     = usage.get("total_prompt", 0)
    completion = usage.get("total_completion", 0)
    calls      = usage.get("calls", 0)

    preview_count = usage.get("preview_estimates", 0)
    preview_tokens = usage.get("preview_prompt_tokens", 0)
    click.echo(f"\nToken usage — {project_id}")
    click.echo(f"  Observed calls   : {calls}")
    click.echo(f"  Prompt tokens    : {prompt:,}")
    click.echo(f"  Completion tokens: {completion:,}")
    click.echo(f"  Total tokens     : {total:,}")
    click.echo(f"  Preview estimates: {preview_count}")
    click.echo(f"  Preview tokens   : {preview_tokens:,} (non-billable estimate)")
    cached = usage.get("cached_input_tokens", 0)
    cache_write = usage.get("cache_creation_input_tokens", 0)
    billable = usage.get("billable_input_tokens", 0)
    if cached or cache_write or billable:
        click.echo(f"  Cached input     : {cached:,}")
        click.echo(f"  Cache creation   : {cache_write:,}")
        click.echo(f"  Billable input   : {billable:,} (as reported)")
        click.echo(
            f"  Uncached input   : {usage.get('derived_uncached_input_tokens', 0):,} "
            "(derived: prompt - cached - cache creation)"
        )


# ---------------------------------------------------------------------------
# mas log-tokens — record manual-mode (Claude Code) token usage (ip-drift-004)
# ---------------------------------------------------------------------------

@main.command("log-tokens")
@click.argument("project_id")
@click.option("--agent", default="master_orchestrator", show_default=True,
              help="Agent the tokens are attributed to.")
@click.option("--prompt", "prompt_tokens", type=int, default=0, help="Prompt/input tokens.")
@click.option("--completion", "completion_tokens", type=int, default=0, help="Completion/output tokens.")
@click.option("--cached-input", type=int, default=0,
              help="Provider-reported input tokens served from prompt cache.")
@click.option("--cache-write", type=int, default=0,
              help="Provider-reported input tokens written to prompt cache.")
@click.option("--billable-input", type=int, default=0,
              help="Provider-reported billable input tokens.")
@click.option("--estimate-file", type=click.Path(exists=True), default=None,
              help="Estimate prompt tokens from a text/prompt file (heuristic count).")
@click.option("--note", default="", help="Optional note for the log entry.")
@click.option("--dispatch-id", default=None, metavar="ID",
              help="Dispatch the tokens belong to (full id or first 8 characters; "
                   "see `mas dispatches`).")
def log_tokens(project_id: str, agent: str, prompt_tokens: int,
               completion_tokens: int, cached_input: int, cache_write: int,
               billable_input: int, estimate_file: str | None, note: str,
               dispatch_id: str | None):
    """Record manual-mode (Claude Code) token usage so it isn't counted as zero.

    Manual mode burns real tokens the engine never auto-records (it only tracks tokens
    when it calls the API itself in `mas run`). Log them so `mas tokens` and the
    comms-efficiency metric reflect actual cost.

    Example: mas log-tokens proj-... --prompt 12000 --completion 3000
             mas log-tokens proj-... --estimate-file intake/brief.md --completion 800
    """
    _require_project(project_id)
    from core.db import record_manual_tokens

    if estimate_file:
        from core.utils.token_counter import TokenCounter
        text = Path(estimate_file).read_text(encoding="utf-8", errors="replace")
        prompt_tokens = (prompt_tokens or 0) + TokenCounter().count(text)

    if prompt_tokens <= 0 and completion_tokens <= 0:
        click.echo("[error] Provide --prompt/--completion counts or --estimate-file.", err=True)
        sys.exit(1)

    if dispatch_id:
        from core.engine import readers

        wanted = dispatch_id.strip().lower()
        known = [d for d in readers.dispatches(project_id)
                 if wanted and d["dispatch_id"].lower().startswith(wanted)]
        if len(known) != 1:
            click.echo(f"[error] --dispatch-id '{dispatch_id}' matches "
                       f"{len(known)} dispatch(es) in {project_id}; see `mas dispatches`.",
                       err=True)
            sys.exit(1)
        dispatch_id = known[0]["dispatch_id"]

    from time import perf_counter

    started = perf_counter()
    action_id = record_manual_tokens(
        project_id,
        agent,
        prompt_tokens,
        completion_tokens,
        note,
        measurement_source=(
            "local_token_estimator" if estimate_file else "operator_reported"
        ),
        cached_input_tokens=cached_input,
        cache_creation_input_tokens=cache_write,
        billable_input_tokens=billable_input,
    )
    if dispatch_id:
        from core.utils.log_helpers import tag_event_dispatch

        tag_event_dispatch(action_id, dispatch_id)
    from core.engine.observability import sample_call

    sample_call("log_tokens.manual", project_id=project_id, actor=agent, started=started,
                details={"dispatch_id": dispatch_id, "prompt_tokens": prompt_tokens,
                         "completion_tokens": completion_tokens})
    total = prompt_tokens + completion_tokens
    click.echo(f"[ok] Logged {total:,} manual tokens "
               f"(prompt={prompt_tokens:,}, completion={completion_tokens:,}) to {project_id}.")


# ---------------------------------------------------------------------------
# mas rollup — cross-project aggregation & lineage (ip-audit-001)
# ---------------------------------------------------------------------------

@main.command()
@click.option("--lineage", "show_lineage", is_flag=True, default=False,
              help="Group related projects into families instead of listing each.")
@click.option("--area", "area_filter", default=None, metavar="AREA",
              help="Filter to projects whose target_area contains AREA (substring); "
                   "with --lineage, group by target_area instead of slug family.")
@click.option("--limit", default=30, show_default=True, help="Max rows to show.")
def rollup(show_lineage: bool, area_filter: str | None, limit: int):
    """Aggregate all projects across the event store (cross-project view).

    Without flags: one row per project (area, events, handoffs, decisions, closed?).
    With --lineage: groups related efforts into families so duplicate/sequential
    projects (e.g. the many ml-autograder or data-pipeline runs) surface as one chain.
    With --area <AREA>: filter to projects that touch that repo area (e.g. mas/core/engine).

    Example: mas rollup
             mas rollup --lineage
             mas rollup --area mas/core/engine
    """
    from core.engine.cross_project import rollup as _rollup, lineage as _lineage

    def _matches(area_val: str | None) -> bool:
        if not area_filter:
            return True
        return bool(area_val) and area_filter.lower() in area_val.lower()

    if show_lineage and area_filter:
        # Group projects by target_area (the area-centric view the user asked for).
        rows = [s for s in _rollup() if _matches(s.get("target_area"))]
        by_area: dict[str, list] = {}
        for s in rows:
            by_area.setdefault(s.get("target_area") or "(unset)", []).append(s)
        if not by_area:
            click.echo(f"[ok] No projects with target_area matching '{area_filter}'.")
            return
        click.echo(f"\nProject Rollup by Area — filter '{area_filter}'")
        click.echo(f"{'Area':<32} {'#':>3} {'Closed':>6} {'Events':>7}")
        click.echo("-" * 56)
        for area, items in sorted(by_area.items(), key=lambda kv: -len(kv[1])):
            closed = sum(1 for i in items if i["closed"])
            ev = sum(i["events"] for i in items)
            click.echo(f"{area:<32} {len(items):>3} {closed:>6} {ev:>7}")
        return

    if show_lineage:
        fams = _lineage()[:limit]
        if not fams:
            click.echo("[ok] No projects found.")
            return
        click.echo(f"\nProject Lineage — {len(fams)} families")
        click.echo(f"{'Family':<28} {'#':>3} {'Closed':>6} {'Events':>7}  Chain")
        click.echo("-" * 100)
        for f in fams:
            chain = " -> ".join(f["chain"])
            if len(chain) > 50:
                chain = chain[:47] + "..."
            click.echo(f"{f['family']:<28} {f['count']:>3} {f['closed']:>6} {f['total_events']:>7}  {chain}")
        return

    rows = [s for s in _rollup() if _matches(s.get("target_area"))][:limit]
    if not rows:
        msg = f" matching area '{area_filter}'" if area_filter else ""
        click.echo(f"[ok] No projects found{msg}.")
        return
    title = f"Project Rollup — {len(rows)} projects" + (f" (area ~ '{area_filter}')" if area_filter else "")
    click.echo(f"\n{title}")
    click.echo(f"{'Project':<46} {'Area':<18} {'Events':>6} {'HO':>4} {'Dec':>4} {'Closed':>6}")
    click.echo("-" * 92)
    for s in rows:
        area = (s.get("target_area") or "-")[:17]
        click.echo(
            f"{s['project_id']:<46} {area:<18} {s['events']:>6} {s['handoffs']:>4} "
            f"{s['decisions']:>4} {('yes' if s['closed'] else '-'):>6}"
        )


# ---------------------------------------------------------------------------
# mas reorg — organize project folders into family subfolders (F2b)
# ---------------------------------------------------------------------------

@main.command()
@click.option("--apply", "do_apply", is_flag=True, default=False,
              help="Actually move folders (default is a dry-run preview).")
def reorg(do_apply: bool):
    """Reorganize mas/projects into family subfolders (projects/<family>/<id>/).

    Groups related projects (e.g. all ml-autograder runs) under one folder so related
    work is easy to find. Singletons stay flat. The path resolver handles both layouts,
    so this is safe and reversible. Default is a dry-run; pass --apply to move.

    Example: mas reorg            # preview
             mas reorg --apply     # perform
    """
    from core.engine.cross_project import reorg_projects
    summary = reorg_projects(_get_projects_dir(), dry_run=not do_apply)
    verb = "Would move" if summary["dry_run"] else "Moved"
    click.echo(f"\n{verb} {summary['moves']} project(s) into "
               f"{len(summary['families'])} family folder(s): {', '.join(summary['families'])}")
    for m in summary["detail"]:
        click.echo(f"  {m['project_id']:<48} -> {m['family']}/")
    if summary["dry_run"] and summary["moves"]:
        click.echo("\nRe-run with --apply to perform the move.")


# ---------------------------------------------------------------------------
# mas sync — reconcile manual-mode project state into the queryable event store (P2)
# ---------------------------------------------------------------------------

@main.command()
@click.argument("project_id", required=False, default=None)
@click.option("--dry-run", is_flag=True, default=False,
              help="Show what would be synced without writing.")
def sync(project_id: str | None, dry_run: bool):
    """Repair drift between project state and the queryable stores.

    Two repairs, both idempotent. (1) Missing canonical events (project, phase,
    decision, close) are added to agent_events from the project's state, so
    manual projects appear in `mas rollup` / `mas events`. (2) For a migrated
    project whose rendered files were hand edited, shared_state.yaml and the
    decision file are re-rendered from SQL; the edited files are kept as
    `*.hand-edit-<time>` copies.

    Example: mas sync                 # repair all projects
             mas sync --dry-run        # preview
             mas sync proj-2026... # repair one project
    """
    from core.engine.state_reconciler import (
        active_db_path, describe_owner, foreign_owner, reconcile_all, reconcile_project,
        render_drift, repair_render,
    )
    from core.engine.project_handover import delivered_state
    from core.engine.shared_state_manager import SharedStateManager

    projects_dir = Path(_get_projects_dir())

    def repair_drift(pid: str) -> str | None:
        reason = render_drift(pid, projects_dir)
        if not reason:
            return None
        if dry_run:
            return f"would re-render the files from SQL ({reason})"
        kept = ", ".join(p.name for p in repair_render(pid, projects_dir))
        return f"re-rendered the files from SQL, hand edit kept as {kept}"

    if project_id:
        _require_project(project_id)
        sm = SharedStateManager(project_id)
        state = sm.load()
        owner = foreign_owner(delivered_state(sm, state))
        if owner:
            click.echo(f"[skip] {describe_owner(project_id, owner)}")
            return
        res = reconcile_project(project_id, state, db_path=active_db_path(),
                                 dry_run=dry_run, projects_dir=projects_dir)
        added = res.get("added", 0)
        verb = "would repair" if dry_run else "repaired"
        if added:
            click.echo(f"[ok] {project_id}: {verb}: {'would add' if dry_run else 'added'} "
                       f"{added} missing event(s) {res.get('kinds', [])}")
        drift = repair_drift(project_id)
        if drift:
            click.echo(f"[ok] {project_id}: {verb}: {drift}")
        if not added and not drift:
            click.echo(f"[ok] {project_id}: nothing to repair (0 missing events, "
                       "rendered files match)")
        return

    summary = reconcile_all(db_path=active_db_path(), dry_run=dry_run)
    verb = "Would repair" if dry_run else "Repaired"
    click.echo(f"\n{verb}: {summary['events_added']} missing event(s) across "
               f"{summary['projects_updated']}/{summary['projects_scanned']} project(s)")
    for d in summary["details"]:
        click.echo(f"  {d['project_id']:<48} +{d['added']} {d.get('kinds', [])}")
    for skipped in summary["skipped"]:
        click.echo(f"[skip] {describe_owner(skipped['project_id'], skipped['owner'])}")
    from core.engine.state_import import authority_status
    for pid in authority_status(projects_dir)["drifted"]:
        click.echo(f"  {pid:<48} {repair_drift(pid)}")


# ---------------------------------------------------------------------------
# mas explain
# ---------------------------------------------------------------------------

@main.command()
@click.argument("project_id")
@click.argument("action_id", required=False)
@click.option("--last", "show_last", is_flag=True, default=False,
              help="Explain the most recent event for the project.")
def explain(project_id: str, action_id: str | None, show_last: bool):
    """Show full detail for a single agent event by numeric id or action UUID.

    `mas events` prints both. Example: mas explain proj-YYYYMMDD-NNN 39638
             mas explain proj-YYYYMMDD-NNN abc123def456
             mas explain proj-YYYYMMDD-NNN --last
    """
    _require_project(project_id)
    from core.engine import readers

    if show_last or not action_id:
        rows = readers.events(project_id, limit=1)
    else:
        rows = readers.events(project_id, event_id=action_id)
    event = rows[-1] if rows else None
    if not event:
        click.echo(f"[error] Event '{action_id or 'last'}' not found.", err=True)
        sys.exit(1)

    click.echo(f"\nEvent Detail — {action_id or event.get('id') or 'last'}")
    click.echo("-" * 60)
    for key, value in event.items():
        if isinstance(value, (dict, list)):
            click.echo(f"  {key}:\n{yaml.dump(value, default_flow_style=False, allow_unicode=True).rstrip()}")
        else:
            click.echo(f"  {key}: {value}")


# ---------------------------------------------------------------------------
# mas check-artifacts
# ---------------------------------------------------------------------------

@main.command("check-artifacts")
@click.argument("project_id")
@click.option("--phase", default=None, metavar="PHASE",
              help="Override phase to check (default: current phase from state)")
def check_artifacts(project_id: str, phase: str | None):
    """Check that required phase artifacts exist on disk.

    Example: mas check-artifacts proj-YYYYMMDD-NNN
             mas check-artifacts proj-YYYYMMDD-NNN --phase planning
    """
    _require_project(project_id)
    project_dir = _resolve_project_dir(project_id)

    state = _load_state(project_id)
    current_phase = phase or state.get("core_identity", {}).get("current_phase", "")
    if not current_phase:
        click.echo("[error] Could not determine project phase.", err=True)
        sys.exit(1)

    contracts_path = ROOT / "policies" / "artifact_contracts.yaml"
    if not contracts_path.exists():
        click.echo(f"[warn] artifact_contracts.yaml not found at {contracts_path}")
        return

    with open(contracts_path, encoding="utf-8") as f:
        contracts = yaml.safe_load(f)

    phase_contract = contracts.get("phases", {}).get(current_phase)
    if phase_contract is None:
        click.echo(f"[info] No artifact contract defined for phase '{current_phase}'.")
        return

    required = phase_contract.get("required", [])
    optional = phase_contract.get("optional", [])

    missing = [a for a in required if not (project_dir / a).exists()]
    present = [a for a in required if (project_dir / a).exists()]
    opt_present = [a for a in optional if (project_dir / a).exists()]

    click.echo(f"\nArtifact check — {project_id}  phase={current_phase}")
    click.echo(f"Required : {len(present)}/{len(required)} present")
    for a in present:
        click.echo(f"  [ok]   {a}")
    for a in missing:
        click.echo(f"  [MISS] {a}")
    if opt_present:
        click.echo(f"Optional : {len(opt_present)} found")
        for a in opt_present:
            click.echo(f"  [opt]  {a}")

    if missing:
        click.echo(f"\n[fail] {len(missing)} required artifact(s) missing.")
        sys.exit(1)
    else:
        click.echo("\n[ok] All required artifacts present.")


# ---------------------------------------------------------------------------
# mas check-config
# ---------------------------------------------------------------------------

@main.command("check-config")
def check_config():
    """Validate MAS YAML configuration files (policies, system_config, foundation).

    Example: mas check-config
    """
    checks: list[tuple[str, str, str]] = []

    def add(status: str, name: str, detail: str) -> None:
        checks.append((status, name, detail))

    # System config
    sc_path = ROOT / "system_config.yaml"
    if sc_path.exists():
        try:
            with open(sc_path, encoding="utf-8") as f:
                system_config = yaml.safe_load(f) or {}
            add("ok", "system_config.yaml", str(sc_path))
            try:
                from core.engine.execution_profile_router import ExecutionProfileRouter

                router = ExecutionProfileRouter(system_config)
                catalogs = (system_config.get("llm", {}) or {}).get(
                    "provider_catalogs", {}
                ) or {}
                for catalog_name in catalogs:
                    router.resolve(
                        "catalog_validator",
                        "validation",
                        explicit_profile="standard",
                        provider_catalog=catalog_name,
                    )
                from core.engine.catalog_update import catalog_checks

                for line in catalog_checks(system_config):
                    add(*line)
            except ValueError as exc:
                add("fail", "model_catalog_lifecycle", str(exc))
        except yaml.YAMLError as e:
            add("fail", "system_config.yaml", f"YAML parse error: {e}")
    else:
        add("fail", "system_config.yaml", f"Missing: {sc_path}")

    # Policies
    policies_dir = ROOT / "policies"
    if policies_dir.exists():
        for p in sorted(policies_dir.glob("*.yaml")):
            try:
                with open(p, encoding="utf-8") as f:
                    yaml.safe_load(f)
                add("ok", f"policies/{p.name}", str(p))
            except yaml.YAMLError as e:
                add("fail", f"policies/{p.name}", f"YAML parse error: {e}")
    else:
        add("fail", "policies_dir", f"Missing directory: {policies_dir}")

    # Foundation
    foundation_dir = ROOT / "foundation"
    if foundation_dir.exists():
        for p in sorted(foundation_dir.glob("*.yaml")):
            try:
                with open(p, encoding="utf-8") as f:
                    yaml.safe_load(f)
                add("ok", f"foundation/{p.name}", str(p))
            except yaml.YAMLError as e:
                add("fail", f"foundation/{p.name}", f"YAML parse error: {e}")
    else:
        add("warn", "foundation_dir", f"Missing: {foundation_dir}")

    # Registry
    reg_path = ROOT / "roster" / "registry_index.yaml"
    if reg_path.exists():
        try:
            with open(reg_path, encoding="utf-8") as f:
                data = yaml.safe_load(f)
            agent_count = len(data.get("registry", {}).get("agents", []))
            add("ok", "registry_index.yaml", f"{agent_count} agents registered")
        except yaml.YAMLError as e:
            add("fail", "registry_index.yaml", f"YAML parse error: {e}")
    else:
        add("fail", "registry_index.yaml", f"Missing: {reg_path}")

    status_icons = {"ok": "[ok]", "warn": "[warn]", "fail": "[fail]"}
    ok_count = warn_count = fail_count = 0
    click.echo("\nMAS Config Check")
    for status, name, detail in checks:
        if status == "ok":
            ok_count += 1
        elif status == "warn":
            warn_count += 1
        else:
            fail_count += 1
        click.echo(f"{status_icons.get(status, '[?]')} {name}: {detail}")

    click.echo(f"\nSummary: ok={ok_count} warn={warn_count} fail={fail_count}")
    if fail_count:
        sys.exit(1)


# ---------------------------------------------------------------------------
# mas skill-usage
# ---------------------------------------------------------------------------

@main.command("skill-usage")
@click.argument("project_id")
def skill_usage(project_id: str):
    """Show per-project skill recommendation and invocation history from episodic.db.

    Example: mas skill-usage proj-YYYYMMDD-NNN
    """
    _require_project(project_id)
    from core.db import query_events
    import json

    action_types = [
        "skill_recommended",
        "skill_requested",
        "skill_invoked",
        "skill_completed",
        "skill_skipped",
    ]
    rows = []
    for action_type in action_types:
        rows.extend(query_events(project_id=project_id, action_type=action_type, limit=200))
    rows.sort(key=lambda r: r.get("id", 0))

    if not rows:
        click.echo("[ok] No skill usage events recorded for this project.")
        return

    click.echo(f"\nSkill usage — {project_id}  ({len(rows)} events)")
    click.echo(f"{'Timestamp':<20} {'Actor':<24} {'Event':<20} {'Skill':<22} Detail")
    click.echo("-" * 110)
    for row in rows:
        payload = {}
        try:
            raw = json.loads(row.get("payload") or "{}")
            payload = raw.get("params", {}).get("inputs", raw)
        except Exception:
            payload = {}
        ts = str(row.get("timestamp", "—"))[:19]
        actor = str(row.get("agent_id", "—"))[:23]
        action_type = str(row.get("action_type", "—"))[:19]
        skill = str(payload.get("skill") or payload.get("skill_name") or payload.get("name") or "—")[:21]
        detail = str(payload.get("outcome") or payload.get("reason") or row.get("intent") or "")
        # Show how MAS delivered the text ("inline", "mas_skill"), when it did (IOP-22).
        if payload.get("delivery"):
            detail = f"{detail} ({payload['delivery']})"
        detail = detail[:55]
        click.echo(f"{ts:<20} {actor:<24} {action_type:<20} {skill:<22} {detail}")


# ---------------------------------------------------------------------------
# mas consultation-status
# ---------------------------------------------------------------------------

@main.command("consultation-status")
@click.argument("project_id")
def consultation_status(project_id: str):
    """Show consultation lifecycle state for a project from episodic.db.

    Example: mas consultation-status proj-YYYYMMDD-NNN
    """
    _require_project(project_id)
    from core.db import query_events
    import json

    state = _load_state(project_id)
    consult = state.get("consultation", {})

    requests = consult.get("consultation_requests", [])
    responses = consult.get("consultation_responses", [])
    synthesis = consult.get("synthesis", [])

    def _rows(action_type: str) -> list[dict]:
        return query_events(project_id=project_id, action_type=action_type, limit=100)

    def _payload(row: dict) -> dict:
        try:
            raw = json.loads(row.get("payload") or "{}")
            return raw.get("params", {}).get("inputs", raw)
        except Exception:
            return {}

    required_rows = _rows("consultation_required")
    requested_rows = _rows("consultation_requested")
    response_rows = _rows("consultation_response")
    synthesis_rows = _rows("consultation_synthesis")

    click.echo(f"\nConsultation status — {project_id}")
    click.echo(f"  Required events : {len(required_rows)}")
    click.echo(f"  Requested events: {len(requested_rows)}")
    click.echo(f"  Response events : {len(response_rows)}")
    click.echo(f"  Synthesis events: {len(synthesis_rows)}")
    click.echo(f"  Shared state    : requests={len(requests)} responses={len(responses)} syntheses={len(synthesis)}")

    if not (required_rows or requested_rows or requests):
        click.echo("\n[ok] No consultations initiated or required.")
        return

    if required_rows:
        click.echo("\nRequired consultations:")
        for row in sorted(required_rows, key=lambda r: r.get("id", 0)):
            payload = _payload(row)
            rule = payload.get("rule_id") or "—"
            dtype = payload.get("decision_type") or "—"
            satisfied = payload.get("satisfied", False)
            consultants = ", ".join(payload.get("consultants", [])) or "—"
            click.echo(f"  - {rule}  type={dtype}  satisfied={satisfied}")
            click.echo(f"    consultants: {consultants}")

    if requested_rows:
        click.echo("\nRequested consultations:")
        for row in sorted(requested_rows, key=lambda r: r.get("id", 0)):
            payload = _payload(row)
            rid = payload.get("request_id") or "—"
            dtype = payload.get("decision_type") or "—"
            consultants = ", ".join(payload.get("consultants", [])) or "—"
            click.echo(f"  - {rid}  type={dtype}")
            click.echo(f"    consultants: {consultants}")


# ---------------------------------------------------------------------------
# mas reopen
# ---------------------------------------------------------------------------

@main.command()
@click.argument("project_id")
@click.option("--phase", default="execution",
              help="Phase to reopen into (default: execution)")
@click.option("--reason", default="", help="Reason for reopening the project.")
def reopen(project_id: str, phase: str, reason: str):
    """Reopen a closed project for additional work.

    Sets status back to 'active' and current_phase to the specified phase.
    A standard project reopens into execution only on an approved plan.
    Use with care — reopened projects lose their closed audit trail integrity.

    Example: mas reopen proj-YYYYMMDD-NNN
             mas reopen proj-YYYYMMDD-NNN --phase review
    """
    _require_project(project_id)
    from core.engine.shared_state_manager import SharedStateManager

    sm = SharedStateManager(project_id)
    state = sm.load()
    current_status = state.get("core_identity", {}).get("status", "active")

    if current_status != "closed":
        click.echo(f"[warn] Project is not closed (status={current_status}). No change made.")
        return

    if phase == "execution":
        from core.engine.lifecycle_guard import check_plan_approval

        mode = state.get("workflow", {}).get("mode", "standard")
        gate = check_plan_approval(sm.project_dir, mode, state)
        if gate.blocked:
            for violation in gate.violations:
                click.echo(f"[error] reopen blocked: {violation['invariant']}: "
                           f"{violation['detail']}", err=True)
            sys.exit(1)

    moved = sm.write("master_orchestrator", "core_identity", "current_phase", phase,
                     transition={"source": "reopen", "reason": reason})
    if not moved:
        click.echo(f"[error] {moved.guidance or moved.reason}", err=True)
        sys.exit(1)
    active = sm.write("master_orchestrator", "core_identity", "status", "active")
    if not active:
        click.echo(f"[error] {active.guidance or active.reason}", err=True)
        sys.exit(1)

    try:
        from core.engine.event_recorder import EventRecorder
        EventRecorder().record_simple(
            project_id=project_id,
            actor="master_orchestrator",
            action_type="project_reopened",
            intent=reason or f"Project reopened into phase={phase}",
            phase=phase,
            payload={"reason": reason, "phase": phase},
        )
    except Exception as exc:
        logger.debug("reject event recording failed (non-blocking): %s", exc)

    click.echo(f"[ok] Project reopened: status=active  phase={phase}")
    click.echo("     Note: re-run `mas snapshot` to capture the reopen state.")


# ---------------------------------------------------------------------------
# mas db rebuild-fts
# ---------------------------------------------------------------------------

@db.command("rebuild-fts")
def rebuild_fts():
    """Rebuild the FTS5 index from agent_events (safe to run at any time).

    Example: mas db rebuild-fts
    """
    from core.runtime_config import get_database_backend
    from core.utils.log_helpers import _get_connection
    from core.utils.registry_seed import default_db_path

    backend = get_database_backend()
    if backend["active_provider"] != "sqlite":
        click.echo("[warn] FTS rebuild is only relevant for the SQLite fallback store.")
        return
    path = default_db_path()
    if not Path(path).is_file():
        click.echo(f"[error] rebuild-fts: no store at {path}; nothing was created", err=True)
        sys.exit(1)
    conn = _get_connection(path)
    try:
        conn.execute("INSERT INTO agent_events_fts(agent_events_fts) VALUES ('rebuild')")
        conn.commit()
        count = conn.execute("SELECT COUNT(*) FROM agent_events").fetchone()[0]
        click.echo(f"[ok] FTS5 index rebuilt — {count} rows indexed.")
    except Exception as exc:
        click.echo(f"[error] rebuild-fts failed: {exc}", err=True)
        sys.exit(1)
    finally:
        conn.close()


@db.command("migrate-postgres")
def migrate_postgres():
    """Copy local SQLite events/shared-state/graph tables into configured PostgreSQL."""
    from core.runtime_config import get_database_backend
    from core.db import migrate_sqlite_to_postgres
    from core.adapters.sqlite_shared_state import _normalize_db_path

    backend = get_database_backend()
    postgres_url = backend["url"] if backend["active_provider"] == "postgresql" else ""
    if not postgres_url.startswith("postgres"):
        click.echo(
            "[error] PostgreSQL is not active. Set MAS_DATABASE_PROVIDER=postgresql and MAS_DATABASE_URL first.",
            err=True,
        )
        sys.exit(1)
    try:
        source = Path(_normalize_db_path(backend["fallback_url"]))
        stats = migrate_sqlite_to_postgres(source, postgres_url)
    except Exception as exc:
        click.echo(f"[error] migrate-postgres failed: {exc}", err=True)
        sys.exit(1)
    click.echo(
        "[ok] PostgreSQL migration complete — "
        f"events={stats['agent_events']} shared_states={stats['shared_states']} "
        f"graph_nodes={stats['agent_graph']} graph_edges={stats['agent_graph_edges']}"
    )


# ---------------------------------------------------------------------------
# mas db migrate-graph
# ---------------------------------------------------------------------------

@db.command("migrate-graph")
def migrate_graph():
    """One-time import of legacy global_graph.yaml into agent_graph SQLite tables.

    GraphStore now writes to SQLite directly on every save() — this command is
    only needed to seed the tables from any pre-existing YAML that was written
    before the DB consolidation (proj-007).

    Creates agent_graph and agent_graph_edges tables if they do not exist.
    Migration is idempotent (INSERT OR REPLACE).

    Example:
        mas db migrate-graph
    """
    import yaml as _yaml
    from core.utils.log_helpers import _get_connection
    from core.utils.registry_seed import default_db_path

    # Try mas/global_graph.yaml first, then mas/data/global_graph.yaml (legacy)
    graph_path = ROOT / "global_graph.yaml"
    if not graph_path.exists():
        graph_path = ROOT / "data" / "global_graph.yaml"
    if not graph_path.exists():
        click.echo("[warn] No global_graph.yaml found — nothing to migrate. "
                   "(GraphStore now writes to SQLite directly on every save.)")
        return

    with open(graph_path, encoding="utf-8") as f:
        graph_data = _yaml.safe_load(f) or {}

    nodes = graph_data.get("nodes", [])
    edges = graph_data.get("edges", [])

    store = default_db_path()
    conn = _get_connection(store)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS agent_graph (
                id      TEXT PRIMARY KEY,
                type    TEXT,
                label   TEXT,
                meta    TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS agent_graph_edges (
                id          TEXT PRIMARY KEY,
                source      TEXT,
                target      TEXT,
                relation    TEXT,
                meta        TEXT
            )
        """)

        import json as _json
        node_count = 0
        for node in nodes:
            nid = node.get("id") or node.get("node_id", "")
            if not nid:
                continue
            conn.execute(
                "INSERT OR IGNORE INTO agent_graph(id, type, label, meta) VALUES (?, ?, ?, ?)",
                (nid, node.get("type", ""), node.get("label", nid),
                 _json.dumps({k: v for k, v in node.items() if k not in ("id", "node_id", "type", "label")})),
            )
            node_count += 1

        edge_count = 0
        for edge in edges:
            eid = edge.get("id") or edge.get("edge_id", "")
            if not eid:
                continue
            conn.execute(
                "INSERT OR IGNORE INTO agent_graph_edges(id, source, target, relation, meta) VALUES (?, ?, ?, ?, ?)",
                (eid, edge.get("source", ""), edge.get("target", ""),
                 edge.get("relation", edge.get("type", "")),
                 _json.dumps({k: v for k, v in edge.items()
                              if k not in ("id", "edge_id", "source", "target", "relation", "type")})),
            )
            edge_count += 1

        conn.commit()
        click.echo(f"[ok] Graph migrated — {node_count} nodes, {edge_count} edges written to {store}.")
    except Exception as exc:
        click.echo(f"[error] migrate-graph failed: {exc}", err=True)
        sys.exit(1)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Model catalog, canary, and route-metrics operations
# ---------------------------------------------------------------------------

@main.command("model-catalogs")
@click.option("--update", is_flag=True, default=False,
              help="Refresh dates and versions from the model lists.")
@click.option("--reviewed", is_flag=True, default=False,
              help="With --update NAME: set the date after checking the source page.")
@click.argument("name", required=False, default=None)
def model_catalogs(update: bool, reviewed: bool, name: str | None):
    """List configured model catalogs, or update them with --update [NAME]."""
    if update:
        from core.engine.catalog_update import update_catalogs

        code, report = update_catalogs(name, reviewed)
        click.echo(report)
        sys.exit(code)
    if name or reviewed:
        raise click.ClickException("NAME and --reviewed go with --update")
    from core.engine.execution_profile_router import ExecutionProfileRouter
    from core.utils.config import load_config

    llm = load_config().get("llm", {}) or {}
    catalogs = llm.get("provider_catalogs", {}) or {}
    if not catalogs:
        raise click.ClickException("no provider catalogs are configured")
    router = ExecutionProfileRouter()
    click.echo("catalog      lifecycle  validated   provider   standard model")
    click.echo("-" * 76)
    warnings: list[str] = []
    for name, catalog in sorted(catalogs.items()):
        try:
            route = router.resolve(
                "catalog_validator",
                "validation",
                explicit_profile="standard",
                provider_catalog=name,
            )
        except ValueError as exc:
            raise click.ClickException(f"catalog {name!r}: {exc}") from exc
        click.echo(
            f"{name:<12} {str(catalog.get('lifecycle_state', 'unknown')):<10} "
            f"{str(catalog.get('validated_at', '')):<11} {route.provider:<10} "
            f"{route.family or route.model}"
        )
        warnings.extend(route.warnings)
    for warning in warnings:
        click.echo(f"warning: {warning}")


@main.command("model-canary")
@click.option("--catalog", "catalog_name", default=None,
              help="Configured provider catalog to check.")
@click.option("--all", "all_catalogs", is_flag=True, default=False,
              help="Preview or check every configured provider catalog.")
@click.option("--live", is_flag=True, default=False,
              help="Execute one bounded non-governed provider request.")
def model_canary(catalog_name: str | None, all_catalogs: bool, live: bool):
    """Preview or run an opt-in, credentialed provider canary."""
    from core.engine.model_canary import run_provider_canary
    from core.utils.config import load_config

    catalogs = (load_config().get("llm", {}) or {}).get("provider_catalogs", {}) or {}
    if bool(catalog_name) == bool(all_catalogs):
        raise click.ClickException("select exactly one of --catalog NAME or --all")
    catalog_names = sorted(catalogs) if all_catalogs else [str(catalog_name)]
    missing = [name for name in catalog_names if not isinstance(catalogs.get(name), dict)]
    if missing:
        available = ", ".join(sorted(catalogs)) or "<none>"
        raise click.ClickException(
            f"unknown provider catalog {missing[0]!r}; available: {available}"
        )

    from core.engine import agent_runner
    from core.engine.execution_profile_router import ExecutionProfileRouter
    router = ExecutionProfileRouter()
    results: list[dict] = []
    for name in catalog_names:
        catalog = catalogs[name]
        selection = router.resolve(
            "catalog_validator",
            "validation",
            explicit_profile="standard",
            provider_catalog=name,
        )
        if not live:
            results.append(
                {
                    "catalog": name,
                    "provider": selection.provider,
                    "model": selection.model,
                    "family": selection.family,
                    "approved_candidates": selection.candidates,
                    "status": "preview",
                }
            )
            continue

        selection, route_action_id = router.record_canary_route(name)
        route_selection = selection.to_dict()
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

        results.append(
            run_provider_canary(
                name,
                catalog,
                credential_lookup=lambda env_name: (
                    os.getenv(env_name) if env_name else None
                ),
                invoke=_invoke,
                audit_sink=_audit_sink,
                provider=selection.provider,
                model=selection.model,
                approved_candidates=selection.candidates,
                has_adapter=agent_runner._ADAPTERS.__contains__,
            )
        )
    if not live:
        for result in results:
            click.echo(
                f"[preview] catalog={result['catalog']} "
                f"provider={result['provider']} model={result['family'] or result['model']}; "
                "pass --live to execute the bounded canary"
            )
        return
    payload: object = results if all_catalogs else results[0]
    click.echo(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    # One named catalog must pass. Of several, none may fail and at least one must pass.
    statuses = {result["status"] for result in results}
    if "failed" in statuses or "passed" not in statuses:
        sys.exit(1)


@main.command("route-metrics")
@click.option("--catalog", "provider_catalog", default=None,
              help="Filter by provider catalog.")
@click.option("--profile", default=None,
              type=click.Choice(["reasoning", "standard", "economy"]),
              help="Filter by semantic profile.")
@click.option("--db-path", type=click.Path(path_type=Path), default=None,
              help="Override the SQLite database path.")
def route_metrics(provider_catalog: str | None, profile: str | None, db_path: Path | None):
    """Show privacy-safe aggregate route cost, latency, retry, and quality metrics."""
    from core.db import aggregate_route_telemetry

    kwargs = {"provider_catalog": provider_catalog, "profile": profile}
    if db_path is not None:
        kwargs["db_path"] = db_path
    aggregate = aggregate_route_telemetry(**kwargs)
    click.echo(json.dumps(aggregate, ensure_ascii=False, sort_keys=True))


# ---------------------------------------------------------------------------
# mas run — autonomous orchestration loop
# ---------------------------------------------------------------------------

@main.command()
@click.argument("project_id")
@click.option("--max-steps", default=50, show_default=True,
              help="Hard stop after N agent steps.")
@click.option("--auto", is_flag=True, default=False,
              help="Skip human confirmation at phase boundaries.")
@click.option("--phase", "target_phase", default=None, metavar="PHASE",
              help="Stop after this phase completes (e.g. 'specification').")
@click.option("--profile", "execution_profile", default=None,
              type=click.Choice(["reasoning", "standard", "economy"]),
              help="Explicit semantic profile for every autonomous dispatch.")
@click.option("--model", "model_override", default=None,
              help="Explicit model for every autonomous dispatch (requires --provider).")
@click.option("--provider", "provider_override", default=None,
              help="Explicit provider for every autonomous dispatch (requires --model).")
@click.option("--catalog", "provider_catalog", default=None,
              help="Configured provider catalog for autonomous dispatch.")
def run(
    project_id: str,
    max_steps: int,
    auto: bool,
    target_phase: str | None,
    execution_profile: str | None,
    model_override: str | None,
    provider_override: str | None,
    provider_catalog: str | None,
):
    """Run the autonomous orchestration loop for a project.

    Drives the project through intake -> specification -> planning phases,
    pausing at each phase boundary for human confirmation (unless --auto).
    Integrates consultation and NotebookLM knowledge requests.

    Examples:

    \b
        mas run proj-YYYYMMDD-NNN-my-project
        mas run proj-YYYYMMDD-NNN-my-project --auto --max-steps 10
        mas run proj-YYYYMMDD-NNN-my-project --phase specification
    """
    _require_project(project_id)

    from core.engine.agent_runner import AgentRunner
    from core.engine.orchestration_loop import OrchestrationLoop, LoopConfig, StopReason
    from core.runtime_config import get_database_backend, get_vector_backend

    from core.engine.execution_profile_router import ExecutionProfileRouter
    state = _load_state(project_id)
    initial_phase = state.get("core_identity", {}).get("current_phase", "intake")
    try:
        initial_route = ExecutionProfileRouter().resolve(
            "master_orchestrator",
            initial_phase,
            explicit_profile=execution_profile,
            explicit_model=model_override,
            explicit_provider=provider_override,
            provider_catalog=provider_catalog,
            risk_level=state.get("project_definition", {}).get("risk_classification"),
            live=True,
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    runner = AgentRunner(
        model=initial_route.model,
        provider=initial_route.provider,
        route_selection=initial_route.to_dict(),
    )
    if not runner.available:
        click.echo(
            "[error] Live execution is mandatory, but the selected route is unavailable: "
            f"provider={initial_route.provider} model={initial_route.model}. "
            "Configure that provider's credentials/SDK or compatible endpoint before "
            "running `mas run`.",
            err=True,
        )
        sys.exit(1)

    db_backend = get_database_backend()
    vector_backend = get_vector_backend()

    config = LoopConfig(
        project_id=project_id,
        max_steps=max_steps,
        auto=auto,
        target_phase=target_phase,
        execution_profile=execution_profile,
        model_override=model_override,
        provider_override=provider_override,
        provider_catalog=provider_catalog,
    )

    click.echo(f"\n[mas run] {project_id}")
    if auto:
        click.echo("  mode: auto (phase boundaries skipped)")
    click.echo(
        f"  route: catalog={initial_route.provider_catalog or 'legacy'} "
        f"profile={initial_route.profile} provider={initial_route.provider} "
        f"model={initial_route.model}"
        + (
            f" reasoning_effort={initial_route.reasoning_effort}"
            if initial_route.reasoning_effort
            else ""
        )
    )
    click.echo(f"  storage: db={db_backend['active_provider']} vector={'chromadb' if vector_backend.get('enabled') else 'disabled'}")
    click.echo("")

    loop = OrchestrationLoop(config)
    result = loop.run()

    click.echo(f"\n[mas run] stopped at step {result.stopped_at_step}")
    click.echo(f"  reason : {result.reason.value}")
    click.echo(f"  agent  : {result.last_agent}")
    click.echo(f"  phase  : {result.last_phase}")
    if result.message:
        click.echo(f"  message: {result.message}")

    if result.reason == StopReason.UNANIMOUS_RISK:
        click.echo("\n[GOVERNANCE] Unanimous high-risk — human review required.", err=True)
        sys.exit(2)
    elif result.reason == StopReason.CONSULTATION_REQUIRED:
        click.echo("\n[GOVERNANCE] Required consultation is pending.", err=True)
        sys.exit(2)
    elif result.reason == StopReason.HUMAN_ESCALATION:
        click.echo("\n[GOVERNANCE] Human escalation required.", err=True)
        sys.exit(2)
    elif result.reason == StopReason.ERROR:
        sys.exit(1)


# ---------------------------------------------------------------------------
# mas prompt — assemble the next agent prompt for any manual surface
# ---------------------------------------------------------------------------

@main.command()
@click.argument("project_id")
@click.argument("agent_id", required=False, default=None)
@click.option("--json", "as_json", is_flag=True, default=False,
              help="Emit a structured manual execution envelope as JSON.")
@click.option("--profile", "execution_profile", default=None,
              type=click.Choice(["reasoning", "standard", "economy"]),
              help="Explicit semantic execution profile override.")
@click.option("--model", "model_override", default=None,
              help="Explicit model override (requires --provider).")
@click.option("--provider", "provider_override", default=None,
              help="Explicit provider override (requires --model).")
@click.option("--risk-level", default=None,
              type=click.Choice(["low", "medium", "high", "critical"]),
              help="Risk context used for routing escalation.")
@click.option("--retry-count", default=0, type=click.IntRange(min=0), show_default=True)
@click.option("--enforcement-capability", default=None,
              help="Manual client capability, e.g. recommended or client_enforced.")
@click.option("--surface", default="generic", show_default=True,
              type=click.Choice(
                  ["generic", "claude", "copilot", "codex", "antigravity", "opencode", "local"]
              ),
              help="Manual client surface for provider/model adapter hints.")
@click.option("--catalog", "provider_catalog", default=None,
              help="Provider catalog override (e.g. anthropic, openai, gemini).")
@click.option(
    "--available-model",
    "available_models",
    multiple=True,
    help="Model available in the active client/plan; repeat to constrain routing.",
)
@click.option(
    "--exclude-model",
    "excluded_models",
    multiple=True,
    help="Model excluded by the active client/plan; repeat as needed.",
)
@click.option(
    "--handoff-id",
    "handoff_id",
    default=None,
    help="Pending handoff this dispatch serves (default: the oldest pending one "
         "addressed to the agent). Ingesting against the dispatch completes it.",
)
@click.option(
    "--unit",
    "unit_id",
    default=None,
    help="Delivery unit this dispatch works on: adds every recorded decision that names "
         "the unit or one of its aliases.",
)
@click.option(
    "--mentions",
    "mentions",
    multiple=True,
    help="Another id whose decisions the unit block should list (a test row, an "
         "exemption); repeat as needed. Needs --unit.",
)
@click.option(
    "--reissue",
    is_flag=True,
    help="Replace the open dispatch of this agent and handoff: its receipt is then refused.",
)
@click.option(
    "--preview",
    is_flag=True,
    help="Show the prompt, route and warnings the real call would give now. Writes nothing "
         "and issues no dispatch.",
)
def prompt(
    project_id: str,
    agent_id: str | None,
    as_json: bool,
    execution_profile: str | None,
    model_override: str | None,
    provider_override: str | None,
    risk_level: str | None,
    retry_count: int,
    enforcement_capability: str | None,
    surface: str,
    provider_catalog: str | None,
    available_models: tuple[str, ...],
    excluded_models: tuple[str, ...],
    handoff_id: str | None,
    unit_id: str | None,
    mentions: tuple[str, ...],
    reissue: bool,
    preview: bool,
):
    """Assemble and print the next agent's prompt for manual/provider-neutral mode.

    Use this command to get the governed prompt, run it in Claude Code, Codex,
    ChatGPT, Gemini, Copilot, LM Studio, Ollama, or another LLM surface, then
    apply the model's wire-format reply with `mas ingest`.

    If AGENT_ID is omitted, determines the next agent automatically from state.

    Examples:

    \b
        mas prompt proj-YYYYMMDD-NNN-mas-self-audit
        mas prompt proj-YYYYMMDD-NNN-mas-self-audit inquirer_agent
    """
    if preview and reissue:
        raise click.UsageError("--preview and --reissue exclude each other: a preview "
                               "replaces no dispatch")
    _require_project(project_id)

    state = preview_state(project_id) if preview else _load_state(project_id)

    if agent_id is None:
        from core.engine.orchestration_loop import OrchestrationLoop, LoopConfig
        dummy = LoopConfig(project_id=project_id)
        loop = OrchestrationLoop(dummy)
        agent_id = loop._determine_next_agent(state)
    else:
        from core.engine.agent_ids import normalize_agent_id
        agent_id = normalize_agent_id(agent_id) or agent_id

    from core.engine import prompt_assembler
    if mentions and not unit_id:
        raise click.UsageError("--mentions needs --unit")
    for warning in prompt_assembler.unit_warnings(state, agent_id, unit_id):
        click.echo(f"[warn] {warning}", err=True)
    unit_context = None
    if unit_id:
        unit_context = {prompt_assembler.UNIT_RULINGS_KEY:
                        prompt_assembler.unit_rulings_section(state, unit_id, mentions)}
    from core.engine.execution_profile_router import (
        ExecutionProfileRouter,
        build_manual_envelope,
    )
    router = ExecutionProfileRouter()
    phase = state.get("core_identity", {}).get("current_phase", "")
    effective_risk = (
        risk_level
        or state.get("project_definition", {}).get("risk_classification")
    )
    try:
        selection = router.resolve(
            agent_id,
            phase,
            explicit_profile=execution_profile,
            explicit_model=model_override,
            explicit_provider=provider_override,
            risk_level=effective_risk,
            retry_count=retry_count,
            enforcement_capability=(
                enforcement_capability or router.enforcement_for_surface(surface)
            ),
            surface=surface,
            provider_catalog=provider_catalog,
            available_models=(available_models or None),
            excluded_models=(excluded_models or None),
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    if preview:
        from types import SimpleNamespace
        from core.engine.handoff_engine import HandoffEngine

        try:  # over the state already read: the manager's own load may write
            served_handoff_id = HandoffEngine().serving_handoff(
                SimpleNamespace(load=lambda: state), agent_id, handoff_id)
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
    else:
        served_handoff_id = _serving_handoff(project_id, agent_id, handoff_id)
    open_ids = _open_dispatch_ids(project_id, agent_id, phase, served_handoff_id)
    if open_ids and not reissue and not preview:
        from core.engine.dispatch_lookup import open_dispatch_refusal
        raise click.ClickException(open_dispatch_refusal(agent_id, open_ids))
    from core.engine import prompt_assembler
    assembled_result = _assemble_prompt(
        project_id, agent_id, state, True,
        {**(unit_context or {}), prompt_assembler.SERVED_HANDOFF_KEY: served_handoff_id},
        selection.dispatch_id,
        **({"preview": True} if preview else {}),
    )
    if isinstance(assembled_result, tuple):
        assembled, prompt_metadata = assembled_result
    else:  # Backward-compatible for integrations monkeypatching the helper.
        assembled, prompt_metadata = assembled_result, {}
    if not preview:
        router.record_route_selection(
            project_id,
            selection,
            prompt_metadata=prompt_metadata,
            served_handoff_id=served_handoff_id,
        )
    if open_ids and not preview:
        from core.engine.dispatch_lookup import supersede_dispatches
        supersede_dispatches(project_id, agent_id, phase, open_ids, selection.dispatch_id)
    if as_json:
        envelope = build_manual_envelope(
            project_id,
            agent_id,
            phase,
            assembled,
            selection,
            prompt_metadata=prompt_metadata,
        )
        if preview:
            preview_envelope(envelope, bool(open_ids))
        click.echo(json.dumps(envelope, ensure_ascii=False))
        return
    _emit_prompt(project_id, agent_id, assembled, selection,
                 preview_open=bool(open_ids) if preview else None)


# ---------------------------------------------------------------------------
# mas ingest — the other half of provider-agnostic manual mode (M-c)
# ---------------------------------------------------------------------------

@main.command()
@click.argument("project_id")
@click.option("--agent", "agent_id", default=None,
              help="Acting agent (default: the current phase's next agent).")
@click.option("--response-file", "response_file", default=None,
              help="File with the LLM's raw response (default: read stdin).")
@click.option("--show-prompt/--no-show-prompt", default=True,
              help="After applying, print the next agent prompt (default: yes).")
@click.option("--surface", default="generic", show_default=True,
              type=click.Choice(
                  ["generic", "claude", "copilot", "codex", "antigravity", "opencode", "local"]
              ),
              help="Manual client surface for the automatically selected next route.")
@click.option("--catalog", "provider_catalog", default=None,
              help="Provider catalog for the automatically selected next route.")
@click.option("--dispatch-id", default=None,
              help="Dispatch ID emitted by `mas prompt`.")
@click.option("--reported-provider", default=None,
              help="Provider actually used by the manual client.")
@click.option("--reported-model", default=None,
              help="Model actually reported/used by the manual client.")
@click.option("--provider-request-id", default=None,
              help="Opaque request ID returned by the provider.")
@click.option("--input-tokens", type=click.IntRange(min=0), default=None,
              help="Provider/client-reported input-token count.")
@click.option("--output-tokens", type=click.IntRange(min=0), default=None,
              help="Provider/client-reported output-token count.")
@click.option("--cached-input", type=click.IntRange(min=0), default=None,
              help="Provider/client-reported cached input tokens.")
@click.option("--cache-write", type=click.IntRange(min=0), default=None,
              help="Provider/client-reported cache-creation input tokens.")
@click.option("--billable-input", type=click.IntRange(min=0), default=None,
              help="Provider/client-reported billable input tokens.")
@click.option("--confirm-large", is_flag=True, default=False,
              help="Accept a reported prompt count above the configured bound "
                   "that carries no cached split (needs --note).")
@click.option("--note", default="",
              help="Why a large prompt count is genuine (with --confirm-large).")
@click.option(
    "--verification-source",
    type=click.Choice(["client", "provider", "operator"]),
    default="client",
    show_default=True,
    help="Source of the provider/model claim in the receipt.",
)
def ingest(
    project_id: str,
    agent_id: str | None,
    response_file: str | None,
    show_prompt: bool,
    surface: str,
    provider_catalog: str | None,
    dispatch_id: str | None,
    reported_provider: str | None,
    reported_model: str | None,
    provider_request_id: str | None,
    input_tokens: int | None,
    output_tokens: int | None,
    cached_input: int | None,
    cache_write: int | None,
    billable_input: int | None,
    confirm_large: bool,
    note: str,
    verification_source: str,
):
    """Ingest an LLM response (from ANY provider) and apply it to governed state.

    The provider-agnostic manual loop:  `mas prompt` -> run in any LLM -> `mas ingest`.
    Parses the wire block from the pasted/piped response, records the agent's work as a
    governed handoff, applies the next action (advance phase / delegate / escalate /
    consult / wait), then prints the next prompt so the loop continues.

    Example:

    \b
        mas prompt  proj-... > p.txt        # run p.txt in ChatGPT/Gemini/LM Studio/Claude
        mas ingest  proj-... < reply.txt    # paste that reply back; engine advances
    """
    _require_project(project_id)

    raw = Path(response_file).read_text(encoding="utf-8") if response_file else sys.stdin.read()
    if not raw.strip():
        click.echo("[error] empty response (use --response-file or pipe via stdin)", err=True)
        sys.exit(1)

    from core.engine.manual_loop import apply_ingest
    from core.engine.shared_state_manager import SharedStateManager
    from core.engine.orchestration_loop import OrchestrationLoop, LoopConfig

    receipt = None
    if any(
        value is not None and value != ""
        for value in (
            dispatch_id,
            reported_provider,
            reported_model,
            provider_request_id,
            input_tokens,
            output_tokens,
            cached_input,
            cache_write,
            billable_input,
        )
    ):
        receipt = {
            "dispatch_id": dispatch_id,
            "reported_provider": reported_provider,
            "reported_model": reported_model,
            "provider_request_id": provider_request_id,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cached_input_tokens": cached_input,
            "cache_creation_input_tokens": cache_write,
            "billable_input_tokens": billable_input,
            "verification_source": verification_source,
        }
    try:
        res = apply_ingest(
            project_id,
            raw,
            agent_id,
            dispatch_receipt=receipt,
            confirm_large=confirm_large,
            note=note,
        )
    except Exception as exc:
        click.echo(f"[error] could not record handoff: {exc}", err=True)
        sys.exit(1)

    click.echo(
        f"[ingest] {project_id}  phase={res.phase_before} acting={res.acting_agent} "
        f"status={res.status or '—'} action={res.action}"
    )
    if res.parse_errors:
        click.echo(f"  parse warnings: {', '.join(res.parse_errors)}")
    if res.knowledge_request:
        click.echo(f"  KNOWLEDGE_REQUEST: {res.knowledge_request}")
    if res.dispatch_verification:
        verification = res.dispatch_verification
        click.echo(
            f"  dispatch receipt: {verification.get('status')} "
            f"(required={str(bool(verification.get('required'))).lower()})"
        )
    click.echo(
        f"  recorded handoff {res.handoff_id} "
        f"(decisions={res.decisions} artifacts={res.artifacts})"
    )
    if res.tasks_closed:
        click.echo(f"  tasks completed: {', '.join(res.tasks_closed)}")
    if res.total_tokens:
        verification_status = str(
            (res.dispatch_verification or {}).get("status") or ""
        )
        token_label = (
            "provider-observed tokens"
            if verification_status == "provider_reported"
            else "attested tokens"
            if verification_status in {"client_attested", "operator_attested"}
            else "estimated tokens"
        )
        click.echo(
            f"  {token_label}: prompt={res.prompt_tokens:,} "
            f"completion={res.completion_tokens:,} total={res.total_tokens:,}"
        )
    for warning in res.warnings:
        click.echo(f"[warn] {warning}")

    if res.action == "advance_phase":
        click.echo(f"  phase advanced: {res.phase_before} -> {res.phase_after}")
    elif res.action == "delegate" and res.delegated_to:
        click.echo(f"  delegated to {res.delegated_to} (pending handoff {res.delegation_handoff_id or ''})")
    elif res.action == "delegate" and res.delegate_error:
        click.echo(f"[warn] delegate handoff failed: {res.delegate_error}")
    elif res.action == "escalate":
        click.echo("  ESCALATION required — human decision needed; phase not advanced.")
    elif res.action == "consult":
        click.echo("  CONSULTATION requested — run the consultant panel; phase not advanced.")
    else:
        click.echo(f"  no phase change (action={res.action}).")

    if not show_prompt:
        return

    # Emit the next prompt so the manual loop continues.
    sm = SharedStateManager(project_id)
    loop = OrchestrationLoop(LoopConfig(project_id=project_id))
    state = sm.load()
    cur_phase = state.get("core_identity", {}).get("current_phase", res.phase_after)
    if cur_phase == "closed" or state.get("core_identity", {}).get("status") == "closed":
        click.echo("\n[ingest] project closed — no further prompt.")
        return
    pend = _pending_handoffs_from_state(state)
    if pend:
        nxt = pend[0].get("to_agent") or pend[0].get("to") or loop._determine_next_agent(state)
    else:
        nxt = loop._determine_next_agent(state)
    from core.engine.agent_ids import normalize_agent_id
    nxt = normalize_agent_id(nxt) or nxt
    click.echo(f"\n# NEXT: run this prompt in any LLM, then `mas ingest {project_id}` again\n")
    from core.engine.execution_profile_router import ExecutionProfileRouter
    router = ExecutionProfileRouter()
    try:
        selection = router.resolve(
            nxt,
            cur_phase,
            risk_level=state.get("project_definition", {}).get("risk_classification"),
            surface=surface,
            provider_catalog=provider_catalog,
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    try:
        served_handoff_id = _serving_handoff(project_id, nxt)
    except click.ClickException as exc:
        # The ingest is already committed: warn, and leave the next dispatch to `mas prompt`.
        click.echo(f"[warn] next prompt not served: {exc.message}")
        return
    open_ids = _open_dispatch_ids(project_id, nxt, cur_phase, served_handoff_id)
    if open_ids:
        from core.engine.dispatch_lookup import open_dispatch_refusal
        click.echo(f"[warn] next prompt not served: {open_dispatch_refusal(nxt, open_ids)}")
        return
    from core.engine import prompt_assembler
    for warning in prompt_assembler.unit_warnings(state, nxt, None):
        click.echo(f"[warn] {warning}", err=True)
    assembled_result = _assemble_prompt(
        project_id, nxt, state, True,
        {prompt_assembler.SERVED_HANDOFF_KEY: served_handoff_id}, selection.dispatch_id
    )
    if isinstance(assembled_result, tuple):
        assembled_next, prompt_metadata = assembled_result
    else:
        assembled_next, prompt_metadata = assembled_result, {}
    router.record_route_selection(
        project_id,
        selection,
        prompt_metadata=prompt_metadata,
        served_handoff_id=served_handoff_id,
    )
    _emit_prompt(
        project_id,
        nxt,
        assembled_next,
        selection,
    )


# ---------------------------------------------------------------------------
# mas registry (subgroup)
# ---------------------------------------------------------------------------

_REGISTRY_TABLES = {
    "mas_agents",
    "mas_skills",
    "mas_commands",
    "mas_templates",
    "mas_domains",
    "mas_codebase",
}


@main.group()
def registry():
    """Manage the MAS artifact registry (agents, skills, commands, templates, codebase)."""


@registry.command("seed")
@click.option(
    "--db-path",
    type=click.Path(path_type=Path, dir_okay=False),
    default=None,
    help="Seed an alternate SQLite registry DB (useful for isolated validation).",
)
def registry_seed(db_path: Path | None):
    """Seed all registry tables from the current filesystem state.

    Example: mas registry seed
    """
    try:
        from core.utils.registry_seed import default_db_path, seed
        counts = seed(db_path=db_path or default_db_path())
        for table, n in counts.items():
            click.echo(f"  {table}: {n} rows")
        click.echo("[ok] Registry seeded.")
    except Exception as exc:
        click.echo(f"[error] {exc}", err=True)
        sys.exit(1)


@registry.command("list")
@click.option("--table", default="mas_agents", show_default=True,
              help="Registry table to list.")
def registry_list(table: str):
    """List rows from a registry table.

    Supported tables: mas_agents, mas_skills, mas_commands, mas_templates,
    mas_domains, mas_codebase.

    Example: mas registry list
             mas registry list --table mas_codebase
    """
    if table not in _REGISTRY_TABLES:
        click.echo(
            f"[error] Unknown table '{table}'. "
            f"Supported: {', '.join(sorted(_REGISTRY_TABLES))}",
            err=True,
        )
        sys.exit(1)

    from core.utils.log_helpers import _get_connection
    from core.utils.registry_seed import default_db_path
    conn = _get_connection(default_db_path())
    try:
        rows = conn.execute(f"SELECT * FROM {table}").fetchall()  # noqa: S608
        col_names = [desc[0] for desc in conn.execute(f"SELECT * FROM {table} LIMIT 0").description]  # noqa: S608
    except Exception as exc:
        click.echo(f"[error] {exc}", err=True)
        conn.close()
        sys.exit(1)
    conn.close()

    if not rows:
        click.echo(f"[ok] No rows in {table}.")
        return

    # Select display columns per table
    if table == "mas_agents":
        display_cols = ["agent_id", "tier", "status", "last_score"]
    elif table == "mas_skills":
        display_cols = ["skill_id", "name", "status"]
    elif table == "mas_codebase":
        display_cols = ["file_id", "file_type", "project_id"]
    else:
        display_cols = col_names

    # Build index map: col_name -> position in row tuple
    col_index = {name: i for i, name in enumerate(col_names)}
    valid_cols = [c for c in display_cols if c in col_index]

    # Header
    click.echo(f"\n{table}  ({len(rows)} rows)")
    header = "  ".join(f"{c:<20}" for c in valid_cols)
    click.echo(header)
    click.echo("-" * len(header))

    for row in rows:
        parts = []
        for col in valid_cols:
            val = row[col_index[col]]
            val_str = str(val) if val is not None else ""
            if len(val_str) > 60:
                val_str = val_str[:57] + "..."
            parts.append(f"{val_str:<20}")
        click.echo("  ".join(parts))


# ---------------------------------------------------------------------------
# Entry point guard (for `uv run python core/cli.py`)
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    main()
