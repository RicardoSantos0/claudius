"""`mas model-catalogs --update`: refresh a catalog from a list that costs nothing.

A catalog is stamped with today's date only when every model its routes use is
listed; newer versions of its families are added then. No replacement is ever
chosen. Only the affected lines of `system_config.yaml` are edited, and the
result is parsed to prove that nothing else changed.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import tempfile
import urllib.request
from datetime import date
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

from core.engine import model_families, surface_check
from core.engine.execution_profile_router import VALID_PROFILES, ExecutionProfileRouter
from core.utils import config as config_module


class _Refused(Exception):
    """The reason why a catalog was left as it is."""


def catalog_checks(config: dict[str, Any] | None = None) -> list[tuple[str, str, str]]:
    """`mas doctor` lines: a warning per old catalog, a failure per broken one."""
    router = ExecutionProfileRouter(config)
    catalogs = router.llm.get("provider_catalogs", {}) or {}
    lines = []
    for name, catalog in catalogs.items():
        try:
            warning = router._validate_catalog_lifecycle(name, catalog)
        except ValueError as exc:
            lines.append(("fail", "model_catalog_lifecycle", str(exc)))
            continue
        if warning:
            lines.append(("warn", "model_catalog_lifecycle", warning))
    return lines or [(
        "ok", "model_catalog_lifecycle",
        f"{len(catalogs)} catalog(s) active and within validation age",
    )]


def update_catalogs(
    name: str | None = None,
    reviewed: bool = False,
    *,
    path: Path | None = None,
    today: date | None = None,
) -> tuple[int, str]:
    """Update one catalog or all of them; return the exit code and the report."""
    if path is None:
        load_dotenv(config_module.REPO_ROOT / ".env")  # a provider key may be there
        path = config_module.ROOT / "system_config.yaml"
    path = path.resolve()
    if reviewed and not name:
        return 1, "--reviewed needs a catalog name: nobody reviews every source at once"
    try:
        catalogs = _parse(path.read_bytes())["llm"].get("provider_catalogs", {}) or {}
        names = list(catalogs.keys())
    except (OSError, ValueError, yaml.YAMLError, KeyError, TypeError, AttributeError) as exc:
        return 1, (f"{path} cannot be read as a configuration ({type(exc).__name__}), so "
                   "nothing was changed. Restore the file, then run again.")
    if name and name not in catalogs:
        return 1, f"unknown provider catalog {name!r}; available: {', '.join(catalogs)}"
    code, report = 0, []
    for each in [name] if name else names:
        try:
            report.append(_update_one(path, each, reviewed, today or date.today()))
        except _Refused as exc:
            code = 1
            report.append(f"{each}: not updated. {exc}")
        except Exception as exc:  # one catalog never stops the others
            code = 1
            report.append(f"{each}: not updated. {type(exc).__name__}: {exc}")
    return code, "\n".join(report)


def _parse(raw: bytes) -> dict[str, Any]:
    return yaml.safe_load(raw.decode("utf-8-sig"))


def _update_one(path: Path, name: str, reviewed: bool, today: date) -> str:
    before = path.read_bytes()
    config = _parse(before)
    catalog = config["llm"]["provider_catalogs"][name]
    newer: dict[str, list[str]] = {}
    source = "date set by hand"
    if not reviewed:
        source, listed = _listed(name, catalog)
        newer = _compare(config["llm"], catalog, listed)
    stamp = str(catalog.get("validated_at")) != today.isoformat()
    if not (stamp or newer):
        return f"{name}: already current ({source})"
    after, changes = _edit(before, config, name, today if stamp else None, newer)
    _write(path, before, after)
    return "\n".join([f"{name}: updated ({source})", *changes])


def _listed(name: str, catalog: dict[str, Any]) -> tuple[str, set[str]]:
    """The first list that can be read: the client's own, then the provider's."""
    provider = str(catalog.get("provider", ""))
    prefix = f"{catalog.get('opencode_provider') or provider}/"
    for client, surface, label in (
        ("openai", "codex", "the Codex model cache"),
        ("ollama", "local", "`ollama list`"),
    ):
        if provider == client:
            listed = surface_check._client_models(surface)[1]
            if listed:
                return label, listed
    printed = surface_check._client_models("opencode")[1] or set()
    own = {model.removeprefix(prefix) for model in printed if model.startswith(prefix)}
    if own:
        return "`opencode models`", own
    variable = str(catalog.get("credential_env") or "")
    key = os.getenv(variable) if variable else None
    if key:
        url = str(catalog.get("models_url") or "")
        listed = (_fetch_models(url, key) if url
                  else set(model_families.provider_models(provider)))
        if listed:
            return "the provider's model list", listed
    reason = (f"{variable} is set but the provider returned no list" if key
              else f"{variable or 'a provider key'} is not set")
    raise _Refused(
        f"No model list could be read: no client here lists {prefix}... and {reason}. "
        f"Either set the key and run again, or check {catalog.get('source_url')} and "
        f"run `mas model-catalogs --update {name} --reviewed`."
    )


def _fetch_models(url: str, key: str) -> set[str]:
    """An OpenAI-style model list; used only for a catalog that names its URL."""
    if not url.startswith("https://"):
        raise _Refused("models_url must be HTTPS")
    request = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {key}", "User-Agent": "mas"}
    )
    with urllib.request.urlopen(request, timeout=surface_check.TIMEOUT_SECONDS) as reply:
        return {str(entry["id"]) for entry in json.load(reply)["data"]}


def _compare(
    llm: dict[str, Any], catalog: dict[str, Any], listed: set[str]
) -> dict[str, list[str]]:
    """Refuse when a routed model is missing; return the newer family versions."""
    provider = str(catalog.get("provider", ""))
    found: dict[str, set[tuple[int, int]]] = {}
    for family in catalog.get("families", {}) or {}:
        rule = model_families.catalog_families({"provider_catalogs": {"c": catalog}},
                                               provider, family)
        versions = {model_families.version_of(rule, model) for model in listed}
        found[family] = versions - {None}
    missing = []
    for profile in VALID_PROFILES:
        target = (catalog.get("profiles", {}) or {}).get(profile) or {}
        target = {"model": target} if isinstance(target, str) else target
        for entry in [target, *(target.get("fallbacks", []) or [])]:
            model = entry if isinstance(entry, str) else entry.get("model")
            if not model or model in missing:
                continue
            if not (found[model] if model in found else model in listed):
                missing.append(model)
    if missing:
        raise _Refused(
            f"Routed model not listed: {', '.join(missing)}. The list offers: "
            f"{', '.join(sorted(listed))}. Change the route by hand if one of these "
            "should replace it."
        )
    newer = {}
    for family, versions in found.items():
        known = [str(v) for v in catalog["families"][family]["known"]]
        newest = max(map(model_families._number, known))
        above = sorted((v for v in versions if v > newest), reverse=True)
        if above:
            newer[family] = [model_families._text(v) for v in above]
    return newer


def _block(lines: list[str], start: int, end: int, key: str) -> tuple[int, int]:
    """The lines under `key:`, searched between `start` and `end`."""
    header = re.compile(rf"( *){re.escape(key)}:[ \t]*(#.*)?\r?\n?")
    for index in range(start, end):
        match = header.fullmatch(lines[index])
        if not match:
            continue
        indent = len(match[1])
        for after in range(index + 1, end):
            text = lines[after].strip()
            if text and not text.startswith("#") and (
                len(lines[after]) - len(lines[after].lstrip(" ")) <= indent
            ):
                return index + 1, after
        return index + 1, end
    raise _Refused(f"The file has another shape than expected: no `{key}:` block.")


def _edit(
    raw: bytes,
    config: dict[str, Any],
    name: str,
    today: date | None,
    newer: dict[str, list[str]],
) -> tuple[bytes, list[str]]:
    lines = re.split(r"(?<=\n)", raw.decode("utf-8"))
    start, end = _block(lines, 0, len(lines), "provider_catalogs")
    start, end = _block(lines, start, end, name)
    expected = copy.deepcopy(config)
    catalog = expected["llm"]["provider_catalogs"][name]
    changes: list[str] = []

    def replace(pattern: str, make: Any, what: str) -> re.Match[str]:
        for index in range(start, end):
            match = re.match(pattern, lines[index])
            if match:
                old, lines[index] = lines[index], make(match) + lines[index][match.end():]
                changes.append(f"  line {index + 1}: {old.strip()} -> {lines[index].strip()}")
                return match
        raise _Refused(f"The file has another shape than expected: no {what} line.")

    if today:
        match = replace(
            r"""( +validated_at:[ \t]*)(["']?)\d{4}-\d{2}-\d{2}\2""",
            lambda m: f"{m[1]}{m[2]}{today.isoformat()}{m[2]}",
            "`validated_at`",
        )
        catalog["validated_at"] = today.isoformat() if match[2] else today
    for family, versions in newer.items():
        written: list[str] = []

        def quoted(match: re.Match[str]) -> str:
            # The text as written, not as YAML reads it: an unquoted 6.10 is 6.1 there.
            old = [item.strip().strip("\"'") for item in match[2].split(",")]
            written[:] = [*(v for v in versions if v not in old), *filter(None, old)]
            quote = "'" if "'" in match[2] else '"'
            return match[1] + ", ".join(f"{quote}{v}{quote}" for v in written) + "]"

        replace(
            rf"""( +{re.escape(family)}:[ \t]*\{{.*\bknown:[ \t]*\[)([^\]\r\n]*)\]""",
            quoted,
            f"flow-style `{family}` family",
        )
        catalog["families"][family]["known"] = written
    after = "".join(lines).encode("utf-8")
    if _parse(after) != expected:
        raise _Refused(
            "The file has another shape than expected: the line edit would change "
            "more than the date and the versions."
        )
    return after, changes


def _write(path: Path, before: bytes, after: bytes) -> None:
    """Replace the file atomically, unless it is read-only or changed meanwhile."""
    if not os.access(path, os.W_OK):
        raise _Refused(f"{path} is read-only.")
    handle, temporary = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(after)
        shutil.copymode(path, temporary)
        if path.read_bytes() != before:
            raise _Refused(f"{path} changed while the list was read; run again.")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
