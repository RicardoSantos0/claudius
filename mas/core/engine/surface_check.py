"""Compare each surface's routes with the models its client lists.

Read-only: it reads the list a client keeps or prints and writes nothing. Each
surface and tier gets one row with status `ok`, `model not listed`,
`client not installed` or `list not readable`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

from core.engine import model_families
from core.engine.execution_profile_router import VALID_PROFILES, ExecutionProfileRouter

OK, NOT_LISTED = "ok", "model not listed"
NOT_INSTALLED, UNREADABLE = "client not installed", "list not readable"
TIMEOUT_SECONDS = 10
# A model ID has at least one separator, which drops headers and most prose.
_MODEL_ID = re.compile(r"[A-Za-z0-9._]+(?:[:/-][A-Za-z0-9._]+)+")


def _run(command: list[str]) -> str | None:
    """What the client prints, or None. Not `subprocess.run`: on Windows it waits
    after a timeout for the children of a `.cmd` launcher."""
    try:
        process = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
        )
        try:
            output, _ = process.communicate(timeout=TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            return None
    except OSError:
        return None
    return output if process.returncode == 0 else None


def _printed_models(*command: str) -> set[str] | None:
    """The first column of a printed list, one model per line."""
    words = (line.split()[:1] for line in (_run(list(command)) or "").splitlines())
    return {w[0] for w in words if w and _MODEL_ID.fullmatch(w[0])} or None


def copilot_cache() -> Path:
    """The VS Code state database that holds Copilot's model catalogue."""
    if os.name == "nt":
        base = Path(os.getenv("APPDATA") or Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "Code" / "User" / "globalStorage" / "state.vscdb"


def _copilot_models() -> set[str] | None:
    connection = sqlite3.connect(
        copilot_cache().resolve().as_uri() + "?mode=ro", uri=True, timeout=1
    )
    try:
        row = connection.execute(
            "SELECT value FROM ItemTable WHERE key = 'chat.cachedLanguageModels.v2'"
        ).fetchone()
    finally:
        connection.close()
    if not row:
        return None
    return {
        str(entry["metadata"]["id"])
        for entry in json.loads(row[0])
        if entry["metadata"]["vendor"] in ("copilot", "agent-host-copilotcli")
    } or None


def _client_models(surface: str) -> tuple[bool, set[str] | None]:
    """Whether the surface's client is installed, and the models it lists."""
    home = Path.home()
    if surface == "claude":  # Claude Code keeps no model list.
        return bool(shutil.which("claude")) or (home / ".claude").is_dir(), None
    if surface == "codex":
        folder = Path(os.getenv("CODEX_HOME") or home / ".codex")
        if not (folder.is_dir() or shutil.which("codex")):
            return False, None
        return True, set(model_families.codex_models()) or None
    if surface == "copilot":
        if not copilot_cache().is_file():
            return bool(shutil.which("copilot")), None
        return True, _copilot_models()
    if surface == "antigravity":
        local = home / ".gemini" / "bin" / ("agy.exe" if os.name == "nt" else "agy")
        agy = shutil.which("agy") or (str(local) if local.is_file() else None)
        return bool(agy), _printed_models(agy, "models") if agy else None
    command = {"opencode": ("opencode", "models"), "local": ("ollama", "list")}.get(surface)
    if not command:
        return True, None
    path = shutil.which(command[0])
    return bool(path), _printed_models(path, command[1]) if path else None


def _is_listed(surface: str, candidate: dict[str, Any], listed: set[str]) -> bool:
    provider = str(candidate["provider"])
    if surface == "opencode":  # opencode prints `provider/model`
        listed = listed | {
            name.removeprefix(f"{provider}/") for name in listed
            if name.startswith(f"{provider}/")
        }
    return any(model_families.accepts([candidate], provider, name) for name in listed)


def check_surfaces(config: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """One row per configured surface and tier."""
    router = ExecutionProfileRouter(config)
    rows = []
    for surface in router.llm.get("surfaces", {}) or {}:
        if surface == "generic":  # no client behind it
            continue
        try:
            installed, listed = _client_models(surface)
        except Exception:  # an unreadable list is a result, not an error
            installed, listed = True, None
        for tier in VALID_PROFILES:
            models: list[str] = []
            missing: list[str] = []
            detail = ""
            try:
                candidates = [
                    c for c in router.resolve(
                        "surface_check", explicit_profile=tier, surface=surface,
                        excluded_models=[],
                    ).candidates
                    if not c.get("excluded")
                ]
            except ValueError as exc:
                candidates, detail = [], f"route not resolved: {exc}"
            for candidate in candidates:
                name = str(candidate["model"])
                if surface == "opencode" and "/" not in name:
                    name = f"{candidate['provider']}/{name}"
                models.append(name)
                if listed and not _is_listed(surface, candidate, listed):
                    missing.append(name)
            if not installed:
                status, missing = NOT_INSTALLED, []
            elif detail or listed is None:
                status = UNREADABLE
            else:
                status = NOT_LISTED if missing else OK
            rows.append({
                "surface": surface, "tier": tier, "status": status,
                "models": models, "missing": missing, "detail": detail,
            })
    return rows


def doctor_checks(config: dict[str, Any] | None = None) -> list[tuple[str, str, str]]:
    """`mas doctor` lines, one per surface; a warning at worst, never a failure.

    `MAS_SURFACE_CHECK=off` skips the check, so that no client is run or read.
    """
    if os.getenv("MAS_SURFACE_CHECK") == "off":
        return []
    try:
        rows = check_surfaces(config)
    except Exception as exc:
        return [("warn", "surface_check", f"check failed: {type(exc).__name__}: {exc}")]
    lines = []
    for surface in dict.fromkeys(row["surface"] for row in rows):
        own = [row for row in rows if row["surface"] == surface]
        parts = []
        for row in own:
            note = row["detail"] or ", ".join(row["missing"])
            parts.append(f"{row['tier']} {row['status']}" + (f" ({note})" if note else ""))
        # Claude Code has no list to read, so that alone is not worth a warning.
        warn = any(
            row["status"] == NOT_LISTED
            or (row["status"] == UNREADABLE and (surface != "claude" or row["detail"]))
            for row in own
        )
        lines.append(("warn" if warn else "ok", f"surface_{surface}", "; ".join(parts)))
    return lines
