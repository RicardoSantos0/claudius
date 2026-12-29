"""
Task Board Manager
Manages the task board for a single project: tasks, milestones,
dependency chains, progress tracking, and execution plan serialization.

Backed by two files in the project's execution/ directory:
  projects/{project_id}/execution/task_board.yaml   — task + milestone data
  projects/{project_id}/execution/execution_plan.yaml — compiled plan snapshot

Every change of task_board.yaml is one read, change and atomic replace under a lock per
board, shared by processes and threads. Readers take no lock.

Task statuses:     planned → assigned → in_progress → (completed | blocked | failed)
Milestone statuses: pending → in_progress → (completed | blocked)
Effort tiers:       trivial | small | medium | large | extra-large
Unit stages:        authoring → reliability_review → instructor_review → approved → released
                    (optional rows for repeated deliveries; one unit may be the template)

Usage as library:
    from core.engine.task_board import TaskBoard
    board = TaskBoard("proj-001")
    ms_id = board.create_milestone({...})
    task_id = board.create_task({...})

Usage as CLI:
    uv run python core/task_board.py create-task --project-id proj-001 --task-json '{...}'
    uv run python core/task_board.py update-status --project-id proj-001 --task-id task-001 --status in_progress
    uv run python core/task_board.py list --project-id proj-001 [--status planned] [--milestone ms-001]
    uv run python core/task_board.py show --project-id proj-001 --task-id task-001
    uv run python core/task_board.py blocked --project-id proj-001
    uv run python core/task_board.py milestone-status --project-id proj-001 --milestone-id ms-001
    uv run python core/task_board.py progress-report --project-id proj-001 [--milestone-id ms-001]
    uv run python core/task_board.py create-milestone --project-id proj-001 --milestone-json '{...}'
    uv run python core/task_board.py deps --project-id proj-001 --task-id task-001
"""

import sys
import io
import json
import argparse
import copy
import functools
import hashlib
import os
import random
import re
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import yaml

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt

from core.paths import mas_root
ROOT = mas_root()

VALID_TASK_STATUSES = {"planned", "assigned", "in_progress", "blocked", "completed", "failed"}
VALID_MILESTONE_STATUSES = {"pending", "in_progress", "completed", "blocked"}
VALID_EFFORT_TIERS = {"trivial", "small", "medium", "large", "extra-large"}
UNIT_STAGES = ("authoring", "reliability_review", "instructor_review", "approved", "released")
TEMPLATE_READY_STAGES = ("approved", "released")
OVER_EFFORT_MULTIPLIER = 2   # flag if actual > 2x typical of effort tier
LOCK_WAIT_SECONDS = 30       # longest wait for the lock of a board
REPLACE_WAIT_SECONDS = 5     # longest retry while another process has the board open


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# One writer at a time, whole files only
# ---------------------------------------------------------------------------

_held = threading.local()  # the locks this thread holds, so that a nested call passes


def _lock_file(board_path: Path) -> Path:
    """The lock of a board: in a folder of this machine, outside the project.

    The folder does not follow TEMP or TMPDIR, which differ between the processes of one
    user. Only the folder of the board is resolved: resolving the file while it is being
    replaced can return the name of the file that is going away.
    """
    board = os.path.normcase(os.path.join(os.path.realpath(board_path.parent), board_path.name))
    if os.name == "nt":
        folder = Path.home() / "AppData" / "Local" / "Temp" / "mas-board-locks"
    else:
        folder = Path("/tmp") / f"mas-board-locks-{os.getuid()}"
    return folder / (hashlib.sha256(board.encode("utf-8", "surrogatepass")).hexdigest()[:32] + ".lock")


def _try_lock(fd: int) -> None:
    """Take the lock or raise OSError at once. The system frees it when the process ends."""
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    else:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)


def _unlock(fd: int) -> None:
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
    else:
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


@contextmanager
def _board_lock(board_path: Path):
    """Hold the lock of one board; raises TimeoutError after LOCK_WAIT_SECONDS."""
    path = _lock_file(board_path)
    held = _held.__dict__.setdefault("paths", set())
    if path in held:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
    try:
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        while True:
            try:
                _try_lock(fd)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"task board {board_path} stayed locked by another writer for "
                        f"{LOCK_WAIT_SECONDS} s (lock file {path})"
                    ) from exc
                time.sleep(random.uniform(0.005, 0.02))
        held.add(path)
        try:
            yield
        finally:
            held.discard(path)
            _unlock(fd)
    finally:
        os.close(fd)


def _changes_board(method):
    """Run a method's read, change and save under the lock of its board."""
    @functools.wraps(method)
    def locked(self, *args, **kwargs):
        with _board_lock(self.board_path):
            return method(self, *args, **kwargs)
    return locked


def _retry_denied(action):
    """Windows refuses to open or replace a file for a moment while another process uses it."""
    deadline = time.monotonic() + REPLACE_WAIT_SECONDS
    while True:
        try:
            return action()
        except PermissionError:
            if os.name != "nt" or time.monotonic() >= deadline:
                raise
            time.sleep(random.uniform(0.002, 0.01))


def _read_yaml(path: Path):
    """Parse a board after closing it, so that a reader holds it open as briefly as it can."""
    def read():
        with open(path, encoding="utf-8") as f:
            text = io.StringIO(f.read())
            text.name = f.name  # parse errors name the file
        return text

    return yaml.safe_load(_retry_denied(read))


def _replace_yaml(path: Path, data: dict) -> None:
    """Write beside `path` and rename over it; a failure leaves the old file whole."""
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        mode = path.stat().st_mode if path.exists() else None
        if mode is not None and not os.access(path, os.W_OK):  # a rename would not ask
            raise PermissionError(13, "Permission denied", str(path))
        try:
            with open(tmp, "x", encoding="utf-8") as f:
                if mode is not None and os.name != "nt":
                    os.chmod(tmp, mode & 0o7777)
                yaml.dump(data, f, default_flow_style=False,
                          allow_unicode=True, sort_keys=False)
            _retry_denied(lambda: os.replace(tmp, path))
        except OSError as exc:
            if exc.filename is None:
                raise
            raise type(exc)(exc.errno, exc.strerror, str(path)) from exc  # not the temporary name
    finally:
        tmp.unlink(missing_ok=True)


def load_units(board_path: Path) -> list:
    """Read the unit rows from a task_board.yaml without creating or syncing it."""
    if not board_path.exists():
        return []
    return (_read_yaml(board_path) or {}).get("units", []) or []


def format_unit_table(units: list) -> list[str]:
    """Render delivery units as a Markdown table; empty list when there are none."""
    if not units:
        return []
    lines = ["| Unit | Stage | Decision | Template |", "|------|-------|----------|----------|"]
    for u in units:
        history = u.get("stage_history") or []
        decision = (history[-1].get("decision_id") or "-") if history else "-"
        lines.append(
            f"| {u['unit_id']} | {u.get('stage', 'authoring')} | {decision} "
            f"| {'yes' if u.get('template') else ''} |"
        )
    return lines


def reconcile_plan_with_shared_state(plan: dict, state: dict) -> tuple[dict, dict]:
    """Materialize an approved execution plan into shared state.

    Existing task and milestone records win over plan defaults so live progress is
    never reset during the pre-evaluation reconciliation.  Both the canonical
    top-level task list and the phase-nested plan shape used by older MAS plans are
    accepted.
    """
    approval = plan.get("approval_status", plan.get("status"))
    if approval != "approved":
        raise ValueError("execution plan must be approved before reconciliation")

    raw_milestones = plan.get("milestones", []) or []
    raw_tasks = list(plan.get("tasks", []) or [])
    for phase in plan.get("phases", []) or []:
        if not isinstance(phase, dict):
            raise ValueError(f"execution plan phase is not a mapping: {phase!r}")
        for task in phase.get("tasks", []) or []:
            raw_tasks.append(task)

    milestones: list[dict] = []
    milestone_backref: dict[str, str] = {}
    milestone_ids: set[str] = set()
    for raw in raw_milestones:
        if not isinstance(raw, dict):
            raise ValueError(f"execution plan milestone is not a mapping: {raw!r}")
        milestone = dict(raw)
        milestone_id = milestone.pop("id", None) or milestone.get("milestone_id")
        if not milestone_id:
            raise ValueError(f"execution plan milestone missing id/milestone_id: {raw!r}")
        if milestone_id in milestone_ids:
            raise ValueError(f"duplicate execution plan milestone: {milestone_id}")
        milestone_ids.add(milestone_id)
        milestone["milestone_id"] = milestone_id
        milestone.pop("id", None)
        if "completion_criteria" not in milestone and "exit_criteria" in milestone:
            milestone["completion_criteria"] = milestone.pop("exit_criteria")
        task_ids = (
            milestone.get("task_ids")
            or milestone.get("tasks")
            or milestone.get("requires")
            or []
        )
        milestone["task_ids"] = list(task_ids)
        for task_id in task_ids:
            milestone_backref[task_id] = milestone_id
        milestones.append(milestone)

    tasks: list[dict] = []
    task_ids: set[str] = set()
    for raw in raw_tasks:
        if not isinstance(raw, dict):
            raise ValueError(f"execution plan task is not a mapping: {raw!r}")
        task = dict(raw)
        task_id = task.pop("id", None) or task.get("task_id")
        if not task_id:
            raise ValueError(f"execution plan task missing id/task_id: {raw!r}")
        if task_id in task_ids:
            raise ValueError(f"duplicate execution plan task: {task_id}")
        task_ids.add(task_id)
        task["task_id"] = task_id
        task.pop("id", None)
        if "description" not in task and "title" in task:
            task["description"] = task.pop("title")
        if "assigned_to" not in task and "owner" in task:
            task["assigned_to"] = task.pop("owner")
        if "dependencies" not in task and "depends_on" in task:
            task["dependencies"] = task.pop("depends_on")
        task.setdefault("dependencies", [])
        task.setdefault("status", "planned")
        task["milestone"] = task.get("milestone") or milestone_backref.get(task_id)
        if task.get("milestone") and task["milestone"] not in milestone_ids:
            raise ValueError(
                f"task {task_id} references missing milestone {task['milestone']}"
            )
        tasks.append(task)

    for milestone in milestones:
        dangling = [task_id for task_id in milestone["task_ids"] if task_id not in task_ids]
        if dangling:
            raise ValueError(
                f"milestone {milestone['milestone_id']} references missing tasks: {dangling}"
            )
    for task in tasks:
        dangling = [dep for dep in task.get("dependencies", []) if dep not in task_ids]
        if dangling:
            raise ValueError(
                f"task {task['task_id']} references missing dependencies: {dangling}"
            )

    reconciled = copy.deepcopy(state)
    execution = reconciled.setdefault("execution", {})
    existing_milestones = execution.get("milestones", []) or []
    existing_tasks = execution.get("tasks", []) or []
    existing_ms_by_id = {
        item.get("milestone_id") or item.get("id"): item
        for item in existing_milestones
        if isinstance(item, dict) and (item.get("milestone_id") or item.get("id"))
    }
    existing_tasks_by_id = {
        item.get("task_id") or item.get("id"): item
        for item in existing_tasks
        if isinstance(item, dict) and (item.get("task_id") or item.get("id"))
    }

    milestones_added: list[str] = []
    reconciled_milestones: list[dict] = []
    for milestone in milestones:
        milestone_id = milestone["milestone_id"]
        if milestone_id in existing_ms_by_id:
            reconciled_milestones.append({**milestone, **existing_ms_by_id[milestone_id]})
        else:
            reconciled_milestones.append(milestone)
            milestones_added.append(milestone_id)
    # Preserve state-only milestones for forward compatibility and live recovery.
    reconciled_milestones.extend(
        item for key, item in existing_ms_by_id.items() if key not in milestone_ids
    )

    tasks_added: list[str] = []
    progress_preserved: list[str] = []
    reconciled_tasks: list[dict] = []
    for task in tasks:
        task_id = task["task_id"]
        if task_id in existing_tasks_by_id:
            reconciled_tasks.append({**task, **existing_tasks_by_id[task_id]})
            progress_preserved.append(task_id)
        else:
            reconciled_tasks.append(task)
            tasks_added.append(task_id)
    reconciled_tasks.extend(
        item for key, item in existing_tasks_by_id.items() if key not in task_ids
    )

    execution["milestones"] = reconciled_milestones
    execution["tasks"] = reconciled_tasks
    return reconciled, {
        "milestones_added": milestones_added,
        "tasks_added": tasks_added,
        "progress_preserved": progress_preserved,
    }


MIN_SHA_LENGTH = 7


def valid_sha(sha: str) -> bool:
    """A git object name in full or short form: 7 to 64 hexadecimal characters."""
    return bool(re.fullmatch(r"[0-9a-fA-F]{%d,64}" % MIN_SHA_LENGTH, sha or ""))


def same_commit(a: str, b: str) -> bool:
    """A short sha names the commit a full sha does when it is a prefix of it.

    Both must be at least MIN_SHA_LENGTH characters, so that three characters never match
    half of a repository, and compare without regard to case.
    """
    a, b = (a or "").strip().lower(), (b or "").strip().lower()
    if not (valid_sha(a) and valid_sha(b)):
        return False
    short, long = sorted((a, b), key=len)
    return long.startswith(short)


def release_check(
    project_id: str,
    unit_id: str,
    commit: str,
    decision_id: str | None = None,
    projects_root: Path | None = None,
) -> list[str]:
    """Every reason a unit may not be released; an empty list means it may. Writes nothing.

    A decision lets a release through only for open findings: it must exist in the decision
    log, name the unit (its `unit` field, or its id or an alias in the text) and name each open
    finding id. It never excuses a missing unit, a stage short of
    approved, or a commit other than the one reviewed.
    """
    from core.engine.readers import _leaf_text, _term_pattern, _decision_field
    from core.engine.shared_state_manager import SharedStateManager
    from core.utils.config import resolve_project_dir

    project_dir = resolve_project_dir(project_id, projects_root=projects_root)
    unit = next((u for u in load_units(project_dir / "execution" / "task_board.yaml")
                 if u.get("unit_id") == unit_id), None)
    if unit is None:
        return [f"unit {unit_id} is not on the task board"]
    reasons: list[str] = []
    stage = unit.get("stage", "authoring")
    if stage not in TEMPLATE_READY_STAGES:
        reasons.append(f"unit {unit_id} is at stage '{stage}', not approved or released")
    reviewed = unit.get("reviewed_commit")
    if not valid_sha(commit):
        reasons.append(f"--commit '{commit}' is not {MIN_SHA_LENGTH} to 64 hex characters")
    elif not reviewed:
        reasons.append(
            f"unit {unit_id} has no reviewed_commit; record the commit the review covered with "
            f"`python -m core.engine.task_board set-reviewed-commit --project-id {project_id} "
            f"--unit-id {unit_id} --sha <sha>`"
        )
    elif not same_commit(commit, reviewed):
        reasons.append(f"commit {commit} differs from the reviewed commit {reviewed}")
    findings = unit.get("open_findings") or []
    if findings:
        shown = "; ".join(f"{f.get('id')} ({f.get('file')}): {f.get('text')}" for f in findings)
        record = None
        if decision_id:
            sm = SharedStateManager(project_id, projects_root=projects_root)
            record = _decision_record(sm.load() if sm.exists() else None, sm.project_dir, decision_id)
        if record is None:
            reasons.append(
                f"{len(findings)} open finding(s): {shown}"
                + (f"; decision {decision_id} is not in the decision log" if decision_id else
                   "; close each, or pass --decision naming each id")
            )
        else:
            # What the decision rules, not what it rejected: alternatives are not searched.
            ruled = [_decision_field(record, "value"), _decision_field(record, "rationale"),
                     record.get("related_to")]
            text = " ".join(_leaf_text(part) for part in ruled)
            unnamed = [str(f.get("id")) for f in findings
                       if not _finding_pattern(str(f.get("id"))).search(text)]
            names = [str(n) for n in [unit_id, *(unit.get("aliases") or [])]]
            if str(record.get("unit") or "").strip().lower() not in {n.lower() for n in names} \
                    and not any(_term_pattern(n).search(text) for n in names):
                reasons.append(
                    f"decision {decision_id} does not name unit {unit_id} (its id or an alias), "
                    f"so it may rule on another unit's findings: {shown}"
                )
            if unnamed:
                reasons.append(
                    f"decision {decision_id} does not name open finding(s) {', '.join(unnamed)}: {shown}"
                )
    return reasons


def _finding_pattern(finding_id: str) -> re.Pattern:
    """The id as a whole token: `f-1` is not named by `f-1-b`, `f-1.2`, `w10-f-1` or `a.f-1`."""
    return re.compile(rf"(?<![A-Za-z0-9_])(?<![A-Za-z0-9_][-.]){re.escape(finding_id)}(?![A-Za-z0-9_]|[-.][A-Za-z0-9_])", re.I)


def _decision_record(state: dict | None, project_dir: Path, decision_id: str) -> dict | None:
    """The decision with this id from the state, else from the decision log file."""
    from core.engine.consistency_check import _load_yaml
    from core.engine.readers import _decision_field

    sources = [((state or {}).get("decisions") or {}).get("decision_log")]
    on_disk = _load_yaml(project_dir / "decisions" / "decision_log.yaml")
    sources.append(on_disk.get("decision_log") if isinstance(on_disk, dict) else on_disk)
    for log in sources:
        for entry in log or []:
            if isinstance(entry, dict) and _decision_field(entry, "decision_id") == decision_id:
                return entry
    return None


def close_reported_tasks(project_id: str, reported, warnings: list[str],
                         projects_root: Path | None = None) -> list[str]:
    """Set the open tasks that a committed reply lists in `tasks_completed` to completed.

    Returns the ids closed. It never raises, because the reply is already recorded: a fault
    of the board becomes a warning. A project without a board file stays without one.
    """
    if isinstance(reported, str):
        reported = [reported]
    wanted = {t for t in reported if isinstance(t, str)} if isinstance(reported, list) else set()
    closed: list[str] = []
    if not wanted:
        return closed
    try:
        board = TaskBoard(project_id, projects_root=projects_root)
        if not board.board_path.exists():  # reading an absent board would create one
            return closed
        with board._one_save(closed):
            rows: dict = {}
            for task in board.list_tasks():
                rows.setdefault(task.get("task_id"), task)  # update_status changes the first row
            for task_id, task in rows.items():
                if (task_id in wanted and task.get("status") not in ("completed", "failed", "cancelled")
                        and board.update_status(task_id, "completed")):
                    closed.append(task_id)
    except Exception as exc:
        warnings.append("tasks_completed was not fully applied to the task board: "
                        + " ".join(str(exc).split()))
    return closed


# ---------------------------------------------------------------------------
# TaskBoard
# ---------------------------------------------------------------------------

class TaskBoard:
    """
    Manages tasks and milestones for a single project.
    All data is stored in projects/{project_id}/execution/task_board.yaml.
    """

    def __init__(self, project_id: str, projects_root: Optional[Path] = None):
        self.project_id = project_id
        if projects_root is None:
            from core.config import get_projects_dir
            projects_root = get_projects_dir()
        from core.utils.config import resolve_project_dir
        self.projects_root = projects_root
        self.execution_dir = resolve_project_dir(project_id, projects_root=projects_root) / "execution"
        self.board_path = self.execution_dir / "task_board.yaml"
        self.plan_path = self.execution_dir / "execution_plan.yaml"
        self._batch: Optional[dict] = None  # the board in memory inside _one_save

    # ------------------------------------------------------------------
    # Loading and saving
    # ------------------------------------------------------------------

    def _ensure_dir(self) -> None:
        self.execution_dir.mkdir(parents=True, exist_ok=True)

    def _load(self) -> dict:
        """Load task board from disk. If absent but an execution_plan.yaml exists
        (in execution/ or the sibling planning/), auto-sync from it."""
        if self._batch is not None:
            return copy.deepcopy(self._batch)  # a call that fails halfway changes nothing
        if not self.board_path.exists():
            if self._find_plan_path() is None:
                return {"tasks": [], "milestones": []}
            with _board_lock(self.board_path):
                if not self.board_path.exists():  # another writer may have made it meanwhile
                    self.sync_from_execution_plan()
        data = _read_yaml(self.board_path) or {}
        data.setdefault("tasks", [])
        data.setdefault("milestones", [])
        return data

    def _find_plan_path(self) -> Optional[Path]:
        """Locate the execution plan in execution/ (preferred) or sibling planning/."""
        if self.plan_path.exists():
            return self.plan_path
        alt = self.execution_dir.parent / "planning" / "execution_plan.yaml"
        return alt if alt.exists() else None

    @staticmethod
    def _normalize_plan_milestone(m: dict) -> dict:
        """Map the alternate (Codex) milestone schema to the canonical one.

        Raises ValueError if no id can be resolved — never silently drop the key
        (the failure that left proj-YYYYMMDD-NNN's board empty)."""
        if not isinstance(m, dict):
            raise ValueError(f"execution plan milestone is not a mapping: {m!r}")
        out = dict(m)
        if "milestone_id" not in out and "id" in out:
            out["milestone_id"] = out.pop("id")
        if "completion_criteria" not in out and "exit_criteria" in out:
            out["completion_criteria"] = out.pop("exit_criteria")
        if "task_ids" not in out and "tasks" in out:
            out["task_ids"] = out.pop("tasks")
        if "task_ids" not in out and "requires" in out:
            out["task_ids"] = list(out["requires"] or [])
        if not out.get("milestone_id"):
            raise ValueError(f"execution plan milestone missing id/milestone_id: {m!r}")
        out.setdefault("task_ids", [])
        out.setdefault("status", "pending")
        return out

    @staticmethod
    def _normalize_plan_task(t: dict, milestone_backref: dict) -> dict:
        """Map the alternate (Codex) task schema to canonical and infer the milestone
        backref from milestone.task_ids. Raises ValueError if no id can be resolved."""
        if not isinstance(t, dict):
            raise ValueError(f"execution plan task is not a mapping: {t!r}")
        out = dict(t)
        if "task_id" not in out and "id" in out:
            out["task_id"] = out.pop("id")
        if "description" not in out and "title" in out:
            out["description"] = out.pop("title")
        if "assigned_to" not in out and "owner" in out:
            out["assigned_to"] = out.pop("owner")
        if "dependencies" not in out and "depends_on" in out:
            out["dependencies"] = out.pop("depends_on")
        if not out.get("task_id"):
            raise ValueError(f"execution plan task missing id/task_id: {t!r}")
        if not out.get("milestone"):
            out["milestone"] = milestone_backref.get(out["task_id"])
        out.setdefault("dependencies", [])
        out.setdefault("status", "planned")
        return out

    @_changes_board
    def sync_from_execution_plan(self) -> int:
        """
        Populate task_board.yaml from an execution_plan.yaml found in execution/
        (preferred) or the sibling planning/ directory.

        Normalizes the alternate (Codex) plan schema (id/title/owner/depends_on/
        exit_criteria/milestone-tasks) to the canonical board schema, and RAISES on
        entries with no resolvable id rather than silently appending None-keyed
        records. Idempotent: merges by milestone_id/task_id, skipping duplicates.
        Returns the number of tasks written.
        """
        plan_path = self._find_plan_path()
        if plan_path is None:
            raise FileNotFoundError(
                f"No execution_plan.yaml in {self.execution_dir} or sibling planning/"
            )
        with open(plan_path, encoding="utf-8") as f:
            plan = yaml.safe_load(f) or {}

        milestones = [self._normalize_plan_milestone(m) for m in plan.get("milestones", [])]
        backref: dict = {}
        for m in milestones:
            for tid in m.get("task_ids", []) or []:
                backref[tid] = m["milestone_id"]
        raw_tasks = list(plan.get("tasks", []) or [])
        for phase in plan.get("phases", []) or []:
            if not isinstance(phase, dict):
                raise ValueError(f"execution plan phase is not a mapping: {phase!r}")
            raw_tasks.extend(phase.get("tasks", []) or [])
        tasks = [self._normalize_plan_task(t, backref) for t in raw_tasks]

        existing = {"tasks": [], "milestones": []}
        if self.board_path.exists():
            existing = _read_yaml(self.board_path) or existing
            existing.setdefault("tasks", [])
            existing.setdefault("milestones", [])

        existing_ms_by_id = {m["milestone_id"]: m for m in existing["milestones"]}
        existing_ms_ids = set(existing_ms_by_id)
        existing_task_ids = {t["task_id"] for t in existing["tasks"]}

        for ms in milestones:
            if ms["milestone_id"] not in existing_ms_ids:
                existing["milestones"].append(ms)
            else:
                current = existing_ms_by_id[ms["milestone_id"]]
                for key, value in ms.items():
                    if key not in current or current[key] in (None, [], ""):
                        current[key] = value

        known_units = {u["unit_id"] for u in existing.get("units", [])}
        for raw in plan.get("units", []) or []:
            unit = self._new_unit(raw)
            if unit["unit_id"] not in known_units:
                existing.setdefault("units", []).append(unit)
                known_units.add(unit["unit_id"])

        added = 0
        for task in tasks:
            if task["task_id"] not in existing_task_ids:
                existing["tasks"].append(task)
                added += 1

        self._save(existing)
        return added

    def _save(self, data: dict) -> None:
        if self._batch is not None:
            self._batch = data
            return
        self._ensure_dir()
        _replace_yaml(self.board_path, data)

    @contextmanager
    def _one_save(self, changed: list):
        """The calls inside share one read of the board and one save, under one lock.

        The caller notes each change in `changed`; nothing noted means nothing is written.
        If the save fails, `changed` is emptied, because none of it happened.
        """
        with _board_lock(self.board_path):
            self._batch = self._load()
            try:
                yield
            finally:
                data, self._batch = self._batch, None
                if changed:
                    try:
                        self._save(data)
                    except BaseException:
                        changed.clear()
                        raise

    # ------------------------------------------------------------------
    # ID generation
    # ------------------------------------------------------------------

    def _next_task_id(self, data: dict) -> str:
        n = len(data["tasks"]) + 1
        return f"task-{self.project_id}-{n:03d}"

    def _next_milestone_id(self, data: dict) -> str:
        n = len(data["milestones"]) + 1
        return f"ms-{self.project_id}-{n:02d}"

    # ------------------------------------------------------------------
    # Milestones
    # ------------------------------------------------------------------

    @_changes_board
    def create_milestone(self, milestone_data: dict) -> str:
        """
        Create a milestone. Required: name, completion_criteria.
        Optional: description, task_ids.
        Returns the new milestone_id.
        """
        required = ["name", "completion_criteria"]
        missing = [f for f in required if f not in milestone_data]
        if missing:
            raise ValueError(f"Missing required milestone fields: {missing}")

        data = self._load()
        ms_id = milestone_data.get("milestone_id") or self._next_milestone_id(data)

        # Check for duplicate
        if any(m["milestone_id"] == ms_id for m in data["milestones"]):
            raise ValueError(f"Milestone already exists: {ms_id}")

        milestone = {
            "milestone_id": ms_id,
            "name": milestone_data["name"],
            "description": milestone_data.get("description", ""),
            "task_ids": milestone_data.get("task_ids", []),
            "completion_criteria": milestone_data["completion_criteria"],
            "status": "pending",
            "created_at": _now(),
            "started_at": None,
            "completed_at": None,
        }
        data["milestones"].append(milestone)
        self._save(data)
        return ms_id

    def list_milestones(self) -> list:
        """Return all milestones (public accessor; the TaskBoard is the single source)."""
        return self._load().get("milestones", [])

    def get_milestone(self, milestone_id: str) -> Optional[dict]:
        """Return a milestone by ID, or None."""
        data = self._load()
        return next((m for m in data["milestones"]
                     if m["milestone_id"] == milestone_id), None)

    def get_milestone_status(self, milestone_id: str) -> dict:
        """
        Compute the live completion status of a milestone.
        Returns: {milestone_id, name, status, total, completed, blocked, in_progress, planned, pct_complete}
        """
        data = self._load()
        ms = next((m for m in data["milestones"]
                   if m["milestone_id"] == milestone_id), None)
        if ms is None:
            raise ValueError(f"Milestone not found: {milestone_id}")

        task_ids = ms.get("task_ids", [])
        tasks = [t for t in data["tasks"] if t["task_id"] in task_ids]

        counts = {s: 0 for s in VALID_TASK_STATUSES}
        for t in tasks:
            counts[t["status"]] = counts.get(t["status"], 0) + 1

        total = len(tasks)
        completed = counts["completed"]
        pct = round(completed / total * 100, 1) if total > 0 else 0.0

        return {
            "milestone_id": milestone_id,
            "name": ms["name"],
            "status": ms["status"],
            "total_tasks": total,
            "completed": completed,
            "blocked": counts["blocked"],
            "in_progress": counts["in_progress"],
            "planned": counts["planned"],
            "failed": counts["failed"],
            "pct_complete": pct,
            "all_complete": total > 0 and completed == total,
        }

    def _refresh_milestone_status(self, data: dict, milestone_id: str) -> None:
        """Auto-advance milestone status based on its tasks."""
        ms = next((m for m in data["milestones"]
                   if m["milestone_id"] == milestone_id), None)
        if ms is None:
            return

        task_ids = ms.get("task_ids", [])
        if not task_ids:
            return

        tasks = [t for t in data["tasks"] if t["task_id"] in task_ids]
        statuses = {t["status"] for t in tasks}

        if all(t["status"] == "completed" for t in tasks):
            ms["status"] = "completed"
            ms["completed_at"] = _now()
        elif "blocked" in statuses:
            ms["status"] = "blocked"
        elif "in_progress" in statuses or "assigned" in statuses:
            if ms["status"] == "pending":
                ms["status"] = "in_progress"
                ms["started_at"] = _now()

    # ------------------------------------------------------------------
    # Delivery units (repeated weeks, chapters, releases)
    # ------------------------------------------------------------------

    @staticmethod
    def _new_unit(unit_data: dict) -> dict:
        unit_id = unit_data.get("unit_id") or unit_data.get("id")
        if not unit_id:
            raise ValueError(f"unit missing unit_id: {unit_data!r}")
        aliases = unit_data.get("aliases") or []
        if isinstance(aliases, str):
            aliases = [aliases]
        if not isinstance(aliases, list) or not all(isinstance(a, str) and a.strip() for a in aliases):
            raise ValueError(f"unit {unit_id}: aliases must be a list of non-empty strings")
        return {
            "unit_id": unit_id,
            "title": unit_data.get("title", ""),
            "aliases": [a.strip() for a in aliases],
            "template": bool(unit_data.get("template", False)),
            "stage": "authoring",
            "stage_history": [],
        }

    @_changes_board
    def create_unit(self, unit_data: dict) -> str:
        """Add a delivery unit at stage authoring. At most one unit is the template."""
        unit = self._new_unit(unit_data)
        data = self._load()
        units = data.setdefault("units", [])
        if any(u["unit_id"] == unit["unit_id"] for u in units):
            raise ValueError(f"Unit already exists: {unit['unit_id']}")
        if unit["template"] and any(u.get("template") for u in units):
            raise ValueError("A template unit is already named")
        units.append(unit)
        self._save(data)
        return unit["unit_id"]

    @_changes_board
    def set_unit_stage(self, unit_id: str, stage: str, decision_id: str) -> None:
        """Move a unit to a stage; the decision id of the change is required."""
        if stage not in UNIT_STAGES:
            raise ValueError(f"Invalid stage '{stage}'. Must be one of: {list(UNIT_STAGES)}")
        if not decision_id:
            raise ValueError("A decision id is required for every unit stage change")
        from core.engine.lifecycle_guard import project_decision_ids

        if decision_id not in project_decision_ids(self.project_id, self.projects_root):
            raise ValueError(f"Decision {decision_id} is not in the decision log of {self.project_id}")
        data = self._load()
        unit = next((u for u in data.get("units", []) if u["unit_id"] == unit_id), None)
        if unit is None:
            raise ValueError(f"Unit not found: {unit_id}")
        unit["stage"] = stage
        unit.setdefault("stage_history", []).append(
            {"stage": stage, "decision_id": decision_id, "at": _now()}
        )
        self._save(data)

    def read_units(self) -> list:
        """Return the unit rows without creating a board file (empty when none)."""
        return load_units(self.board_path)

    def _check_template_gate(self, data: dict, task: dict, decision_id: Optional[str]) -> None:
        """Refuse to start a later unit's task before the template unit is approved,
        unless a decision of the project's log records the exception."""
        unit_id = task.get("unit")
        template = next((u for u in data.get("units", []) if u.get("template")), None)
        if not unit_id or template is None or unit_id == template["unit_id"]:
            return
        if template.get("stage") in TEMPLATE_READY_STAGES:
            return
        if not decision_id:
            raise ValueError(
                f"Task {task['task_id']} belongs to unit {unit_id}, but template unit "
                f"{template['unit_id']} is at stage '{template.get('stage')}', not approved. "
                "Pass a decision id that records the exception."
            )
        from core.engine.lifecycle_guard import project_decision_ids

        if decision_id not in project_decision_ids(self.project_id, self.projects_root):
            raise ValueError(
                f"Decision {decision_id} is not in the decision log of {self.project_id}; "
                "record the exception with `mas decide` first."
            )
        task["exception_decision_id"] = decision_id

    # ------------------------------------------------------------------
    # Unit findings and the reviewed commit (read by release_check)
    # ------------------------------------------------------------------

    def _unit(self, data: dict, unit_id: str) -> dict:
        unit = next((u for u in data.get("units", []) if u["unit_id"] == unit_id), None)
        if unit is None:
            raise ValueError(f"Unit not found: {unit_id}")
        return unit

    @_changes_board
    def add_finding(self, unit_id: str, finding_id: str, file: str, text: str) -> None:
        """Open a finding on a unit: an id, the file it concerns and one line."""
        if not (finding_id and finding_id.strip() and file.strip() and text.strip()):
            raise ValueError("A finding needs an id, a file and one line of text")
        if "\n" in text.strip():
            raise ValueError("A finding is one line")
        data = self._load()
        unit = self._unit(data, unit_id)
        findings = unit.setdefault("open_findings", [])
        if any(f.get("id") == finding_id for f in findings):
            raise ValueError(f"Finding {finding_id} is already open on {unit_id}")
        findings.append({"id": finding_id.strip(), "file": file.strip(), "text": text.strip()})
        self._save(data)

    @_changes_board
    def close_finding(self, unit_id: str, finding_id: str, decision_id: str) -> None:
        """Close an open finding; the decision id of the closure is required."""
        if not decision_id:
            raise ValueError("A decision id is required to close a finding")
        from core.engine.lifecycle_guard import project_decision_ids

        if decision_id not in project_decision_ids(self.project_id, self.projects_root):
            raise ValueError(f"Decision {decision_id} is not in the decision log of {self.project_id}")
        data = self._load()
        unit = self._unit(data, unit_id)
        findings = unit.get("open_findings") or []
        found = next((f for f in findings if f.get("id") == finding_id), None)
        if found is None:
            raise ValueError(f"Finding {finding_id} is not open on {unit_id}")
        findings.remove(found)
        unit.setdefault("closed_findings", []).append(
            {**found, "closed_by": decision_id, "closed_at": _now()}
        )
        self._save(data)

    @_changes_board
    def set_reviewed_commit(self, unit_id: str, sha: str) -> None:
        """Record the commit the unit's review covered; a hex sha of 7 to 64 characters."""
        sha = (sha or "").strip()
        if not valid_sha(sha):
            raise ValueError(f"A commit is {MIN_SHA_LENGTH} to 64 hex characters, got '{sha}'")
        data = self._load()
        self._unit(data, unit_id)["reviewed_commit"] = sha.lower()
        self._save(data)

    # ------------------------------------------------------------------
    # Tasks
    # ------------------------------------------------------------------

    @_changes_board
    def create_task(self, task_data: dict) -> str:
        """
        Add a task to the board.
        Required: description, milestone.
        Optional: task_id, required_inputs, expected_outputs, dependencies,
                  assigned_to, estimated_effort.
        Returns the new task_id.
        """
        required = ["description", "milestone"]
        missing = [f for f in required if f not in task_data]
        if missing:
            raise ValueError(f"Missing required task fields: {missing}")

        effort = task_data.get("estimated_effort", "small")
        if effort not in VALID_EFFORT_TIERS:
            raise ValueError(
                f"Invalid estimated_effort '{effort}'. "
                f"Must be one of: {sorted(VALID_EFFORT_TIERS)}"
            )

        data = self._load()
        task_id = task_data.get("task_id") or self._next_task_id(data)

        if any(t["task_id"] == task_id for t in data["tasks"]):
            raise ValueError(f"Task already exists: {task_id}")

        task = {
            "task_id": task_id,
            "description": task_data["description"],
            "milestone": task_data["milestone"],
            "required_inputs": task_data.get("required_inputs", []),
            "expected_outputs": task_data.get("expected_outputs", []),
            "dependencies": task_data.get("dependencies", []),
            "assigned_to": task_data.get("assigned_to"),
            "status": "planned",
            "estimated_effort": effort,
            "actual_effort": None,
            "blocker_description": None,
            "over_effort": False,
            "created_at": _now(),
            "started_at": None,
            "completed_at": None,
            "notes": task_data.get("notes", ""),
        }
        if task_data.get("unit"):
            task["unit"] = task_data["unit"]

        # Register task_id in milestone
        ms = next((m for m in data["milestones"]
                   if m["milestone_id"] == task["milestone"]), None)
        if ms is not None and task_id not in ms["task_ids"]:
            ms["task_ids"].append(task_id)

        data["tasks"].append(task)
        self._save(data)
        return task_id

    def get_task(self, task_id: str) -> Optional[dict]:
        """Return a task by ID, or None."""
        data = self._load()
        return next((t for t in data["tasks"] if t["task_id"] == task_id), None)

    @_changes_board
    def update_status(
        self,
        task_id: str,
        status: str,
        notes: Optional[str] = None,
        blocker_description: Optional[str] = None,
        actual_effort: Optional[str] = None,
        decision_id: Optional[str] = None,
    ) -> bool:
        """
        Update a task's status.
        Returns True if found and updated, False if task not found.
        Raises ValueError for invalid status, or for starting a later unit's task
        before the template unit is approved without a decision_id.
        """
        if status not in VALID_TASK_STATUSES:
            raise ValueError(
                f"Invalid status '{status}'. "
                f"Must be one of: {sorted(VALID_TASK_STATUSES)}"
            )

        data = self._load()
        task = next((t for t in data["tasks"] if t["task_id"] == task_id), None)
        if task is None:
            return False

        if status in ("in_progress", "assigned"):
            self._check_template_gate(data, task, decision_id)

        now = _now()
        task["status"] = status

        if notes:
            task["notes"] = notes
        if blocker_description is not None:
            task["blocker_description"] = blocker_description
        if actual_effort is not None:
            if actual_effort not in VALID_EFFORT_TIERS:
                raise ValueError(f"Invalid actual_effort '{actual_effort}'")
            task["actual_effort"] = actual_effort
            # Check over-effort
            tier_order = ["trivial", "small", "medium", "large", "extra-large"]
            est_idx = tier_order.index(task["estimated_effort"])
            act_idx = tier_order.index(actual_effort)
            task["over_effort"] = act_idx >= est_idx + OVER_EFFORT_MULTIPLIER

        if status in ("in_progress", "assigned") and task.get("started_at") is None:
            task["started_at"] = now
        if status == "completed":
            task["completed_at"] = now
            task["blocker_description"] = None

        # Refresh milestone
        if task.get("milestone"):
            self._refresh_milestone_status(data, task["milestone"])

        self._save(data)
        return True

    @_changes_board
    def assign_task(self, task_id: str, agent_id: str, decision_id: Optional[str] = None) -> bool:
        """Assign a task to an agent and set status to 'assigned'."""
        data = self._load()
        task = next((t for t in data["tasks"] if t["task_id"] == task_id), None)
        if task is None:
            return False
        self._check_template_gate(data, task, decision_id)
        task["assigned_to"] = agent_id
        task["status"] = "assigned"
        if task.get("started_at") is None:
            task["started_at"] = _now()
        if task.get("milestone"):
            self._refresh_milestone_status(data, task["milestone"])
        self._save(data)
        return True

    def list_tasks(
        self,
        status: Optional[str] = None,
        milestone: Optional[str] = None,
        assigned_to: Optional[str] = None,
    ) -> list:
        """Return tasks filtered by status, milestone, or assignee."""
        data = self._load()
        tasks = data["tasks"]
        if status:
            tasks = [t for t in tasks if t["status"] == status]
        if milestone:
            tasks = [t for t in tasks if t["milestone"] == milestone]
        if assigned_to:
            tasks = [t for t in tasks if t.get("assigned_to") == assigned_to]
        return tasks

    def get_blocked(self) -> list:
        """Return all blocked tasks."""
        return self.list_tasks(status="blocked")

    def get_ready(self) -> list:
        """Return tasks with status 'planned' whose dependencies are all completed."""
        data = self._load()
        completed_ids = {t["task_id"] for t in data["tasks"] if t["status"] == "completed"}
        return [
            t for t in data["tasks"]
            if t["status"] == "planned"
            and all(dep in completed_ids for dep in t.get("dependencies", []))
        ]

    # ------------------------------------------------------------------
    # Dependency chain
    # ------------------------------------------------------------------

    def get_dependency_chain(self, task_id: str) -> list:
        """
        Return the full transitive dependency chain for a task (BFS).
        Returns list of task_ids in dependency order (shallowest first).
        Raises ValueError on circular dependencies.
        """
        data = self._load()
        task_index = {t["task_id"]: t for t in data["tasks"]}

        if task_id not in task_index:
            raise ValueError(f"Task not found: {task_id}")

        visited = []
        queue = list(task_index[task_id].get("dependencies", []))
        seen = set()

        while queue:
            tid = queue.pop(0)
            if tid in seen:
                continue
            if tid == task_id:
                raise ValueError(f"Circular dependency detected involving {task_id}")
            seen.add(tid)
            visited.append(tid)
            dep_task = task_index.get(tid)
            if dep_task:
                queue.extend(dep_task.get("dependencies", []))

        return visited

    # ------------------------------------------------------------------
    # Progress reports
    # ------------------------------------------------------------------

    def produce_progress_report(self, milestone_id: Optional[str] = None) -> dict:
        """
        Generate a progress report.
        If milestone_id is given, scope the report to that milestone.
        Otherwise report on the full project.
        """
        data = self._load()
        now = _now()

        if milestone_id:
            ms_status = self.get_milestone_status(milestone_id)
            tasks = [t for t in data["tasks"]
                     if t["milestone"] == milestone_id]
            scope = f"milestone:{milestone_id}"
        else:
            tasks = data["tasks"]
            scope = "project"
            ms_status = None

        total = len(tasks)
        counts = {s: 0 for s in VALID_TASK_STATUSES}
        for t in tasks:
            counts[t["status"]] = counts.get(t["status"], 0) + 1

        completed = counts["completed"]
        pct = round(completed / total * 100, 1) if total > 0 else 0.0

        blocked_tasks = [t for t in tasks if t["status"] == "blocked"]
        over_effort_tasks = [t for t in tasks if t.get("over_effort")]
        in_progress = [t for t in tasks if t["status"] == "in_progress"]

        report = {
            "project_id": self.project_id,
            "generated_at": now,
            "scope": scope,
            "total_tasks": total,
            "pct_complete": pct,
            "by_status": counts,
            "milestone_status": ms_status,
            "in_progress_tasks": [
                {"task_id": t["task_id"], "description": t["description"],
                 "assigned_to": t.get("assigned_to")}
                for t in in_progress
            ],
            "blocked_tasks": [
                {"task_id": t["task_id"], "description": t["description"],
                 "blocker": t.get("blocker_description", "")}
                for t in blocked_tasks
            ],
            "over_effort_tasks": [
                {"task_id": t["task_id"], "description": t["description"],
                 "estimated": t["estimated_effort"],
                 "actual": t.get("actual_effort")}
                for t in over_effort_tasks
            ],
            "risks": [
                "Tasks blocked: escalation required" if blocked_tasks else None,
                "Over-effort tasks detected: re-scope may be needed" if over_effort_tasks else None,
            ],
        }
        report["risks"] = [r for r in report["risks"] if r]
        return report

    # ------------------------------------------------------------------
    # Execution plan
    # ------------------------------------------------------------------

    def produce_execution_plan(
        self,
        product_plan_path: str,
        approved_by: str = "master_orchestrator",
    ) -> dict:
        """
        Compile the full execution plan from current board state.
        Writes execution_plan.yaml to disk and returns the plan dict.
        """
        data = self._load()
        now = _now()

        plan = {
            "project_id": self.project_id,
            "created_at": now,
            "created_by": "project_manager_agent",
            "approved_by": approved_by,
            "approval_status": "pending_master_review",
            "product_plan_source": product_plan_path,
            "milestones": data["milestones"],
            "tasks": data["tasks"],
            "total_tasks": len(data["tasks"]),
            "total_milestones": len(data["milestones"]),
            "task_count_by_effort": self._count_by_field(data["tasks"], "estimated_effort"),
            "dependency_summary": {
                t["task_id"]: t.get("dependencies", [])
                for t in data["tasks"]
                if t.get("dependencies")
            },
        }

        self._ensure_dir()
        with open(self.plan_path, "w", encoding="utf-8") as f:
            yaml.dump(plan, f, default_flow_style=False,
                      allow_unicode=True, sort_keys=False)

        return plan

    @staticmethod
    def _count_by_field(items: list, field: str) -> dict:
        counts: dict = {}
        for item in items:
            val = item.get(field, "unknown")
            counts[val] = counts.get(val, 0) + 1
        return counts

    # ------------------------------------------------------------------
    # Blocker alerts
    # ------------------------------------------------------------------

    def build_blocker_alert(self, task_id: str) -> dict:
        """
        Build a blocker alert record for a blocked task.
        Suitable for appending to shared state execution.blocker_alerts.
        """
        task = self.get_task(task_id)
        if task is None:
            raise ValueError(f"Task not found: {task_id}")
        if task["status"] != "blocked":
            raise ValueError(f"Task {task_id} is not blocked (status={task['status']})")

        return {
            "alert_id": f"block-{task_id}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}",
            "task_id": task_id,
            "task_description": task["description"],
            "milestone": task["milestone"],
            "assigned_to": task.get("assigned_to"),
            "blocker_description": task.get("blocker_description", ""),
            "raised_at": _now(),
            "resolved": False,
            "resolved_at": None,
        }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="task_board",
        description="Task Board CLI — create, update, and query tasks and milestones",
    )
    sub = p.add_subparsers(dest="command", required=True)

    # create-task
    ct = sub.add_parser("create-task", help="Add a task to the board")
    ct.add_argument("--project-id", required=True)
    ct.add_argument("--task-json", required=True,
                    help="JSON string of task data")

    # create-milestone
    cm = sub.add_parser("create-milestone", help="Create a milestone")
    cm.add_argument("--project-id", required=True)
    cm.add_argument("--milestone-json", required=True,
                    help="JSON string of milestone data")

    # update-status
    us = sub.add_parser("update-status", help="Update a task's status")
    us.add_argument("--project-id", required=True)
    us.add_argument("--task-id", required=True)
    us.add_argument("--status", required=True,
                    choices=sorted(VALID_TASK_STATUSES))
    us.add_argument("--notes", default=None)
    us.add_argument("--blocker", default=None,
                    help="Blocker description (for status=blocked)")
    us.add_argument("--actual-effort", default=None,
                    choices=sorted(VALID_EFFORT_TIERS))
    us.add_argument("--decision-id", default=None,
                    help="Decision id recording the exception when starting a unit task "
                         "before the template unit is approved")

    # create-unit / set-unit-stage / units
    cu = sub.add_parser("create-unit", help="Add a delivery unit (week, chapter, release)")
    cu.add_argument("--project-id", required=True)
    cu.add_argument("--unit-json", required=True,
                    help='JSON: {"unit_id": ..., "title": ..., "aliases": ["Unit One"], '
                         '"template": true|false}')
    su = sub.add_parser("set-unit-stage", help="Move a unit to a stage")
    su.add_argument("--project-id", required=True)
    su.add_argument("--unit-id", required=True)
    su.add_argument("--stage", required=True, choices=list(UNIT_STAGES))
    su.add_argument("--decision-id", required=True)
    un = sub.add_parser("units", help="Print the unit table")
    un.add_argument("--project-id", required=True)
    af = sub.add_parser("add-finding", help="Open a finding on a unit")
    af.add_argument("--project-id", required=True)
    af.add_argument("--unit-id", required=True)
    af.add_argument("--finding-id", required=True)
    af.add_argument("--file", required=True)
    af.add_argument("--text", required=True, help="One line")
    cf = sub.add_parser("close-finding", help="Close an open finding of a unit")
    cf.add_argument("--project-id", required=True)
    cf.add_argument("--unit-id", required=True)
    cf.add_argument("--finding-id", required=True)
    cf.add_argument("--decision-id", required=True)
    rc = sub.add_parser("set-reviewed-commit", help="Record the commit a unit's review covered")
    rc.add_argument("--project-id", required=True)
    rc.add_argument("--unit-id", required=True)
    rc.add_argument("--sha", required=True, help="7 to 64 hex characters")

    # list
    ls = sub.add_parser("list", help="List tasks (optional filters)")
    ls.add_argument("--project-id", required=True)
    ls.add_argument("--status", default=None)
    ls.add_argument("--milestone", default=None)
    ls.add_argument("--assigned-to", default=None)

    # show
    sh = sub.add_parser("show", help="Show a task in detail")
    sh.add_argument("--project-id", required=True)
    sh.add_argument("--task-id", required=True)

    # blocked
    bl = sub.add_parser("blocked", help="Show all blocked tasks")
    bl.add_argument("--project-id", required=True)

    # milestone-status
    ms = sub.add_parser("milestone-status", help="Show milestone completion status")
    ms.add_argument("--project-id", required=True)
    ms.add_argument("--milestone-id", required=True)

    # progress-report
    pr = sub.add_parser("progress-report", help="Generate a progress report")
    pr.add_argument("--project-id", required=True)
    pr.add_argument("--milestone-id", default=None)

    # deps
    dp = sub.add_parser("deps", help="Show full dependency chain for a task")
    dp.add_argument("--project-id", required=True)
    dp.add_argument("--task-id", required=True)

    # plan
    pl = sub.add_parser("plan", help="Compile and write the execution plan")
    pl.add_argument("--project-id", required=True)
    pl.add_argument("--product-plan-path", required=True)

    # sync-from-plan
    sfp = sub.add_parser("sync-from-plan",
                         help="Populate task_board.yaml from an existing execution_plan.yaml")
    sfp.add_argument("--project-id", required=True)

    return p


def main_cli(args=None) -> int:
    p = _build_parser()
    ns = p.parse_args(args)
    board = TaskBoard(ns.project_id)

    if ns.command == "create-task":
        task_data = json.loads(ns.task_json)
        task_id = board.create_task(task_data)
        print(f"[ok] Created task: {task_id}")
        return 0

    if ns.command == "create-milestone":
        ms_data = json.loads(ns.milestone_json)
        ms_id = board.create_milestone(ms_data)
        print(f"[ok] Created milestone: {ms_id}")
        return 0

    if ns.command == "create-unit":
        print(f"[ok] Created unit: {board.create_unit(json.loads(ns.unit_json))}")
        return 0

    if ns.command == "set-unit-stage":
        board.set_unit_stage(ns.unit_id, ns.stage, ns.decision_id)
        print(f"[ok] {ns.unit_id} -> {ns.stage} ({ns.decision_id})")
        return 0

    if ns.command == "add-finding":
        board.add_finding(ns.unit_id, ns.finding_id, ns.file, ns.text)
        print(f"[ok] {ns.unit_id}: finding {ns.finding_id} open")
        return 0

    if ns.command == "close-finding":
        board.close_finding(ns.unit_id, ns.finding_id, ns.decision_id)
        print(f"[ok] {ns.unit_id}: finding {ns.finding_id} closed ({ns.decision_id})")
        return 0

    if ns.command == "set-reviewed-commit":
        board.set_reviewed_commit(ns.unit_id, ns.sha)
        print(f"[ok] {ns.unit_id}: reviewed commit {ns.sha.lower()}")
        return 0

    if ns.command == "units":
        print("\n".join(format_unit_table(board.read_units())) or "[none] No units.")
        return 0

    if ns.command == "update-status":
        try:
            found = board.update_status(
                ns.task_id, ns.status,
                notes=ns.notes,
                blocker_description=ns.blocker,
                actual_effort=ns.actual_effort,
                decision_id=ns.decision_id,
            )
        except ValueError as e:
            print(f"[error] {e}", file=sys.stderr)
            return 1
        if found:
            print(f"[ok] {ns.task_id} -> {ns.status}")
        else:
            print(f"[error] Task not found: {ns.task_id}", file=sys.stderr)
            return 1
        return 0

    if ns.command == "list":
        tasks = board.list_tasks(
            status=ns.status,
            milestone=ns.milestone,
            assigned_to=ns.assigned_to,
        )
        if not tasks:
            print("[none] No tasks found.")
            return 0
        for t in tasks:
            print(
                f"  [{t['status']:12}] {t['task_id']}  "
                f"effort={t['estimated_effort']}  "
                f"ms={t['milestone']}"
            )
            print(f"    {t['description']}")
        return 0

    if ns.command == "show":
        task = board.get_task(ns.task_id)
        if task is None:
            print(f"[error] Task not found: {ns.task_id}", file=sys.stderr)
            return 1
        import yaml as _yaml
        print(_yaml.dump(task, default_flow_style=False, allow_unicode=True))
        return 0

    if ns.command == "blocked":
        blocked = board.get_blocked()
        if not blocked:
            print("[ok] No blocked tasks.")
            return 0
        print(f"{len(blocked)} blocked task(s):")
        for t in blocked:
            print(f"  {t['task_id']}: {t['description']}")
            print(f"    blocker: {t.get('blocker_description', '—')}")
        return 0

    if ns.command == "milestone-status":
        status = board.get_milestone_status(ns.milestone_id)
        import yaml as _yaml
        print(_yaml.dump(status, default_flow_style=False, allow_unicode=True))
        return 0

    if ns.command == "progress-report":
        report = board.produce_progress_report(milestone_id=ns.milestone_id)
        import yaml as _yaml
        print(_yaml.dump(report, default_flow_style=False, allow_unicode=True))
        return 0

    if ns.command == "deps":
        try:
            chain = board.get_dependency_chain(ns.task_id)
            if not chain:
                print(f"[none] {ns.task_id} has no dependencies.")
            else:
                print(f"Dependency chain for {ns.task_id}:")
                for tid in chain:
                    print(f"  {tid}")
        except ValueError as e:
            print(f"[error] {e}", file=sys.stderr)
            return 1
        return 0

    if ns.command == "plan":
        plan = board.produce_execution_plan(ns.product_plan_path)
        print(f"[ok] Execution plan written: {board.plan_path}")
        print(f"     Tasks: {plan['total_tasks']}  Milestones: {plan['total_milestones']}")
        return 0

    if ns.command == "sync-from-plan":
        try:
            added = board.sync_from_execution_plan()
            print(f"[ok] Synced {added} task(s) from execution_plan.yaml -> task_board.yaml")
        except FileNotFoundError as e:
            print(f"[error] {e}", file=sys.stderr)
            return 1
        return 0

    p.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main_cli())
