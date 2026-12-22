"""
Checkpoint Writer
Generates a CHECKPOINT.md file for the active project, capturing enough
context for a fresh session to resume without manual reconstruction.

Called automatically after:
  - every handoff accept() in HandoffEngine
  - every phase transition write() in SharedStateManager

Usage as library:
    from core.engine.checkpoint_writer import CheckpointWriter
    cw = CheckpointWriter("proj-YYYYMMDD-NNN-session-scheduler")
    cw.write()

Usage as CLI:
    uv run python mas/core/engine/checkpoint_writer.py --project-id proj-YYYYMMDD-NNN-session-scheduler
"""

from __future__ import annotations

import re
import sys
import argparse
import logging
from datetime import datetime, timezone
from pathlib import Path

import yaml

try:
    from core.utils.wire_protocol import WireDecoder as _WireDecoder
    _wire_decoder = _WireDecoder()
except ImportError:
    _wire_decoder = None  # type: ignore

from core.paths import mas_root
ROOT = mas_root()   # mas/

logger = logging.getLogger(__name__)

NOTES_START = "<!-- session-notes:start -->"
NOTES_END = "<!-- session-notes:end -->"
# The notes heading and its explanation as the generator writes them, before the start marker.
_NOTES_HEAD = re.compile(
    r"## Session Notes\r?\n\r?\n_Kept as written when this file is regenerated\._\r?\n\r?\n")


def _fmt_ts(ts: str | None) -> str:
    if not ts:
        return "—"
    try:
        dt = datetime.fromisoformat(ts)
        return dt.strftime("%Y-%m-%d %H:%M UTC")
    except (ValueError, TypeError):
        return str(ts)


class CheckpointWriter:
    """
    Reads shared state for a project and renders a CHECKPOINT.md
    in the project root directory.
    """

    def __init__(self, project_id: str):
        self.project_id = project_id
        try:
            from core.utils.config import resolve_project_dir
            self.project_dir = resolve_project_dir(project_id, projects_root=ROOT / "projects")
        except Exception:
            self.project_dir = ROOT / "projects" / project_id

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def write(self) -> Path:
        """Generate or overwrite CHECKPOINT.md. Returns the path."""
        state = self._load_state()
        path = self.project_dir / "CHECKPOINT.md"
        notes = self._existing_notes(path)
        content = self._render(state) + notes
        # Bytes, not text: a text write would change the line endings of the notes.
        path.write_bytes(content.encode("utf-8"))
        return path

    def _existing_notes(self, path: Path) -> str:
        """The session-notes block of the file on disk, byte for byte, or an empty pair.

        An unreadable file raises, so that the write that follows never replaces it.
        """
        if not path.exists():
            return f"{NOTES_START}\n{NOTES_END}\n"
        text = path.read_bytes().decode("utf-8")
        start, typed, eol = self._notes_start(text)
        if start < 0:
            return f"{NOTES_START}\n{NOTES_END}\n"

        def block(kept: str) -> str:
            # Text typed between the explanation and the marker moves inside the block.
            return NOTES_START + eol + typed + kept[len(NOTES_START):] if typed else kept

        end = text.rfind(NOTES_END, start + len(NOTES_START))
        if end >= 0:
            kept = text[start:end + len(NOTES_END)]
            if text[end + len(NOTES_END):].strip():
                # Text written below the block stays inside it, behind one more end marker.
                kept = text[start:].rstrip() + "\n" + NOTES_END
            return block(kept) + "\n"
        logger.warning(
            "CHECKPOINT.md of %s has a session-notes start marker but no end marker; "
            "everything after the start marker is kept and an end marker is added",
            self.project_id)
        kept = text[start:]
        return block(kept) + ("" if kept.endswith("\n") else "\n") + NOTES_END + "\n"

    @staticmethod
    def _notes_start(text: str) -> tuple[int, str, str]:
        """Where the notes start, the text typed above that marker, and its line ending.

        The notes start at the first start marker that follows a generated heading with no other
        generated heading between them: the generated part may quote the heading (and, as the
        generator never writes a real marker there, no marker); two real blocks both stay.
        Without the heading (markers added by hand) the first start marker is used: everything
        from it on is kept, so no text can be lost to a later quote.
        """
        heads = list(_NOTES_HEAD.finditer(text))
        for index, head in enumerate(heads):
            marker = text.find(NOTES_START, head.end())
            if marker < 0:
                break
            if index + 1 < len(heads) and heads[index + 1].start() < marker:
                continue
            gap = text[head.end():marker]
            return marker, gap.strip(), "\r\n" if "\r\n" in gap else "\n"
        return text.find(NOTES_START), "", "\n"

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------

    def _render(self, state: dict) -> str:
        ci = state.get("core_identity", {})
        wf = state.get("workflow", {})
        pd = state.get("project_definition", {})
        ex = state.get("execution", {})
        spawn = state.get("spawning", {})

        project_id      = ci.get("project_id", self.project_id)
        phase           = ci.get("current_phase", "unknown")
        status          = ci.get("status", "unknown")
        request_id      = ci.get("request_id", "—")
        completed       = wf.get("completed_phases", [])
        handoff_history = wf.get("handoff_history", [])
        pending         = [h for h in handoff_history
                           if h.get("acceptance", {}).get("status") == "pending"]
        last_handoff    = handoff_history[-1] if handoff_history else None
        exec_plan       = ex.get("execution_plan_path", "—")
        risks           = ex.get("delivery_risks", [])
        spawn_count     = len(spawn.get("spawned_agents", []))

        brief_summary   = pd.get("brief_summary") or pd.get("original_brief", "")
        if isinstance(brief_summary, str) and len(brief_summary) > 300:
            brief_summary = brief_summary[:297] + "..."

        lines: list[str] = []

        lines += [
            f"# CHECKPOINT — {project_id}",
            f"> Generated: {_fmt_ts(datetime.now(timezone.utc).isoformat())}",
            "",
            "---",
            "",
            "## Identity",
            "",
            "| Field         | Value |",
            "|---------------|-------|",
            f"| Project ID    | `{project_id}` |",
            f"| Request ID    | `{request_id}` |",
            f"| Status        | `{status}` |",
            f"| Current phase | **`{phase}`** |",
            "",
        ]

        # Phase progress
        all_phases = [
            "intake", "specification", "planning", "capability_discovery",
            "execution", "review", "evaluation", "improvement", "closed",
        ]
        phase_row = []
        for p in all_phases:
            if p in completed:
                phase_row.append(f"~~{p}~~")
            elif p == phase:
                phase_row.append(f"**{p}**")
            else:
                phase_row.append(p)
        lines += [
            "## Phase Progress",
            "",
            " → ".join(phase_row),
            "",
        ]

        # Brief
        if brief_summary:
            lines += [
                "## Project Brief (summary)",
                "",
                brief_summary,
                "",
            ]

        # Execution plan
        lines += [
            "## Execution Plan",
            "",
            f"Path: `{exec_plan}`",
            "",
        ]

        # Last handoff
        lines += ["## Last Handoff", ""]
        if last_handoff:
            ho_id   = last_handoff.get("handoff_id", "—")
            frm     = last_handoff.get("from_agent", "—")
            to      = last_handoff.get("to_agent", "—")
            ho_ts   = _fmt_ts(last_handoff.get("timestamp"))
            ho_st   = last_handoff.get("acceptance", {}).get("status", "—")
            task    = last_handoff.get("task_description", "—")
            raw_payload = last_handoff.get("payload", {})
            # Expand wire format before rendering human-readable Markdown
            if _wire_decoder and isinstance(raw_payload, dict) and "_v" in raw_payload:
                raw_payload = _wire_decoder.decode(raw_payload)
            summary = raw_payload.get("summary", "—") if raw_payload else "—"
            lines += [
                "| Field     | Value |",
                "|-----------|-------|",
                f"| ID        | `{ho_id}` |",
                f"| From      | `{frm}` |",
                f"| To        | `{to}` |",
                f"| Timestamp | {ho_ts} |",
                f"| Status    | `{ho_st}` |",
                f"| Task      | {task} |",
                "",
                f"> {summary}",
                "",
            ]
        else:
            lines += ["_No handoffs yet._", ""]

        # Pending handoffs
        lines += ["## Pending Handoffs", ""]
        if pending:
            lines += ["| ID | From | To | Task |", "|---|------|----|----|"]
            for h in pending:
                lines.append(
                    f"| `{h['handoff_id']}` "
                    f"| `{h['from_agent']}` "
                    f"| `{h['to_agent']}` "
                    f"| {h['task_description']} |"
                )
            lines.append("")
        else:
            lines += ["_No pending handoffs._", ""]

        # Delivery units (prop-011)
        from core.engine.task_board import format_unit_table, load_units

        unit_lines = format_unit_table(load_units(self.project_dir / "execution" / "task_board.yaml"))
        if unit_lines:
            lines += ["## Delivery Units", "", *unit_lines, ""]

        # Stale delegation (prop-002)
        from core.engine.lifecycle_guard import (
            format_stale_delegation_block,
            stale_delegations,
        )

        stale_lines = format_stale_delegation_block(stale_delegations(state))
        if stale_lines:
            lines += ["## Stale Delegation", "", *stale_lines, ""]

        # Delivery risks
        if risks:
            lines += ["## Active Delivery Risks", ""]
            for r in risks:
                sev   = r.get("severity", "?")
                desc  = r.get("description", "—")
                lines.append(f"- **[{sev}]** {desc}")
            lines.append("")

        # Spawn count
        if spawn_count:
            lines += [
                "## Spawned Agents",
                "",
                f"{spawn_count} agent(s) spawned this project.",
                "",
            ]

        # Resume instructions
        lines += [
            "---",
            "",
            "## How to Resume",
            "",
            f"/resume-mas {project_id}",
            "",
            "```bash",
            f"uv run mas status {project_id}",
            f"uv run mas pending {project_id}",
            "```",
            "",
            "_Source of truth is this project's shared_state.yaml in this repository._",
            "",
            "## Session Notes",
            "",
            "_Kept as written when this file is regenerated._",
            "",
            "",
        ]

        # Text quoted from state must never read as a marker: a new file holds only the real pair.
        return "\n".join(lines).replace("<!-- session-notes:", "<!-- quoted session-notes:")

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _load_state(self) -> dict:
        state_path = self.project_dir / "shared_state.yaml"
        if not state_path.exists():
            raise FileNotFoundError(
                f"No shared state found for project '{self.project_id}' "
                f"(expected {state_path})"
            )
        with state_path.open(encoding="utf-8") as f:
            return yaml.safe_load(f) or {}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Write CHECKPOINT.md for a project",
        epilog="uv run python mas/core/checkpoint_writer.py --project-id proj-001",
    )
    parser.add_argument("--project-id", required=True, help="Project ID")
    ns = parser.parse_args()

    try:
        cw = CheckpointWriter(ns.project_id)
        path = cw.write()
        print(f"[ok] Checkpoint written: {path}")
        return 0
    except FileNotFoundError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
