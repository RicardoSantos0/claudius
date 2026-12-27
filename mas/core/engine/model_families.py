"""Model families: a route names `opus`, a receipt records `claude-opus-5-6`.

A provider catalog declares its families once: how an ID of each looks and the
known versions, newest first. A model that is no family name keeps its exact
meaning. Each candidate stores what it accepts, so a later configuration change
does not alter a verdict.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Iterable, Mapping

_VERSION = r"([0-9]{1,2})(?:%s([0-9]{1,2}))?"
# `-YYYYMMDD` or `-YYYY-MM-DD` at the very end.
_SNAPSHOT = re.compile(r"-20[0-9]{2}(-?)(?:0[1-9]|1[0-2])\1(?:0[1-9]|[12][0-9]|3[01])\Z")


def catalog_families(llm: Mapping[str, Any], provider: str, model: str) -> dict[str, Any] | None:
    """Return the accept rule when `model` is a family name of `provider`."""
    for catalog in (llm.get("provider_catalogs", {}) or {}).values():
        family = (catalog.get("families", {}) or {}).get(model)
        if family and provider in (catalog.get("provider"), catalog.get("opencode_provider")):
            return {
                "family": model,
                "id": str(family["id"]),
                "separator": str(catalog.get("version_separator", ".")),
                # The API prefix (`gemini/`) belongs to the catalog's own provider.
                "prefix": str(catalog.get("api_prefix", "")),
                "launch_prefix": (
                    str(catalog.get("api_prefix", ""))
                    if provider == catalog.get("provider") else ""
                ),
                "known": [str(value) for value in family["known"]],
            }
    return None


def _number(version: str) -> tuple[int, int]:
    major, _, minor = version.partition(".")
    return int(major), int(minor or 0)


def version_of(rule: Mapping[str, Any], model: str) -> tuple[int, int] | None:
    """The version of a family ID; None for anything else, variants included."""
    version = _VERSION % re.escape(rule["separator"])
    pattern = re.escape(rule["id"]).replace(re.escape("{version}"), version)
    if rule.get("prefix"):
        pattern = f"(?:{re.escape(rule['prefix'])})?{pattern}"
    match = re.fullmatch(pattern, model.lower())
    return (int(match[1]), int(match[2] or 0)) if match else None


def undated(provider: str, model: str) -> str:
    """The name without one snapshot date, or without Claude Code's `[1m]`.

    Receipts read it; a launch never does.
    """
    if provider == "anthropic" and model.endswith("[1m]"):
        return model.removesuffix("[1m]")
    return _SNAPSHOT.sub("", model)


def _bare(provider: str, model: str) -> str:
    """The name without `[1m]` and without a date, for ceilings, exclusions and availability."""
    if provider == "anthropic":
        model = model.removesuffix("[1m]")
    return _SNAPSHOT.sub("", model)


def _is_snapshot(model: str) -> bool:
    return bool(_SNAPSHOT.search(model.removesuffix("[1m]")))


def ceiling(
    rule: Mapping[str, Any], primary: Mapping[str, Any], fallback: Mapping[str, Any]
) -> str | None:
    """What a family fallback of an exact primary must stay below, if anything.

    A primary of another family has no version to compare: a `previous` fallback then
    stays below the newest known one, and any other is free.
    The pin's provider does not matter: a fallback is never newer than the pin.
    """
    version = version_of(rule, _family_name(str(fallback["provider"]), str(primary["model"])))
    if fallback.get("previous"):
        return _text(version or max(map(_number, rule["known"])))
    return _text(version) if version else None


def _family_name(provider: str, model: str) -> str:
    """A pinned name as `provider` calls it: no `provider/`, date or `[1m]`."""
    provider = provider.lower()
    return _bare(provider, model.lower().removeprefix(f"{provider}/"))


def same_model(
    llm: Mapping[str, Any], catalog: Mapping[str, Any], surface: str, pin: Mapping[str, Any]
) -> dict[str, str] | None:
    """The pinned model under another name it can be called by, if there is one.

    A model the catalog's families know goes to the catalog's own provider; any
    other keeps its provider and only loses a date or `[1m]`.
    """
    provider, model = str(pin["provider"]), str(pin["model"])
    own = str(
        (surface == "opencode" and catalog.get("opencode_provider"))
        or catalog.get("provider") or provider
    )
    name = _family_name(own, model)
    for family in catalog.get("families", {}) or {}:
        rule = catalog_families(llm, own, family)
        if rule and version_of(rule, name):
            if own != provider:  # LiteLLM calls need the API prefix
                name = rule["launch_prefix"] + name.removeprefix(rule["prefix"])
            break
    else:
        own, name = provider, _bare(provider.lower(), model)
    if (own, name.lower()) == (provider, model.lower()) or catalog_families(llm, own, name):
        return None
    return {"provider": own, "model": name}


def _render(rule: Mapping[str, Any], version: tuple[int, int]) -> str:
    major, minor = version
    text = f"{major}{rule['separator']}{minor}" if minor else str(major)
    return rule.get("launch_prefix", "") + rule["id"].replace("{version}", text)


def accepts(candidates: Iterable[Any], provider: str, model: str) -> bool:
    """The one receipt check: manual ingest, autonomous runner and canary."""
    provider, model = provider.lower(), model.lower()
    for candidate in candidates:
        if not isinstance(candidate, Mapping) or candidate.get("excluded"):
            continue
        if str(candidate.get("provider") or "").lower() != provider:
            continue
        rule = candidate.get("accepts")
        if not rule:
            pinned = str(candidate.get("model") or "").lower()
            # A snapshot, or `[1m]`, of the pinned version is that model; a pinned
            # snapshot is itself only.
            if model == pinned or (
                not _is_snapshot(pinned)
                and undated(provider, model) == undated(provider, pinned)
            ):
                return True
            continue
        version = version_of(rule, undated(provider, model))
        only, below = rule.get("only"), rule.get("below")
        if (
            version is not None
            and version not in map(_number, rule.get("exclude", []))
            and (only is None or version in map(_number, only))
            and (below is None or version < _number(below))
        ):
            return True
    return False


def describe(candidate: Mapping[str, Any]) -> str:
    """`provider/model`, or the ID format a family candidate accepts."""
    rule = candidate.get("accepts")
    model = rule["id"].replace("{version}", "<version>") if rule else candidate.get("model")
    return f"{candidate.get('provider')}/{model}".lower()


def _text(version: tuple[int, int]) -> str:
    return f"{version[0]}.{version[1]}" if version[1] else str(version[0])


def constrain(
    llm: Mapping[str, Any],
    candidate: dict[str, Any],
    available: set[str] | None,
    excluded: set[str] | None,
) -> str | None:
    """Apply `--available-model` / `--exclude-model`; return the rejection, if any.

    An entry is a family name or a model ID, with or without `provider/`.
    """
    provider = str(candidate["provider"])
    model = str(candidate["model"])

    # opencode names a provider by its own name, such as `google` for `litellm`.
    providers = {provider.lower()} | {
        str(catalog.get("provider", "")).lower()
        for catalog in (llm.get("provider_catalogs", {}) or {}).values()
        if catalog.get("opencode_provider") == provider
    }

    def names(values: set[str]) -> set[str]:
        return values | {value.removeprefix(f"{p}/") for value in values for p in providers}

    rule = candidate.get("accepts")
    if rule:
        family = rule["family"]

        def versions(values: set[str]) -> list[str]:
            found = {version_of(rule, value) for value in values} - {None}
            return [_text(version) for version in sorted(found)]

        if excluded:
            if family in names(excluded):
                candidate["excluded"] = True
            rule["exclude"] = versions(
                {_bare(provider.lower(), value) for value in names(excluded)}
            )
        if available is not None and family not in names(available):
            rule["only"] = versions(names(available))
            if not rule["only"]:
                candidate["excluded"] = True
                return "is unavailable in the active client/plan"
        return "is excluded by the active plan" if candidate.get("excluded") else None

    # A date, `[1m]` or the API prefix on either side does not change the model named.
    name = _bare(provider.lower(), model.lower())
    own = {name}
    for catalog in (llm.get("provider_catalogs", {}) or {}).values():
        for family in catalog.get("families", {}) or {}:
            exact_rule = catalog_families(llm, provider, family)
            if exact_rule and version_of(exact_rule, name):
                bare = name.removeprefix(exact_rule["prefix"])
                own |= {family, bare, exact_rule["prefix"] + bare}

    def named(values: set[str]) -> bool:
        return any(_bare(provider.lower(), value) in own for value in names(values))

    if excluded and named(excluded):
        candidate["excluded"] = True
        return "is excluded by the active plan"
    if available is not None and not named(available):
        return "is unavailable in the active client/plan"
    return None


def launch(candidate: dict[str, Any], surface: str, live: bool) -> None:
    """Set the model a family candidate launches, and where that ID came from.

    Claude Code takes the family name; Codex and API calls need an ID. `live` is
    set only where a provider call follows, so listing commands stay offline.
    """
    rule = candidate.get("accepts")
    previous = candidate.pop("previous", False)
    if not rule or candidate.get("excluded"):
        return
    exclude = set(map(_number, rule.get("exclude", [])))
    only, below = rule.get("only"), rule.get("below")
    known = sorted(map(_number, rule["known"]), reverse=True)
    # An available version may be newer than the known list.
    declared = sorted({*known, *map(_number, only or [])}, reverse=True)

    def allowed(version: tuple[int, int]) -> bool:
        return (
            version not in exclude
            and (only is None or _text(version) in only)
            and (below is None or version < _number(below))
        )

    provider = str(candidate["provider"])
    # The alias follows the newest version, so it is unsafe once that may be refused.
    if (
        surface == "claude" and provider == "anthropic" and not previous
        and only is None and below is None and not any(version >= known[0] for version in exclude)
    ):
        candidate["model"], candidate["model_source"] = rule["family"], "family_alias"
        return
    listed: Iterable[str] = ()
    source = "known_versions"
    if surface == "codex":
        listed, source = codex_models(), "codex_models_cache"
    elif live:
        listed, source = provider_models(provider), "provider_model_list"
    found = {version_of(rule, str(model)) for model in listed} - {None}
    pool = sorted(filter(allowed, found), reverse=True)
    if not pool:
        pool, source = list(filter(allowed, declared)), "known_versions"
    # Under a ceiling the newest version left is already the previous one.
    if previous and below is None and pool:
        older = pool[1:]
        if not older:
            older = [v for v in declared if v < pool[0] and allowed(v)]
            source = "known_versions"
        pool = older
    if not pool:
        candidate["excluded"] = True
        return
    if source == "known_versions" and pool[0] not in known:
        source = "available_models"
    candidate["model"], candidate["model_source"] = _render(rule, pool[0]), source


def codex_models() -> list[str]:
    """The models Codex can run and lists, from its own cache."""
    home = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex")
    try:
        data = json.loads((home / "models_cache.json").read_text(encoding="utf-8"))
        return [str(m["slug"]) for m in data["models"] if m.get("visibility") == "list"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []


def provider_models(provider: str) -> tuple[str, ...]:
    """The provider's model list, empty when it cannot be read."""
    from core.engine.agent_runner import AgentRunner

    try:
        return tuple(AgentRunner(model="", provider=provider).list_models())
    except Exception:  # an unreadable list means the known versions
        return ()
