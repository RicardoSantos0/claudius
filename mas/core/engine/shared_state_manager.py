"""
Shared State Manager
Single source of truth for any active project.
Enforces access control, mutability, and append-only rules on every write.

Usage as library:
    from core.engine.shared_state_manager import SharedStateManager
    sm = SharedStateManager("proj-YYYYMMDD-NNN")
    sm.initialize(request_id="req-001")

Usage as CLI:
    uv run python mas/core/engine/shared_state_manager.py init --project-id proj-001 --request-id req-001
    uv run python core/shared_state_manager.py read --project-id proj-001 --path core_identity.current_phase
    uv run python core/shared_state_manager.py write --project-id proj-001 --section core_identity --field status --value active --agent master_orchestrator
    uv run python core/shared_state_manager.py append --project-id proj-001 --section decisions --field assumptions --value-json '{"assumption_id":"a-001","stated_by":"master_orchestrator","description":"..."}' --agent master_orchestrator
    uv run python core/shared_state_manager.py approve --project-id proj-001 --section project_definition --field original_brief --agent master_orchestrator
    uv run python core/shared_state_manager.py snapshot --project-id proj-001 --phase intake
    uv run python core/shared_state_manager.py show --project-id proj-001
"""

import copy
import hashlib
import os
import re
import sys
import json
import logging
import shutil
import argparse
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from core.adapters.sqlite_shared_state import StateCommitError
from core.paths import mas_root
from core.engine.access_control import (
    ACCESS_CONTROL, is_authorized, suggest_canonical_path, requires_append_only, is_immutable, is_immutable_after_approval,
    SYSTEM,
)
from core.engine.audit_logger import AuditLogger, get_logger

ROOT = mas_root()
logger = logging.getLogger(__name__)


@dataclass
class WriteResult:
    success: bool
    reason: str = ""
    guidance: str = ""

    def __bool__(self) -> bool:
        return self.success


def _acceptance_label(entry: Any) -> str | None:
    """Identity key for an acceptance criterion: its explicit id/criterion_id, or —
    when it carries neither — the tag before the first ':' of its criterion text
    (e.g. 'AC2b' from 'AC2b: ...'). Lets mark_acceptance_met find label-keyed criteria
    and lets append() reject duplicate-label re-adds (proj-YYYYMMDD-NNN pf-002)."""
    if not isinstance(entry, dict):
        return None
    for key in ("id", "criterion_id"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    criterion = entry.get("criterion")
    if isinstance(criterion, str) and criterion.strip():
        return criterion.split(":", 1)[0].strip()
    return None


def _acceptance_matches(entry: Any, key: str) -> bool:
    """True if `key` identifies this criterion by id, criterion_id, criterion label,
    or full criterion text — so mark_acceptance_met works whether the caller passes
    'ac-001' or 'AC1'."""
    if not isinstance(entry, dict):
        return False
    if key in (entry.get("id"), entry.get("criterion_id")):
        return True
    criterion = entry.get("criterion")
    if isinstance(criterion, str) and criterion.strip():
        return key == criterion.strip() or key == criterion.split(":", 1)[0].strip()
    return False


def _apply_supersession(state: dict, decision: dict) -> str | None:
    """Update the criteria a decision's ``supersedes_acceptance`` names, in ``state``.

    An entry is a criterion id (superseded in whole) or ``{"id", "remainder"}``
    (partial: the remainder is what is still owed). Only status, superseded_by
    and remainder change; the criterion text and its ``met`` flag keep their
    history. Returns an error reason, leaving ``state`` untouched, when an id or
    remainder is empty or an id matches no criterion; None when applied or when the decision carries none.
    """
    named = decision.get("supersedes_acceptance")
    if not named:
        return None
    criteria = state.get("project_definition", {}).get("acceptance_criteria")
    if not isinstance(criteria, list):
        return "supersedes_acceptance_without_criteria"
    updates = []
    entries = [named] if isinstance(named, (str, dict)) else list(named)
    for entry in entries:
        key = entry.get("id") if isinstance(entry, dict) else entry
        blank_remainder = isinstance(entry, dict) and "remainder" in entry and not str(entry["remainder"] or "").strip()
        if not str(key or "").strip() or blank_remainder:
            # Never the whole criterion: the same refusal `mas decide` gives, on every path.
            return f"supersedes_entry_incomplete:{key or ''}"
    for entry in entries:
        key = entry.get("id") if isinstance(entry, dict) else entry
        match = next((c for c in criteria if _acceptance_matches(c, str(key))), None)
        if match is None:
            return f"supersedes_unknown_criterion:{key}"
        remainder = entry.get("remainder") if isinstance(entry, dict) else None
        updates.append((match, remainder))
    by = _decision_ident(decision)
    for criterion, remainder in updates:
        criterion["superseded_by"] = by
        if remainder:
            criterion["status"], criterion["remainder"] = "partial", remainder
        else:
            criterion["status"] = "superseded"
    return None


# field_path -> function returning an item's identity key. append() rejects an item
# whose key already exists in the list, so a keyed record (an acceptance criterion) is
# updated in place rather than silently duplicated.
_KEYED_APPEND_GUARDS: dict[str, Any] = {
    "project_definition.acceptance_criteria": _acceptance_label,
}


# --- ALIAS-FREE YAML (prop-014) ---

class NoAliasDumper(yaml.SafeDumper):
    """SafeDumper that never emits &id/*id anchors.

    Two fields that share one list would otherwise dump as an anchor and an
    alias, and a later hand edit of either breaks the file (22 alias lines in
    one decision log; an alias collision once made it unparseable).
    """

    def ignore_aliases(self, data: Any) -> bool:
        return True


def dump_yaml(data: Any, stream=None, **kwargs: Any):
    """yaml.dump with NoAliasDumper; every state and decision-log write uses it."""
    return yaml.dump(data, stream, Dumper=NoAliasDumper, **kwargs)


def _atomic_dump_yaml(path: Path, data: Any, **kwargs: Any) -> None:
    """Write YAML to a temp file in the same folder, then os.replace it into place.

    A failed write leaves the old file intact and removes the temp file.
    """
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            dump_yaml(data, f, **kwargs)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _decision_ident(decision: Any) -> Any:
    """The id a decision is known by: decision_id, else the legacy id."""
    if isinstance(decision, dict):
        return decision.get("decision_id") or decision.get("id")
    return None


def _max_numeric_decision_id(decisions: Any) -> int:
    """Highest N among ids of the form d-N (named ids such as d-2026-foo are skipped)."""
    highest = 0
    for decision in decisions or []:
        match = re.fullmatch(r"d-(\d{1,6})", str(_decision_ident(decision) or ""))
        if match:
            highest = max(highest, int(match.group(1)))
    return highest


# --- DECISION-RECORD FIELD GATE (p-005) ---

DECISION_LOG_FIELD_PATH = "decisions.decision_log"
SNAPSHOT_KEEP_NEWEST = 10
_SNAPSHOT_NAME = re.compile(r"shared_state_snapshot_(?P<label>.+)_(?P<ts>\d{8}T\d{6})\.yaml")


def decision_field_advisory(item: Any) -> tuple[list[str], str]:
    """Canonical fields a new decision record leaves out, and the advisory to show.

    The names come from metrics_engine.DECISION_QUALITY_FIELDS, the table the
    decision_quality scorer itself reads, so the gate cannot ask for one set of
    fields while the scorer counts another. Returns ([], "") for a complete
    record and for anything that is not a dict.

    Advisory, not blocking: decisions.decision_log is an append-only audit list,
    and a refused write is a lost decision rather than a better one. The record
    is stored as written and the author is told which names the scorer reads.
    """
    if not isinstance(item, dict):
        return [], ""
    from core.engine.metrics_engine import missing_decision_fields

    missing = missing_decision_fields(item)
    no_source = not item.get("source")
    if not missing and not no_source:
        return [], ""
    label = item.get("decision_id") or item.get("id") or "(unidentified)"
    advisory = (
        f"decision {label} recorded without canonical field(s): "
        f"{', '.join(missing)}. decision_quality reads exactly these names, so a "
        f"field spelled otherwise scores zero. Add them while the reasoning is at "
        f"hand: back-filled later they move the score without recording anything "
        f"that was not already decided. The record is stored as written."
    ) if missing else (
        f"decision {label} is stored as written."
    )
    if no_source:
        advisory += (
            f" It names no source: `mas decide --source` takes "
            f"{', '.join(DECISION_SOURCES)}, so a later reader can tell who ruled."
        )
    return missing + (["source"] if no_source else []), advisory


DECISION_SOURCES = ("instructor", "master_orchestrator", "user_authorized_bypass", "measurement")


def parse_supersedes(named: Any) -> list:
    """`id` or `id:remainder` strings to the entries _apply_supersession reads."""
    entries: list = []
    for raw in [named] if isinstance(named, str) else (named or []):
        if isinstance(raw, str) and ":" in raw:
            key, remainder = raw.split(":", 1)
            entries.append({"id": key.strip(), "remainder": remainder.strip()})
        else:
            entries.append(raw.strip() if isinstance(raw, str) else raw)
    return entries


# --- INITIAL STATE FACTORY ---

LITE_PHASES = ("intake", "execution", "closed")
STANDARD_PHASES = (
    "intake", "specification", "planning", "capability_discovery",
    "execution", "review", "evaluation", "improvement", "closed",
)


def create_initial_state(project_id: str, request_id: str,
                         mode: str = "standard") -> dict:
    """
    Build the initial shared state for a new project.

    mode="lite"     → 3-phase lifecycle (intake → execution → closed).
                      No capability discovery, no consultation, no HR handoff.
    mode="standard" → full 9-phase lifecycle (default).
    """
    if mode not in ("standard", "lite"):
        mode = "standard"
    now = datetime.now(timezone.utc).isoformat()
    return {
        "core_identity": {
            "project_id": project_id,
            "request_id": request_id,
            "created_at": now,
            "updated_at": now,
            "current_phase": "intake",
            "status": "active",
        },
        "project_definition": {
            "original_brief": None,
            "clarified_specification": None,
            "project_goal": None,
            "problem_statement": None,
            "scope": {"inclusions": [], "exclusions": []},
            "constraints": [],
            "success_criteria": [],
            "acceptance_criteria": [],
            "risk_classification": None,
            "priority": None,
            "target_area": None,
        },
        "workflow": {
            "mode": mode,
            "active_agents": [],
            "completed_phases": [],
            "pending_assignments": [],
            "current_owner": "master_orchestrator",
            "handoff_history": [],
            "resource_requests": [],
            "resource_allocations": [],
        },
        "decisions": {
            "decision_log": [],
            "assumptions": [],
            "open_questions": [],
            "approvals": [],
            "policy_flags": [],
        },
        "capability": {
            "available_skills_snapshot": [],
            "reuse_candidates": [],
            "capability_gap_certificates": [],
            "spawn_requests": [],
            "spawned_agents": [],
            "verification_results": [],
        },
        "execution": {
            "execution_plan_path": None,
            "milestones": [],
            "tasks": [],
            "resource_requests": [],
            "progress_reports": [],
            "blocker_alerts": [],
            "delivery_risks": [],
        },
        "artifacts": {
            "documents": [],
            "deliverables": [],
            "change_log": [],
        },
        "evaluation": {
            "performance_metrics": [],
            "quality_findings": [],
            "improvement_proposals": [],
            "approved_updates": [],
        },
        "consultation": {
            "consultation_requests": [],
            "consultation_responses": [],
            "synthesis": [],
        },
        "communication": {
            "token_tracking_enabled": True,
            "total_tokens_used": 0,
            "tokens_by_agent": {},
            "tokens_by_phase": {},
            "wire_compliance_rate": None,
            "wire_compliant_count": 0,
            "wire_total_count": 0,
        },
        "_meta": {
            "version": "1.0.0",
            "approved_fields": [],
            "governance_violations": [],
        },
    }


# --- MAIN CLASS ---

@dataclass
class _Stage:
    """Saves, events and extra writes gathered for one migrated commit."""

    state: dict | None = None
    events: list = field(default_factory=list)
    extras: list = field(default_factory=list)
    after: list = field(default_factory=list)


class SharedStateManager:
    """
    Manages shared state for a single project.
    Enforces access control and governance rules on every write.
    """

    def __init__(self, project_id: str,
                 projects_root: Path | None = None,
                 audit_logger: AuditLogger | None = None):
        self.project_id = project_id
        self.projects_root = projects_root or (ROOT / "projects")
        # Resolve to the real dir (supports both flat projects/<id>/ and family-nested
        # projects/<family>/<id>/). For a not-yet-created project this returns the flat
        # path, so `initialize()` still creates projects/<id>/ as before. (F2b)
        try:
            from core.utils.config import resolve_project_dir
            self.project_dir = resolve_project_dir(project_id, projects_root=self.projects_root)
        except Exception:
            self.project_dir = self.projects_root / project_id
        self.state_path = self.project_dir / "shared_state.yaml"
        self.logger = audit_logger or get_logger()
        # Row version from the last SQL load; a migrated commit must still match it.
        self._version: int | None = None
        # Render hash recorded on that row; the files on disk must still match it.
        self._render_hash: str | None = None
        self.adopted_copies: list[Path] = []
        # Handover and import set this False after doing their own owner check.
        self.enforce_owner = True
        self._stage: _Stage | None = None

    # --- LIFECYCLE ---

    def initialize(self, request_id: str, mode: str = "standard") -> None:
        """Create project directory and initialize shared state. Idempotent."""
        self.project_dir.mkdir(parents=True, exist_ok=True)
        if not self.state_path.exists():
            state = create_initial_state(self.project_id, request_id, mode=mode)
            self._save(state)
            self.logger.log(
                "project_initialized",
                project_id=self.project_id,
                request_id=request_id,
                mode=mode,
            )

    def exists(self) -> bool:
        return self.state_path.exists() or self._migrated_row() is not None

    def _migrated_row(self) -> dict | None:
        """The SQL row when this project is migrated (has a render hash), else None."""
        try:
            from core.db import get_shared_state_row
            row = get_shared_state_row(self.project_id)
        except Exception as exc:
            logger.debug("shared-state row lookup failed, treating as unmigrated: %s", exc)
            return None
        return row if row and row["render_hash"] is not None else None

    # --- READ ---

    def load(self) -> dict:
        """Load the shared state: from SQL for a migrated project, else from disk."""
        if self._stage is not None and self._stage.state is not None:
            return copy.deepcopy(self._stage.state)
        self._version = None
        self._render_hash = None
        try:
            from core.runtime_config import get_database_backend
            backend = get_database_backend()
            if backend.get("active_provider") == "postgresql":
                from core.db import get_shared_state
                state = get_shared_state(self.project_id)
                if state:
                    try:
                        with open(self.state_path, "w", encoding="utf-8") as f:
                            dump_yaml(state, f, default_flow_style=False,
                                      allow_unicode=True, sort_keys=False)
                    except Exception as exc:
                        logger.debug("postgres state write-back to disk failed: %s", exc)
                    return state
        except Exception as exc:
            logger.debug("postgres-backend load skipped, falling back to file: %s", exc)
        row = self._migrated_row()
        if row is not None:
            self._version = row["version"]
            self._render_hash = row["render_hash"]
            return row["state"]
        with open(self.state_path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f)

    def read(self, path: str) -> Any:
        """
        Read a value by dot-notation path (e.g. 'core_identity.current_phase').
        Returns None if path not found.
        """
        state = self.load()
        parts = path.split(".")
        node = state
        for part in parts:
            if not isinstance(node, dict) or part not in node:
                return None
            node = node[part]
        return node

    # --- WRITE ---

    def write(self, agent_id: str, section: str, field: str,
              value: Any, transition: dict | None = None) -> WriteResult:
        """
        Write a value to section.field with full governance checks.
        Returns WriteResult(success, reason).

        A change of core_identity.current_phase carries its phase_transition
        event. ``transition`` adds payload keys to that event; its ``actor``
        names who moved the phase when that is not ``agent_id``.
        """
        from core.engine.agent_ids import normalize_agent_id

        agent_id = normalize_agent_id(agent_id) or agent_id
        field_path = f"{section}.{field}"
        state = self.load()

        # 1. Check authorization
        if not is_authorized(agent_id, field_path):
            rejected = self._reject_unknown_path(state, agent_id, field_path)
            if rejected is not None:
                return rejected
            reason = "unauthorized_write"
            self._record_violation(state, agent_id, field_path, reason)
            self.logger.log_violation(agent_id, field_path, self.project_id, reason)
            owners = ", ".join(self.owner_of(field_path)) or "no configured owner"
            return WriteResult(
                False,
                reason,
                f"Use an authorized owner for {field_path}: {owners}.",
            )

        # 2. Check immutability (set-once fields like created_at)
        if is_immutable(field_path):
            current = state.get(section, {}).get(field)
            if current is not None:
                reason = "field_is_immutable"
                self._record_violation(state, agent_id, field_path, reason)
                self.logger.log_violation(agent_id, field_path, self.project_id, reason)
                return WriteResult(
                    False, reason, f"{field_path} is immutable after its first value."
                )

        # 3. Check immutable-after-approval
        if is_immutable_after_approval(field_path):
            approved = state.get("_meta", {}).get("approved_fields", [])
            if field_path in approved:
                reason = "field_is_immutable"
                self._record_violation(state, agent_id, field_path, reason)
                self.logger.log_violation(agent_id, field_path, self.project_id, reason)
                return WriteResult(
                    False, reason, f"{field_path} is immutable after approval."
                )

        # 4. Reject writes to append-only fields (must use append())
        if requires_append_only(field_path):
            reason = "field_is_append_only"
            self._record_violation(state, agent_id, field_path, reason)
            self.logger.log_violation(agent_id, field_path, self.project_id, reason)
            return WriteResult(
                False,
                reason,
                f"Use append() for append-only field {field_path}.",
            )

        # 5. Apply write
        if section not in state:
            state[section] = {}
        event = self._transition_event(agent_id, state, field_path, value, transition)
        state[section][field] = value
        state["core_identity"]["updated_at"] = datetime.now(timezone.utc).isoformat()
        try:
            self._save_with_transition(state, event)
        except StateCommitError as exc:
            return WriteResult(False, "state_commit_failed", str(exc))
        self.logger.log_write(agent_id, field_path, self.project_id, True)

        # 6. Checkpoint after phase transitions (after the commit inside staged())
        if field_path == "core_identity.current_phase":
            if self._stage is None:
                self._write_checkpoint()
            else:
                self._stage.after.append(self._write_checkpoint)

        return WriteResult(True)

    def _write_checkpoint(self) -> None:
        try:
            from core.engine.checkpoint_writer import CheckpointWriter
            CheckpointWriter(self.project_id).write()
        except Exception as exc:
            logger.warning("checkpoint of %s was not regenerated: %s", self.project_id, exc)

    def write_as(self, synthesizing_agent: str, target_agent: str,
                 section: str, field: str, value: Any,
                 mode: str = "claude_code_manual") -> WriteResult:
        """
        Write on behalf of target_agent identity (TP-043 — inline consultant attribution).

        Only permitted in claude_code_manual mode. The synthesizing_agent must own
        the field OR be master_orchestrator. The write is attributed to target_agent
        for governance purposes and logged with source=inline_synthesis.

        Args:
            synthesizing_agent: the agent performing the write (must be master_orchestrator)
            target_agent: the consultant identity being synthesized (e.g., "risk_advisor")
            section: shared state section
            field: field within section
            value: value to write
            mode: must be "claude_code_manual" — raises ValueError otherwise
        """
        from core.engine.agent_ids import normalize_agent_id

        synthesizing_agent = (
            normalize_agent_id(synthesizing_agent) or synthesizing_agent
        )
        target_agent = normalize_agent_id(target_agent) or target_agent
        if mode != "claude_code_manual":
            return WriteResult(False, "write_as_only_permitted_in_claude_code_manual_mode")
        if synthesizing_agent != "master_orchestrator":
            return WriteResult(False, "write_as_only_permitted_for_master_orchestrator")

        field_path = f"{section}.{field}"
        state = self.load()

        if section not in state:
            state[section] = {}

        event = self._transition_event(target_agent, state, field_path, value)
        current = state[section].get(field, [])
        if isinstance(current, list):
            if isinstance(value, list):
                current.extend(value)
            else:
                current.append(value)
            state[section][field] = current
        else:
            state[section][field] = value

        state["core_identity"]["updated_at"] = datetime.now(timezone.utc).isoformat()
        self._save_with_transition(state, event)
        self.logger.log(
            "write_as",
            project_id=self.project_id,
            synthesizing_agent=synthesizing_agent,
            target_agent=target_agent,
            field_path=field_path,
            source="inline_synthesis",
        )
        return WriteResult(True)

    def append(self, agent_id: str, section: str, field: str,
               item: Any) -> WriteResult:
        """
        Append an item to an append-only list field.
        Also works for fields with no mode restriction.
        """
        from core.engine.agent_ids import normalize_agent_id

        agent_id = normalize_agent_id(agent_id) or agent_id
        field_path = f"{section}.{field}"
        state = self.load()

        # 1. Check authorization
        if not is_authorized(agent_id, field_path):
            rejected = self._reject_unknown_path(state, agent_id, field_path)
            if rejected is not None:
                return rejected
            reason = "unauthorized_write"
            self._record_violation(state, agent_id, field_path, reason)
            self.logger.log_violation(agent_id, field_path, self.project_id, reason)
            owners = ", ".join(self.owner_of(field_path)) or "no configured owner"
            return WriteResult(
                False,
                reason,
                f"Use an authorized owner for {field_path}: {owners}.",
            )

        # 2. The field must currently be (or become) a list
        if section not in state:
            state[section] = {}
        current = state[section].get(field, [])
        if current is None:
            current = []
        if not isinstance(current, list):
            return WriteResult(False, "field_is_not_a_list")

        # Keyed-append guard: reject re-adding a record that already exists by key
        # (e.g. an acceptance criterion) so it is updated in place, not duplicated.
        # A silent duplicate here skewed the acceptance_criteria_pass_rate metric to a
        # false 7/13 (proj-YYYYMMDD-NNN pf-002).
        key_fn = _KEYED_APPEND_GUARDS.get(field_path)
        if key_fn is not None:
            new_key = key_fn(item)
            if new_key is not None and new_key in {
                k for k in (key_fn(existing) for existing in current) if k is not None
            }:
                reason = (
                    f"duplicate_keyed_append:{field_path}[{new_key}] — an entry with this "
                    f"key already exists; update it in place (mark_acceptance_met / write) "
                    f"instead of appending a duplicate"
                )
                self.logger.log_violation(agent_id, field_path, self.project_id, reason)
                return WriteResult(False, reason)

        is_decision = field_path == DECISION_LOG_FIELD_PATH
        if is_decision and isinstance(item, dict) and not _decision_ident(item):
            item = {"decision_id": self._next_decision_id(current), **item}

        # prop-008: a decision that supersedes criteria updates them in this same
        # write, so the row, the decision_recorded event and the criteria commit
        # together. The decision write was authorized above; the criteria change
        # is its consequence, so no write right on acceptance_criteria is granted
        # (and only status, superseded_by and remainder can change).
        prior_criteria = copy.deepcopy(
            state.get("project_definition", {}).get("acceptance_criteria"))
        if is_decision and isinstance(item, dict):
            error = _apply_supersession(state, item)
            if error:
                return WriteResult(False, error)

        current.append(item)
        state[section][field] = current
        state["core_identity"]["updated_at"] = datetime.now(timezone.utc).isoformat()
        try:
            in_transaction = self._save(
                state, self._decision_event(agent_id, item, state) if is_decision else None
            )
        except StateCommitError as exc:
            return WriteResult(False, "state_commit_failed", str(exc))
        self.logger.log_write(agent_id, field_path, self.project_id, True)

        # Write-through (prop-014): the decision file and the event ledger change
        # in the same call, so no store waits for a snapshot or a `mas sync`.
        # A migrated project already committed the event with the row and
        # rendered the decision file.
        if is_decision and not in_transaction:
            try:
                self._flush_decisions_to_disk()
            except Exception:
                # Both stores change or neither: undo the appended entry, re-raise.
                current.pop()
                if prior_criteria is not None:
                    state["project_definition"]["acceptance_criteria"] = prior_criteria
                self._save(state)
                raise
            self._record_decision_event(agent_id, item, state)

        # Decision-record field gate (p-005): name the canonical fields a NEW
        # decision leaves out, after the record is safely stored. Existing
        # records are never re-examined, so a project written before the gate
        # still loads, snapshots and closes untouched.
        if field_path == DECISION_LOG_FIELD_PATH:
            missing, advisory = decision_field_advisory(item)
            if missing:
                logger.warning("%s", advisory)
                self.logger.log(
                    "decision_record_incomplete",
                    project_id=self.project_id,
                    agent_id=agent_id,
                    field_path=field_path,
                    decision=str(item.get("decision_id") or item.get("id") or ""),
                    missing_fields=",".join(missing),
                )
                return WriteResult(True, guidance=advisory)

        return WriteResult(True)

    def _decision_log_path(self) -> Path:
        return self.project_dir / "decisions" / "decision_log.yaml"

    def _next_decision_id(self, in_state: list) -> str:
        """Next d-NNN, above the highest numeric id in shared state and on disk."""
        on_disk: Any = []
        if self._decision_log_path().exists():
            # An unreadable file raises: minting from half the data could reuse an id.
            with open(self._decision_log_path(), encoding="utf-8") as f:
                on_disk = yaml.safe_load(f)
        if not isinstance(on_disk, list):
            on_disk = []
        highest = max(
            _max_numeric_decision_id(in_state), _max_numeric_decision_id(on_disk)
        )
        return f"d-{highest + 1:03d}"

    def record_decision(
        self,
        value: str,
        rationale: str,
        alternatives_considered: list[str],
        related_to: list[str],
        decision_id: str | None = None,
        agent_id: str = "master_orchestrator",
        *,
        source: str | None = None,
        unit: str | None = None,
        supersedes_acceptance: Any = None,
        criteria_unchanged: bool = False,
        require_source: bool = False,
    ) -> tuple[dict, WriteResult]:
        """Record one decision through the engine: the documented write path.

        Shared by `mas decide` and the `mas_decide` MCP tool so both land the same
        record in both stores. Returns (entry, WriteResult); on success the id is
        the one given or the next free numeric id.

        prop-20261130-001-004: with `require_source` (both surfaces) a decision
        names who ruled; a task named in `related_to` that cites criteria still
        open needs `supersedes_acceptance` or `criteria_unchanged`. Every refusal
        comes before the first write.
        """
        state = self.load()
        supersedes = parse_supersedes(supersedes_acceptance)
        refusal = self._decision_refusal(
            state, source, require_source, supersedes, criteria_unchanged, related_to)
        if refusal is not None:
            return {}, refusal
        phase = state.get("core_identity", {}).get("current_phase")
        in_state = state.get("decisions", {}).get("decision_log", []) or []
        warning = None
        if not criteria_unchanged:  # read before the write changes the criteria
            warning = self._criteria_warning(state, supersedes, related_to)
        entry = {
            "decision_id": decision_id or self._next_decision_id(in_state),
            "value": value,
            "rationale": rationale,
            "alternatives_considered": list(alternatives_considered),
            "related_to": list(related_to),
            "phase": phase,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        if source:
            entry["source"] = source
        if unit:
            entry["unit"] = unit
        if supersedes:
            entry["supersedes_acceptance"] = supersedes
        if criteria_unchanged:
            entry["criteria_unchanged"] = True
        result = self.append(agent_id, "decisions", "decision_log", entry)
        if result and warning:
            result.guidance = f"{warning} {result.guidance}".strip()
        return entry, result

    def _decision_refusal(self, state: dict, source: str | None, require_source: bool,
                          supersedes: list, criteria_unchanged: bool,
                          related_to: list[str]) -> WriteResult | None:
        """The reason `mas decide` refuses a decision before writing it, or None."""
        listed = ", ".join(DECISION_SOURCES)
        for entry in supersedes:
            key = entry.get("id") if isinstance(entry, dict) else entry
            blank_remainder = isinstance(entry, dict) and "remainder" in entry and not entry["remainder"]
            if not str(key or "").strip() or blank_remainder:
                return WriteResult(
                    False, f"supersedes_entry_incomplete:{key or ''}",
                    "--supersedes-acceptance takes <id> or <id>:<remainder still owed>; "
                    "an empty id or an empty remainder is refused, not read as the whole criterion.")
        if source and source not in DECISION_SOURCES:
            return WriteResult(False, f"unknown_decision_source:{source}", f"source is one of {listed}.")
        if require_source and not source:
            return WriteResult(False, "decision_source_required", f"name who ruled: {listed}.")
        if supersedes and criteria_unchanged:
            return WriteResult(False, "supersedes_and_unchanged_conflict",
                               "a decision either supersedes criteria or leaves them unchanged.")
        if supersedes or criteria_unchanged:
            return None
        try:
            open_cited = self._open_criteria_cited_by(state, related_to)
        except Exception:
            return None  # the decision is recorded with the warning of _criteria_warning
        if open_cited:
            return WriteResult(
                False, "criteria_not_addressed:" + ",".join(open_cited),
                f"task(s) named in related_to cite {', '.join(open_cited)}: pass "
                "--supersedes-acceptance <id>[:<remainder>] for those the decision changes, "
                "or --criteria-unchanged.")
        return None

    def _criteria_warning(self, state: dict, supersedes: list,
                          related_to: list[str]) -> str | None:
        """What `mas decide` must say about the cited criteria while still recording."""
        try:
            cited = self._open_criteria_cited_by(state, related_to)
        except Exception as exc:
            return ("the task board cannot be read, so the criteria the related tasks cite "
                    f"were not checked: {' '.join(str(exc).split())}.")
        if not supersedes or not cited:
            return None
        named = [e.get("id") if isinstance(e, dict) else e for e in supersedes]
        criteria = state.get("project_definition", {}).get("acceptance_criteria") or []
        for criterion in criteria:
            if (any(_acceptance_matches(criterion, str(n)) for n in named)
                    and any(_acceptance_matches(criterion, c) for c in cited)):
                return None
        return (f"the related tasks cite {', '.join(cited)} and --supersedes-acceptance "
                "names none of them.")

    def _open_criteria_cited_by(self, state: dict, related_to: list[str]) -> list[str]:
        """Criteria still in force that the tasks named in `related_to` cite."""
        tasks = {str(r) for r in related_to}
        if not tasks:
            return []
        from core.engine.task_board import TaskBoard

        board = TaskBoard(self.project_id, projects_root=self.projects_root)
        rows = [t for t in (board.get_task(t) for t in sorted(tasks)) if t]
        criteria = state.get("project_definition", {}).get("acceptance_criteria")
        if not isinstance(criteria, list):
            return []
        cited: list[str] = []
        for row in rows:
            for ref in row.get("acceptance_criteria") or []:
                key = str(ref.get("id") if isinstance(ref, dict) else ref)
                match = next((c for c in criteria if _acceptance_matches(c, key)), None)
                if (match is not None and match.get("status") != "superseded"
                        and key not in cited):
                    cited.append(key)
        return cited

    def _decision_event(self, agent_id: str, decision: Any, state: dict) -> dict:
        """The decision_recorded event, under the key `mas sync` uses, as append_event keywords."""
        from core.engine.state_reconciler import _decision_key

        payload = {"reconcile_key": _decision_key(decision), "decision": decision,
                   "actor": agent_id}
        phase = state.get("core_identity", {}).get("current_phase")
        if phase is not None:
            payload["phase"] = phase
        return {"agent_id": agent_id, "action_type": "decision_recorded",
                "intent": f"Decision {_decision_ident(decision) or '(unidentified)'}",
                "payload": payload}

    def _record_decision_event(self, agent_id: str, decision: Any, state: dict) -> None:
        """Append decision_recorded under the key `mas sync` uses, so sync adds none."""
        try:
            from core.engine.event_recorder import EventRecorder
            from core.engine.state_reconciler import _decision_key

            EventRecorder().record_simple(
                project_id=self.project_id,
                actor=agent_id,
                action_type="decision_recorded",
                intent=f"Decision {_decision_ident(decision) or '(unidentified)'}",
                phase=state.get("core_identity", {}).get("current_phase"),
                payload={"reconcile_key": _decision_key(decision), "decision": decision},
            )
        except Exception as exc:
            logger.debug("decision event recording failed (non-blocking): %s", exc)

    def _transition_event(self, agent_id: str, state: dict, field_path: str, value: Any,
                          transition: dict | None = None) -> dict | None:
        """The phase_transition event of this write, or None when no phase moves."""
        before = state.get("core_identity", {}).get("current_phase")
        if field_path != "core_identity.current_phase" or value == before:
            return None
        extra = dict(transition or {})
        actor = extra.pop("actor", agent_id)
        # `mas sync` recognises the event by from_phase, so it adds none.
        payload = {**extra, "from_phase": before, "to_phase": value,
                   "phase": value, "actor": actor}
        return {"agent_id": actor, "action_type": "phase_transition",
                "intent": f"Phase transition: {before} -> {value}", "payload": payload}

    def _save_with_transition(self, state: dict, event: dict | None) -> None:
        """Save; an unmigrated project records the phase event after the write."""
        if self._save(state, event) or not event:
            return
        try:
            from core.engine.event_recorder import EventRecorder

            EventRecorder().record_simple(
                project_id=self.project_id,
                actor=event["agent_id"],
                action_type=event["action_type"],
                intent=event["intent"],
                phase=event["payload"]["phase"],
                payload=event["payload"],
            )
        except Exception as exc:
            logger.warning("phase event of %s was not recorded: %s", self.project_id, exc)

    def system_append(self, section: str, field: str, item: Any) -> WriteResult:
        """Internal system append — bypasses agent authorization check for system-owned fields."""
        return self.append(SYSTEM, section, field, item)

    def system_increment_wire_compliance(self, compliant: bool) -> None:
        """
        Increment wire compliance counters in communication section.
        Best-effort — never raises. Called by HandoffEngine after each create().
        """
        try:
            state = self.load()
            comm = state.setdefault("communication", {})
            comm["wire_total_count"] = comm.get("wire_total_count", 0) + 1
            if compliant:
                comm["wire_compliant_count"] = comm.get("wire_compliant_count", 0) + 1
            total = comm["wire_total_count"]
            comm["wire_compliance_rate"] = round(
                comm["wire_compliant_count"] / total, 4
            ) if total > 0 else None
            self._save(state)
        except Exception as exc:
            logger.debug("wire-compliance counter update failed (non-blocking): %s", exc)

    def system_add_tokens(
        self,
        agent_id: str,
        phase: str,
        *,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        cached_input_tokens: int = 0,
    ) -> None:
        """Add estimated token usage to communication counters.

        Best-effort telemetry for manual mode and provider paths where exact
        usage is unavailable. Totals are intentionally additive because a prompt
        can be assembled separately from a later response ingestion.

        ``total_tokens`` (IP-3) lets callers record a usage report that only
        carries a total (e.g. a subagent's reported ``subagent_tokens``) without
        a prompt/completion split: it is used as the total when prompt+completion
        sum to zero.
        """
        try:
            prompt = max(0, int(prompt_tokens or 0))
            completion = max(0, int(completion_tokens or 0))
            total = prompt + completion
            if total <= 0:
                total = max(0, int(total_tokens or 0))
            cached = max(0, int(cached_input_tokens or 0))
            if total <= 0 and cached <= 0:
                return

            state = self.load()
            comm = state.setdefault("communication", {})
            if total > 0:
                comm["total_tokens_used"] = int(comm.get("total_tokens_used", 0) or 0) + total

                by_agent = comm.setdefault("tokens_by_agent", {})
                by_agent[agent_id] = int(by_agent.get(agent_id, 0) or 0) + total

                by_phase = comm.setdefault("tokens_by_phase", {})
                phase_key = phase or "unknown"
                by_phase[phase_key] = int(by_phase.get(phase_key, 0) or 0) + total
            if cached > 0:
                comm["cached_input_tokens"] = int(comm.get("cached_input_tokens", 0) or 0) + cached

            state["core_identity"]["updated_at"] = datetime.now(timezone.utc).isoformat()
            self._save(state)
        except Exception as exc:
            logger.debug("token counter update failed (non-blocking): %s", exc)

    # --- APPROVAL ---

    def approve(self, agent_id: str, section: str, field: str) -> WriteResult:
        """
        Mark a field as approved. After this, immutable_after_approval fields
        cannot be changed.
        Only master_orchestrator can approve fields.
        """
        from core.engine.agent_ids import normalize_agent_id

        agent_id = normalize_agent_id(agent_id) or agent_id
        if agent_id != "master_orchestrator":
            return WriteResult(False, "only_master_can_approve")
        field_path = f"{section}.{field}"
        state = self.load()
        meta = state.setdefault("_meta", {})
        approved = meta.setdefault("approved_fields", [])
        if field_path not in approved:
            approved.append(field_path)
        state["core_identity"]["updated_at"] = datetime.now(timezone.utc).isoformat()
        self._save(state)
        self.logger.log("field_approved", agent_id=agent_id,
                        field_path=field_path, project_id=self.project_id)
        return WriteResult(True)

    def mark_acceptance_met(self, agent_id: str, criterion_id: str,
                            met: bool = True, evidence: str | None = None) -> WriteResult:
        """Update only the met/evidence of an existing acceptance criterion.

        Permitted even after project_definition.acceptance_criteria is approved:
        the criterion *text* stays immutable (scope lock preserved), but its
        delivery-verification status can be recorded so goal_achievement and
        acceptance_criteria_pass_rate can be scored after delivery. (prop-008-002)
        """
        from core.engine.agent_ids import normalize_agent_id

        agent_id = normalize_agent_id(agent_id) or agent_id
        field_path = "project_definition.acceptance_criteria"
        state = self.load()

        if not is_authorized(agent_id, field_path):
            reason = "unauthorized_write"
            self._record_violation(state, agent_id, field_path, reason)
            self.logger.log_violation(agent_id, field_path, self.project_id, reason)
            owners = ", ".join(self.owner_of(field_path)) or "no configured owner"
            return WriteResult(
                False,
                reason,
                f"Use an authorized owner for {field_path}: {owners}.",
            )

        criteria = state.get("project_definition", {}).get("acceptance_criteria")
        if not isinstance(criteria, list):
            return WriteResult(False, "acceptance_criteria_not_a_list")

        matched = None
        for c in criteria:
            if _acceptance_matches(c, criterion_id):
                c["met"] = met
                if evidence is not None:
                    c["evidence"] = evidence
                matched = c
                break
        if matched is None:
            return WriteResult(False, "criterion_not_found")

        state["project_definition"]["acceptance_criteria"] = criteria
        state["core_identity"]["updated_at"] = datetime.now(timezone.utc).isoformat()
        self._save(state)
        self.logger.log_write(agent_id, f"{field_path}:{criterion_id}", self.project_id, True)
        return WriteResult(True)

    # --- SNAPSHOT ---

    def snapshot(self, phase: str) -> Path:
        """Save a copy of current state as a phase snapshot.

        Inside ``staged()`` the copy is taken now and written once the commit
        succeeds, so a refused commit leaves no file.
        """
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        snap_path = self.project_dir / f"shared_state_snapshot_{phase}_{ts}.yaml"
        if self._stage is None:
            self._flush_decisions_to_disk()
            if self._version is not None and not self.state_path.exists():
                self._render(self.load(), self._version)
            shutil.copy2(self.state_path, snap_path)
            self._finish_snapshot(phase, snap_path)
            return snap_path
        state = self.load()

        def write() -> None:
            try:
                _atomic_dump_yaml(snap_path, state, default_flow_style=False,
                                  allow_unicode=True, sort_keys=False)
                self._finish_snapshot(phase, snap_path)
            except OSError as exc:  # the reply is committed: report, do not fail it
                logger.warning("snapshot %s was not written: %s", snap_path.name, exc)

        self._stage.after.append(write)
        return snap_path

    def _finish_snapshot(self, phase: str, snap_path: Path) -> None:
        self.logger.log_phase_transition(self.project_id, "current", phase)
        self._cap_snapshots(snap_path)

    def _cap_snapshots(self, just_written: Path) -> None:
        """Keep the newest SNAPSHOT_KEEP_NEWEST snapshots and the first of each label.

        Only files directly in the project folder whose whole name is
        shared_state_snapshot_<label>_<timestamp>.yaml are candidates. Order comes from
        the timestamp in the name, because file times are rewritten by file sync. The file
        just written is never deleted, and a failed delete never fails the snapshot.
        """
        found = []
        for path in self.project_dir.iterdir():
            match = _SNAPSHOT_NAME.fullmatch(path.name)
            if match and path.is_file() and not path.is_symlink():
                found.append((match["ts"], match["label"], path))
        found.sort(key=lambda item: (item[0], item[1]))
        keep = {p for _, _, p in found[-SNAPSHOT_KEEP_NEWEST:]}
        seen: set[str] = set()
        for _, label, path in found:
            if label not in seen:
                seen.add(label)
                keep.add(path)
        for _, _, path in found:
            if path in keep or path == just_written:
                continue
            try:
                path.unlink()
            except OSError as exc:
                logger.debug("snapshot cap could not delete %s: %s", path, exc)

    def _flush_decisions_to_disk(self, state: dict | None = None) -> None:
        """Auto-flush all decisions from shared_state to decisions/decision_log.yaml.

        File shape contract (ip-001 / proj-YYYYMMDD-NNN): a flat YAML list of
        decision entries. The Scribe template now writes `[]` to match. For
        backward compatibility, this method tolerates legacy dict-shape files
        (``{decision_log: {entries: [...]}}`` or ``{entries: [...]}``) by
        extracting nested entries on read. The file is always rewritten in the
        canonical flat-list form (never appended to in-place, which would
        produce invalid multi-document YAML).
        """
        try:
            state = state if state is not None else self.load()
        except Exception:
            return
        decisions = state.get("decisions", {}).get("decision_log", [])
        if not decisions:
            return
        log_path = self._decision_log_path()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        existing: list = []
        if log_path.exists():
            # An unreadable file raises: rewriting it would drop disk-only entries.
            with open(log_path, encoding="utf-8") as f:
                loaded = yaml.safe_load(f)
            if isinstance(loaded, list):
                existing = loaded
            elif isinstance(loaded, dict):
                # Legacy dict-shape recovery
                nested = loaded.get("decision_log")
                if isinstance(nested, dict):
                    existing = nested.get("entries") or []
                else:
                    existing = loaded.get("entries") or []
            else:
                existing = []
        existing_ids = {_decision_ident(d) for d in existing if _decision_ident(d)}
        new_entries = [
            d for d in decisions
            if (_decision_ident(d) not in existing_ids if _decision_ident(d)
                else d not in existing)
        ]
        if new_entries:
            merged = list(existing) + new_entries
            self._assert_store_clear()
            _atomic_dump_yaml(log_path, merged, default_flow_style=False)

    def cleanup_snapshots(self, keep_latest: int = 0, force: bool = False) -> list[Path]:
        """Delete shared_state_snapshot_*.yaml files for this project.

        Only executes when project status is 'closed' unless force=True.
        Must be called as the LAST step in the close sequence — after all other
        close operations are confirmed — to avoid partial cleanup on mid-sequence failure.
        Returns list of deleted paths.
        """
        state = self.load()
        status = state.get("core_identity", {}).get("status", "")
        if status != "closed" and not force:
            return []

        snapshots = sorted(
            self.project_dir.glob("shared_state_snapshot_*.yaml"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        to_delete = snapshots[keep_latest:]
        deleted: list[Path] = []
        for path in to_delete:
            try:
                path.unlink()
                deleted.append(path)
            except FileNotFoundError:
                continue
        return deleted

    # --- GOVERNANCE TRACKING ---

    def _record_violation(self, state: dict, agent_id: str,
                          field_path: str, reason: str) -> None:
        """Record a governance violation inside the state (best-effort, no save here)."""
        violations = state.get("_meta", {}).setdefault("governance_violations", [])
        violations.append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "agent_id": agent_id,
            "field_path": field_path,
            "reason": reason,
        })
        # Save violation record
        try:
            self._save(state)
        except Exception as exc:
            logger.debug("violation-record state save failed (audit still recorded): %s", exc)

    def _reject_unknown_path(self, state: dict, agent_id: str,
                             field_path: str) -> WriteResult | None:
        """Reject a write to a non-existent path that names a canonical field.

        Recorded in _meta.path_errors, not governance_violations (prop-006); the
        record goes through _save like a violation. None when no suggestion fits.
        """
        suggestion = suggest_canonical_path(agent_id, field_path)
        if suggestion is None:
            return None
        state.setdefault("_meta", {}).setdefault("path_errors", []).append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "agent_id": agent_id,
            "field_path": field_path,
            "suggestion": suggestion,
        })
        try:
            self._save(state)
        except Exception as exc:
            logger.debug("path-error state save failed: %s", exc)
        return WriteResult(
            False, "unknown_field_path",
            f"{field_path} is not a shared-state field; use {suggestion}.")

    def get_violation_count(self, agent_id: str) -> int:
        """Count governance violations for a specific agent."""
        state = self.load()
        violations = state.get("_meta", {}).get("governance_violations", [])
        return sum(1 for v in violations if v.get("agent_id") == agent_id)

    # --- OWNERSHIP PRE-FLIGHT HELPERS (ip-001) ---

    @staticmethod
    def owner_of(field_path: str) -> list[str]:
        """Return the list of agents authorized to write field_path.

        Use this before writing to avoid governance violations:
            owners = SharedStateManager.owner_of("capability.verification_results")
            # → ["evaluator_agent"]
        """
        rule = ACCESS_CONTROL.get(field_path)
        if rule is None:
            return []
        return list(rule.get("write", []))

    @staticmethod
    def can_write(agent_id: str, field_path: str) -> bool:
        """Pre-flight ownership check — call before sm.write() / sm.append().

        Returns True if agent_id is authorized.  When False, log the correct
        owner with owner_of() rather than writing anyway.

        Example:
            if not SharedStateManager.can_write("master_orchestrator", "capability.verification_results"):
                correct = SharedStateManager.owner_of("capability.verification_results")
                # use evaluation.performance_metrics (owned by evaluator_agent) instead
        """
        return is_authorized(agent_id, field_path)

    # --- INTERNAL ---

    def _assert_store_clear(self) -> None:
        """Refuse to write while a Syncthing conflict copy sits beside the store."""
        from core.engine.store_guard import assert_no_conflicts

        audit = getattr(self.logger, "log_path", None)
        assert_no_conflicts(audit_path=audit if isinstance(audit, Path) else None)

    def _save(self, state: dict, event: dict | None = None) -> bool:
        """Persist ``state``; True when the SQL transaction carried ``event`` too.

        A migrated project commits the row and event in one transaction, then
        renders the files from it; a failed commit raises StateCommitError and
        leaves both files untouched. An unmigrated project keeps the file-first
        write with a best-effort SQL mirror, and the caller records any event.
        A project owned by another machine (``core_identity.owner_machine``) is
        refused before anything is written, on either path.
        """
        if self.enforce_owner:
            from core.engine.project_handover import assert_owner
            assert_owner(self.project_id, state)
        self._assert_store_clear()
        if self._stage is not None:
            self._stage.state = copy.deepcopy(state)
            if event:
                self._stage.events.append(event)
            return True
        try:
            from core.db import commit_shared_state
            version = commit_shared_state(
                self.project_id, state, event, expected_version=self._version
            )
        except StateCommitError:
            raise
        except Exception as exc:
            if state.get("_meta", {}).get("storage_authority") == "sql":
                raise StateCommitError(f"shared-state store failed: {exc}") from exc
            logger.debug("shared-state commit skipped, treating as unmigrated: %s", exc)
            version = None
        if version is not None:
            self._version = version
            self._render(state, version)
            return True
        _atomic_dump_yaml(self.state_path, state, default_flow_style=False,
                          allow_unicode=True, sort_keys=False)
        try:
            from core.db import upsert_shared_state
            upsert_shared_state(self.project_id, state)
        except Exception as exc:
            logger.debug("shared-state DB upsert failed (non-blocking): %s", exc)
        return False

    @property
    def stage(self) -> "_Stage | None":
        """The open staged commit, or None outside ``staged()`` or for an unmigrated project."""
        return self._stage

    @contextmanager
    def staged(self):
        """Gather every save in the block into one SQL transaction.

        For a migrated project on SQLite, ``_save`` calls only stage the state
        and their events; on a clean exit one commit writes the row, all events
        and the ``extras`` callables (each given the open connection), then
        renders the files and runs ``after`` callbacks. An exception leaves SQL
        and both files untouched. Yields the stage, or None when the project is
        unmigrated or on PostgreSQL, where saves keep their per-call path.
        """
        if self._stage is not None or self._migrated_row() is None or self._is_postgres():
            yield None
            return
        stage = self._stage = _Stage()
        try:
            yield stage
        finally:
            self._stage = None
        if stage.state is None and not (stage.events or stage.extras):
            return
        state = stage.state if stage.state is not None else self.load()
        self._assert_store_clear()

        def extra(conn) -> None:
            for write in stage.extras:
                write(conn)

        from core.db import commit_shared_state
        version = commit_shared_state(
            self.project_id, state, stage.events,
            expected_version=self._version, extra=extra,
        )
        if version is None:
            raise StateCommitError("project is no longer migrated; staged write refused")
        self._version = version
        self._render(state, version)
        for callback in stage.after:
            callback()

    @staticmethod
    def _is_postgres() -> bool:
        try:
            from core.runtime_config import get_database_backend
            return get_database_backend().get("active_provider") == "postgresql"
        except Exception:
            return False

    def _render(self, state: dict, version: int) -> list[Path]:
        """Render shared_state.yaml and the decision file from the committed row.

        The row is already authoritative, so a failed render only logs: the
        recorded hash then no longer matches the files, and the next write
        renders again. Files that no longer match the hash recorded at load were
        edited by hand: they are copied to ``*.hand-edit-<UTC>`` first (returned),
        and the decision file is written from the row alone, never merged. An
        empty recorded hash counts as a mismatch; None means nothing recorded.
        """
        saved: list[Path] = []
        try:
            self.project_dir.mkdir(parents=True, exist_ok=True)
            if self._render_hash is not None and self.rendered_hash() != self._render_hash:
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                for path in (self.state_path, self._decision_log_path()):
                    if path.exists():
                        copy_path = path.with_name(f"{path.name}.hand-edit-{stamp}")
                        shutil.copy2(path, copy_path)
                        saved.append(copy_path)
                self._decision_log_path().unlink(missing_ok=True)
            _atomic_dump_yaml(self.state_path, state, default_flow_style=False,
                              allow_unicode=True, sort_keys=False)
            self._write_decisions_from_row(state)
            from core.db import record_render_hash
            self._render_hash = self.rendered_hash()
            record_render_hash(self.project_id, version, self._render_hash)
        except Exception as exc:
            logger.warning("render of %s from SQL failed (row v%s is committed): %s",
                           self.project_id, version, exc)
        return saved

    def _write_decisions_from_row(self, state: dict) -> None:
        """Write the decision file from the row's decision log alone (no merge)."""
        decisions = state.get("decisions", {}).get("decision_log", [])
        path = self._decision_log_path()
        if not decisions:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        self._assert_store_clear()
        _atomic_dump_yaml(path, list(decisions), default_flow_style=False)

    def rendered_hash(self) -> str:
        """SHA-256 over the rendered shared_state.yaml and decision_log.yaml, as on disk."""
        digest = hashlib.sha256()
        for path in (self.state_path, self._decision_log_path()):
            if path.exists():
                digest.update(path.read_bytes())
        return digest.hexdigest()

    def adopt_sql_authority(self) -> int:
        """Migrate this project: commit its current state as the authoritative row.

        Never called by the engine itself; it is the entry point for the import
        tool (T06, gate G2). Another machine's project is refused, and an unowned
        one is recorded as owned by this machine. Returns the row version. A decision file that is not a
        flat list, or holds an entry the row's log lacks (a same-id decision with
        other content), is copied to ``*.hand-edit-<UTC>`` before the render; the copies are left in
        ``self.adopted_copies``.
        """
        from core.engine.project_handover import assert_owner, machine_id

        state = self.load()
        assert_owner(self.project_id, state)
        state.setdefault("core_identity", {}).setdefault("owner_machine", machine_id())
        state.setdefault("_meta", {})["storage_authority"] = "sql"
        self._assert_store_clear()
        from core.db import commit_shared_state
        version = commit_shared_state(self.project_id, state, adopt=True)
        self._version = version
        log = state.get("decisions", {}).get("decision_log", [])
        path = self._decision_log_path()
        if path.exists():
            with open(path, encoding="utf-8") as f:
                loaded = yaml.safe_load(f)
            if loaded is not None and (
                    not isinstance(loaded, list) or any(d not in log for d in loaded)):
                self._render_hash = ""
        self.adopted_copies = self._render(state, version)
        return version


# --- CLI ---

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="shared_state_manager",
        description="Shared State Manager CLI",
    )
    sub = p.add_subparsers(dest="command", required=True)

    # init
    init_p = sub.add_parser("init", help="Initialize a new project state")
    init_p.add_argument("--project-id", required=True)
    init_p.add_argument("--request-id", required=True)

    # read
    read_p = sub.add_parser("read", help="Read a field value")
    read_p.add_argument("--project-id", required=True)
    read_p.add_argument("--path", required=True, help="Dot-notation field path")

    # write
    write_p = sub.add_parser("write", help="Write a field value")
    write_p.add_argument("--project-id", required=True)
    write_p.add_argument("--section", required=True)
    write_p.add_argument("--field", required=True)
    write_p.add_argument("--value", help="String value")
    write_p.add_argument("--value-json", help="JSON value (overrides --value)")
    write_p.add_argument("--agent", required=True)

    # append
    append_p = sub.add_parser("append", help="Append to a list field")
    append_p.add_argument("--project-id", required=True)
    append_p.add_argument("--section", required=True)
    append_p.add_argument("--field", required=True)
    append_p.add_argument("--value-json", required=True, help="JSON item to append")
    append_p.add_argument("--agent", required=True)

    # approve
    approve_p = sub.add_parser("approve", help="Approve a field (makes it immutable)")
    approve_p.add_argument("--project-id", required=True)
    approve_p.add_argument("--section", required=True)
    approve_p.add_argument("--field", required=True)
    approve_p.add_argument("--agent", required=True)

    # mark-acceptance-met (prop-008-002): record delivery verification on an
    # already-approved acceptance criterion (text stays immutable).
    macm_p = sub.add_parser("mark-acceptance-met",
                            help="Mark an acceptance criterion met/evidence (allowed after approval)")
    macm_p.add_argument("--project-id", required=True)
    macm_p.add_argument("--criterion-id", required=True)
    macm_p.add_argument("--agent", required=True)
    macm_p.add_argument("--evidence", default=None)
    macm_p.add_argument("--not-met", action="store_true", help="Record met=false instead of true")

    # snapshot
    snap_p = sub.add_parser("snapshot", help="Snapshot current state at phase")
    snap_p.add_argument("--project-id", required=True)
    snap_p.add_argument("--phase", required=True)

    # show
    show_p = sub.add_parser("show", help="Print current state")
    show_p.add_argument("--project-id", required=True)

    # cleanup
    cleanup_p = sub.add_parser("cleanup", help="Remove snapshot files from project directory, keeping shared_state.yaml")
    cleanup_p.add_argument("--project-id", required=True)
    cleanup_p.add_argument("--dry-run", action="store_true", help="Print what would be deleted without deleting")

    return p


def main_cli(args=None) -> int:
    parser = _build_parser()
    ns = parser.parse_args(args)
    sm = SharedStateManager(ns.project_id)

    if ns.command == "init":
        sm.initialize(ns.request_id)
        print(f"OK project {ns.project_id} initialized")

    elif ns.command == "read":
        val = sm.read(ns.path)
        print(yaml.dump(val, default_flow_style=False, allow_unicode=True))

    elif ns.command == "write":
        value = ns.value
        if ns.value_json:
            value = json.loads(ns.value_json)
        result = sm.write(ns.agent, ns.section, ns.field, value)
        if result.success:
            print("OK")
        else:
            print(f"DENIED: {result.reason}", file=sys.stderr)
            return 1

    elif ns.command == "append":
        item = json.loads(ns.value_json)
        result = sm.append(ns.agent, ns.section, ns.field, item)
        if result.success:
            print("OK")
            if result.guidance:
                print(f"ADVISORY: {result.guidance}")
        else:
            print(f"DENIED: {result.reason}", file=sys.stderr)
            return 1

    elif ns.command == "approve":
        result = sm.approve(ns.agent, ns.section, ns.field)
        if result.success:
            print("OK")
        else:
            print(f"DENIED: {result.reason}", file=sys.stderr)
            return 1

    elif ns.command == "mark-acceptance-met":
        result = sm.mark_acceptance_met(ns.agent, ns.criterion_id,
                                        met=not ns.not_met, evidence=ns.evidence)
        if result.success:
            print("OK")
        else:
            print(f"DENIED: {result.reason}", file=sys.stderr)
            return 1

    elif ns.command == "snapshot":
        path = sm.snapshot(ns.phase)
        print(f"OK snapshot saved: {path}")

    elif ns.command == "show":
        state = sm.load()
        print(yaml.dump(state, default_flow_style=False, allow_unicode=True, sort_keys=False))

    elif ns.command == "cleanup":
        project_dir = sm.project_dir
        snapshots = sorted(project_dir.glob("shared_state_snapshot_*.yaml"))
        if not snapshots:
            print(f"Nothing to clean up in {project_dir}")
            return 0
        if ns.dry_run:
            print(f"[dry-run] Would delete {len(snapshots)} snapshot(s) from {project_dir}:")
            for f in snapshots:
                print(f"  {f.name}")
        else:
            for f in snapshots:
                f.unlink()
            print(f"Deleted {len(snapshots)} snapshot(s) from {project_dir}")

    return 0


if __name__ == "__main__":
    sys.exit(main_cli())
