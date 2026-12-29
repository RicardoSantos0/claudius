"""Provider-neutral semantic execution-profile routing for MAS dispatch.

Routing is deterministic and intentionally keeps provider/model identifiers at
the configuration boundary. Callers select a semantic profile (reasoning,
standard, economy); this module resolves the configured provider and model.
"""

from __future__ import annotations

import logging
import os
import uuid
import warnings
from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any, Literal, Mapping

from core.engine import model_families
from core.utils.config import load_config

ExecutionProfile = Literal["reasoning", "standard", "economy"]
VALID_PROFILES: tuple[ExecutionProfile, ...] = ("reasoning", "standard", "economy")
# The only values the `model` parameter of Claude Code's Agent tool accepts.
AGENT_TOOL_MODELS = ("sonnet", "opus", "haiku", "fable")
logger = logging.getLogger(__name__)
# Catalog warnings an autonomous run has already logged; one run is one process.
_LOGGED: set[str] = set()


class RouteConfigurationError(ValueError):
    """Raised when an explicitly selected route cannot be resolved safely."""


class RouteAuditPersistenceError(RuntimeError):
    """Raised when required route-audit persistence cannot be guaranteed."""


def _fallback_conditions(entry: Mapping[Any, Any]) -> list[Any]:
    """Return a fallback entry's `on` conditions.

    YAML 1.1 loads an unquoted `on:` key as boolean True, so workspace configs
    written before the key was quoted carry the conditions under True.
    """
    return list(entry.get("on", entry.get(True, [])) or [])


@dataclass(frozen=True)
class RouteSelection:
    agent_id: str
    phase: str
    profile: ExecutionProfile
    provider: str
    model: str
    source: str
    reason: str
    risk_level: str | None
    retry_count: int
    enforcement_capability: str
    enforced: bool
    surface: str
    surface_adapter: str
    reasoning_effort: str | None
    launch_args: list[str]
    provider_catalog: str | None
    dispatch_id: str
    candidates: list[dict[str, Any]]
    selected_candidate_index: int
    selection_status: str
    enforcement_status: str
    verification_required: bool
    legacy_fallback: bool = False
    model_source: str = "configured"
    # Absent from selections stored before release 6.
    warnings: list[str] = field(default_factory=list)
    # What to launch with if the client refuses the effort in `launch_args`.
    launch_args_replacement: str | None = None

    @property
    def family(self) -> str | None:
        """The family the selected route accepts; None for an exact model."""
        selected = self.candidates[self.selected_candidate_index]
        return (selected.get("accepts") or {}).get("family")

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if not self.launch_args_replacement:  # most surfaces have none: no key
            del data["launch_args_replacement"]
        return data


class ExecutionProfileRouter:
    """Resolve one dispatch using the canonical precedence contract.

    Precedence (highest first): explicit override, risk/retry/critical-agent
    escalation, agent override, phase mapping, legacy master/default model.
    """

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = config or load_config()
        self.llm = self.config.get("llm", {}) or {}
        self.routing = self.llm.get("routing", {}) or {}

    @property
    def manual_enforcement_capability(self) -> str:
        return str(self.routing.get("manual_enforcement_capability", "advisory"))

    def enforcement_for_surface(self, surface: str | None) -> str:
        if surface:
            surface_cfg = (self.llm.get("surfaces", {}) or {}).get(surface, {}) or {}
            if surface_cfg.get("enforcement_capability"):
                return str(surface_cfg["enforcement_capability"])
        return self.manual_enforcement_capability

    def resolve(
        self,
        agent_id: str,
        phase: str = "",
        *,
        explicit_profile: str | None = None,
        explicit_model: str | None = None,
        explicit_provider: str | None = None,
        risk_level: str | None = None,
        retry_count: int = 0,
        enforcement_capability: str | None = None,
        surface: str | None = None,
        provider_catalog: str | None = None,
        available_models: list[str] | tuple[str, ...] | set[str] | None = None,
        excluded_models: list[str] | tuple[str, ...] | set[str] | None = None,
        live: bool = False,
    ) -> RouteSelection:
        self._audit_persistence_policy()
        if bool(explicit_provider) != bool(explicit_model):
            missing = "model" if explicit_provider else "provider"
            raise RouteConfigurationError(
                "partial explicit provider/model override is unsafe: "
                f"missing explicit {missing}; provide both --provider and --model, "
                "or select a configured profile/catalog"
            )

        profile: ExecutionProfile
        provider_override: str | None = explicit_provider
        model_override: str | None = explicit_model
        source: str
        reason: str
        legacy_fallback = False

        if explicit_profile or explicit_model or explicit_provider:
            profile = self._normalize_profile(
                explicit_profile or self._profile_for_model(explicit_model) or "standard"
            )
            source = (
                "explicit_model"
                if explicit_model
                else "explicit_profile"
                if explicit_profile
                else "explicit_provider"
            )
            reason = f"{source.replace('_', ' ')} override"
        else:
            escalation = self._escalation(agent_id, risk_level, retry_count)
            if escalation:
                profile, source, reason = escalation
            else:
                agent_override = (self.llm.get("agent_overrides", {}) or {}).get(agent_id)
                if agent_override not in (None, ""):
                    profile, provider_override, model_override = self._agent_override(
                        agent_override
                    )
                    source = "agent_override"
                    reason = f"configured override for {agent_id}"
                else:
                    phase_profile = (self.llm.get("phase_profiles", {}) or {}).get(phase)
                    if phase_profile:
                        profile = self._normalize_profile(str(phase_profile))
                        source = "phase"
                        reason = f"configured mapping for phase {phase}"
                    else:
                        profile = "reasoning" if agent_id == "master_orchestrator" else "standard"
                        source = "legacy_default"
                        reason = (
                            "legacy master_model fallback"
                            if agent_id == "master_orchestrator"
                            else "legacy default_model fallback"
                        )
                        model_override = self._legacy_model(agent_id)
                        legacy_fallback = True

        surface_name = (surface or "generic").strip().lower()
        if not (provider_override and model_override):
            self._validate_environment_override(profile, surface_name)
        surface_cfg = (self.llm.get("surfaces", {}) or {}).get(surface_name, {}) or {}
        catalogs = self.llm.get("provider_catalogs", {}) or {}
        surface_catalog_env = (
            os.getenv(f"MAS_{surface_name.upper()}_CATALOG") if surface else None
        )
        configured_surface_catalog = surface_cfg.get("catalog")
        if configured_surface_catalog == "inherit":
            configured_surface_catalog = None
        if (
            surface_name == "local"
            and not (provider_override and model_override)
            and not provider_catalog
            and not surface_catalog_env
            and not os.getenv("MAS_MODEL_CATALOG")
            and not configured_surface_catalog
        ):
            raise RouteConfigurationError(
                "local surface requires an explicit provider/model pair or provider "
                "catalog; refusing to inherit the default cloud route"
            )
        env_provider_catalog = os.getenv("MAS_PROVIDER")
        if env_provider_catalog not in catalogs:
            env_provider_catalog = None
        catalog_name = str(
            provider_catalog
            or surface_catalog_env
            or os.getenv("MAS_MODEL_CATALOG")
            or configured_surface_catalog
            or env_provider_catalog
            or (self.llm.get("provider") if self.llm.get("provider") in catalogs else "")
            or self.llm.get("default_provider_catalog")
            or ""
        )
        if catalog_name and catalog_name not in catalogs:
            available = ", ".join(sorted(catalogs)) or "<none configured>"
            raise RouteConfigurationError(
                f"unknown provider catalog {catalog_name!r}; "
                f"available catalogs: {available}"
            )
        catalog_cfg = catalogs.get(catalog_name, {}) or {}
        notes: list[str] = []
        if catalog_name:
            stale = self._validate_catalog_lifecycle(catalog_name, catalog_cfg)
            if stale:
                notes.append(stale)
                if live and stale not in _LOGGED:  # a provider call follows
                    _LOGGED.add(stale)
                    logger.warning(stale)
        if live and surface is None and catalog_cfg.get("client_only"):
            raise RouteConfigurationError(
                f"provider catalog {catalog_name!r} is launched by the OpenCode client only: "
                "`mas run` has no adapter for it. Use `mas prompt <project-id> --surface "
                f"opencode --catalog {catalog_name}`."
            )
        catalog_target = (catalog_cfg.get("profiles", {}) or {}).get(profile)
        if catalog_name and catalog_target is None:
            available_profiles = ", ".join(
                sorted((catalog_cfg.get("profiles", {}) or {}).keys())
            ) or "<none configured>"
            raise RouteConfigurationError(
                f"provider catalog {catalog_name!r} is incomplete: "
                f"missing profile {profile!r}; available profiles: {available_profiles}"
            )
        if isinstance(catalog_target, str):
            catalog_target = {"model": catalog_target}
        elif catalog_target is not None and not isinstance(catalog_target, dict):
            raise RouteConfigurationError(
                f"provider catalog {catalog_name!r} profile {profile!r} must be a mapping"
            )
        if isinstance(catalog_target, dict):
            catalog_target = {
                "provider": catalog_cfg.get("provider"),
                **catalog_target,
            }
            missing_fields = [
                field for field in ("provider", "model") if not catalog_target.get(field)
            ]
            if missing_fields:
                raise RouteConfigurationError(
                    f"provider catalog {catalog_name!r} profile {profile!r} is incomplete: "
                    f"missing {', '.join(missing_fields)}"
                )
        surface_target = (surface_cfg.get("profiles", {}) or {}).get(profile)
        if isinstance(surface_target, str):
            surface_target = {"model": surface_target}
        # Naming a surface's own catalog changes nothing: its profiles keep their
        # launch arguments and effort.
        catalog_explicit = catalog_name != configured_surface_catalog and bool(
            provider_catalog or surface_catalog_env or os.getenv("MAS_MODEL_CATALOG")
        )
        profile_target = (
            catalog_target
            if catalog_explicit and catalog_target
            else surface_target or catalog_target or self._configured_profile_target(profile)
        )
        if profile_target is None:
            provider = str(os.getenv("MAS_PROVIDER") or self.llm.get("provider", "anthropic"))
            model = model_override or self._legacy_model(agent_id)
            if source != "explicit_model":
                source = "legacy_default"
                reason = f"profile {profile!r} is not configured; legacy model fallback"
                legacy_fallback = True
        else:
            provider, model = self._target_values(profile, profile_target, surface_name)
        provider = provider_override or provider
        model = model_override or model
        env_prefix = profile.upper()
        if surface_name == "generic" and (
            os.getenv(f"MAS_{env_prefix}_PROVIDER")
            or os.getenv(f"MAS_{env_prefix}_MODEL")
        ):
            reason = f"{reason}; profile target overridden by environment"
        if enforcement_capability:
            capability = str(enforcement_capability)
        elif surface is None:
            # Autonomous dispatch applies the selected provider/model directly.
            # Do not let the generic manual-surface default downgrade this fact.
            capability = "engine_enforced"
        else:
            capability = str(
                surface_cfg.get("enforcement_capability")
                or self.manual_enforcement_capability
            )
        # A manual client capability is a promise that the client *can* apply
        # the route, not evidence that it already did. Only the autonomous
        # engine owns the provider call at selection time.
        enforced = surface is None and capability in {
            "enforced", "engine_enforced", "client_enforced"
        }
        enforcement_status = (
            "engine_will_enforce"
            if enforced
            else "awaiting_client_application"
            if capability in {
                "client_selectable", "client_enforced", "enforced", "engine_enforced"
            }
            else "advisory_only"
        )
        adapter = str(
            surface_cfg.get("adapter")
            or catalog_cfg.get("adapter")
            or ("manual" if surface_name == "generic" else surface_name)
        )
        reasoning_effort = profile_target.get("reasoning_effort") if profile_target else None
        launch_template = list(profile_target.get("launch_args", []) if profile_target else [])
        if surface_name == "opencode":
            surface_provider = (
                profile_target.get("opencode_provider")
                or profile_target.get("surface_provider")
                or catalog_cfg.get("opencode_provider")
                if profile_target
                else catalog_cfg.get("opencode_provider")
            )
            surface_model = (
                profile_target.get("opencode_model")
                or profile_target.get("surface_model")
                if profile_target
                else None
            )
            if surface_provider:
                provider = str(surface_provider)
            if surface_model:
                model = str(surface_model)

        candidates = self._candidate_chain(
            provider=provider,
            model=model,
            profile_target=profile_target,
            catalog_cfg=catalog_cfg,
            surface=surface_name,
            exact_model=bool(model_override),
            reasoning_effort=(
                str(reasoning_effort) if reasoning_effort else None
            ),
        )
        available = self._model_constraint(
            available_models, env_name="MAS_AVAILABLE_MODELS"
        )
        excluded = self._model_constraint(
            excluded_models, env_name="MAS_EXCLUDED_MODELS"
        )
        selected_index: int | None = None
        rejection: list[str] = []
        for index, candidate in enumerate(candidates):
            name = f"{candidate['provider']}/{candidate['model']}"
            rule = model_families.catalog_families(
                self.llm, str(candidate["provider"]), str(candidate["model"])
            )
            if rule:
                candidate["accepts"] = rule
                if "accepts" not in candidates[0]:
                    below = model_families.ceiling(rule, candidates[0], candidate)
                    if below:
                        rule["below"] = below
            refused = model_families.constrain(self.llm, candidate, available, excluded)
            if not refused:
                model_families.launch(
                    candidate, "autonomous" if surface is None else surface_name, live
                )
                if candidate.get("excluded"):
                    refused = "has no version left under the active constraints"
                elif any(
                    (earlier["provider"], earlier["model"])
                    == (candidate["provider"], candidate["model"])
                    for earlier in candidates[:index]
                ):
                    candidate["excluded"] = True
                    refused = "repeats an earlier candidate"
            if refused:
                rejection.append(f"{name} {refused}")
            elif selected_index is None:
                selected_index = index
        if selected_index is None:
            details = "; ".join(rejection) or "all candidates were rejected"
            raise RouteConfigurationError(
                f"no approved model candidate for {agent_id}/{profile}: {details}"
            )
        selected = candidates[selected_index]
        provider = str(selected["provider"])
        model = str(selected["model"])
        if selected_index:
            reasoning_effort = selected.get("reasoning_effort")
            source = "availability_fallback"
            reason = (
                f"primary model {rejection[0]}; selected approved fallback "
                f"{provider}/{model}"
            )
        # Rendered from the selected candidate, so a client is never launched
        # with a model that was just rejected.
        launch_args: list[str] = []
        for value in map(str, launch_template):
            if "{effort}" in value and not reasoning_effort:
                del launch_args[-1:]  # the flag that would have carried it
                continue
            launch_args.append(value.format(
                provider=provider, model=model, profile=profile, effort=reasoning_effort
            ))
        if surface_name == "opencode" and (selected_index or not launch_args):
            selector = model if "/" in model else f"{provider}/{model}"
            launch_args = ["-m", selector]
        replacement = profile_target.get("launch_args_replacement") if profile_target else None
        selection_status = (
            "selected_primary" if selected_index == 0 else "selected_fallback"
        )
        verification_required = bool(
            surface is not None
            and profile in set(self.routing.get("receipt_required_profiles", []) or [])
        )
        return RouteSelection(
            agent_id=agent_id,
            phase=phase,
            profile=profile,
            provider=provider,
            model=model,
            source=source,
            reason=reason,
            risk_level=risk_level,
            retry_count=max(0, int(retry_count)),
            enforcement_capability=capability,
            enforced=enforced,
            surface=surface_name,
            surface_adapter=adapter,
            reasoning_effort=(str(reasoning_effort) if reasoning_effort else None),
            launch_args=launch_args,
            provider_catalog=(catalog_name or None),
            dispatch_id=str(uuid.uuid4()),
            candidates=candidates,
            selected_candidate_index=selected_index,
            selection_status=selection_status,
            enforcement_status=enforcement_status,
            verification_required=verification_required,
            legacy_fallback=legacy_fallback,
            model_source=str(selected.get("model_source") or "configured"),
            warnings=notes,
            launch_args_replacement=(
                str(replacement).format(effort=reasoning_effort)
                if replacement and reasoning_effort else None
            ),
        )

    def build_manual_envelope(
        self,
        *,
        project_id: str,
        agent_id: str,
        phase: str,
        prompt: str,
        selection: RouteSelection,
        prompt_metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        approved = [c for c in selection.candidates if not c.get("excluded")]
        families = {
            (c["provider"], c["accepts"]["family"]): {
                "provider": c["provider"],
                "family": c["accepts"]["family"],
                "id_format": c["accepts"]["id"],
                "excluded_versions": c["accepts"].get("exclude", []),
                **(
                    {"only_versions": c["accepts"]["only"]}
                    if "only" in c["accepts"] else {}
                ),
                **(
                    {"below_version": c["accepts"]["below"]}
                    if "below" in c["accepts"] else {}
                ),
            }
            for c in approved
            if c.get("accepts")
        }
        envelope = {
            "schema_version": "1.0",
            "kind": "mas_manual_execution",
            "project_id": project_id,
            "agent_id": agent_id,
            "phase": phase,
            "routing": {k: v for k, v in selection.to_dict().items() if k != "warnings"},
            "dispatch": {
                "dispatch_id": selection.dispatch_id,
                "status": "selected",
                "selection_status": selection.selection_status,
                "verification_required": selection.verification_required,
                "receipt_status": "pending" if selection.verification_required else "optional",
                "accepted_models": [str(candidate["model"]) for candidate in approved],
                "accepted_routes": [
                    {
                        "provider": candidate["provider"],
                        "model": candidate["model"],
                    }
                    for candidate in approved
                ],
                # Any version of these families is accepted; report the exact ID.
                "accepted_families": list(families.values()),
            },
            "enforcement": {
                "capability": selection.enforcement_capability,
                "enforced": selection.enforced,
                "requested_provider": selection.provider,
                "requested_model": selection.model,
                "surface": selection.surface,
                "adapter": selection.surface_adapter,
                "reasoning_effort": selection.reasoning_effort,
                "launch_args": selection.launch_args,
                "instruction": (
                    "Use the requested provider/model for this execution."
                    if selection.enforced
                    else (
                        "Apply the requested provider/model and return an execution "
                        "receipt containing dispatch_id, provider, and actual model."
                        if selection.enforcement_status
                        == "awaiting_client_application"
                        else "Advisory only: actual provider/model remains unverified."
                    )
                ),
            },
            "prompt": prompt,
        }
        if selection.warnings:
            envelope["warnings"] = list(selection.warnings)
        if selection.launch_args_replacement:
            envelope["enforcement"]["launch_args_replacement"] = selection.launch_args_replacement
        if selection.surface == "claude":
            self._state_agent_tool_limit(envelope["enforcement"], selection, approved)
        if prompt_metadata:
            envelope["prompt_metadata"] = prompt_metadata
        return envelope

    @staticmethod
    def _state_agent_tool_limit(
        enforcement: dict[str, Any],
        selection: RouteSelection,
        approved: list[dict[str, Any]],
    ) -> None:
        """Say what Claude Code can be given: the Agent tool refuses exact IDs."""
        model = selection.model
        alias = model if model in AGENT_TOOL_MODELS else None
        enforcement["agent_tool_model"] = alias
        note = ""
        if alias is None:
            note = (
                f" The Claude Code Agent tool accepts only {', '.join(AGENT_TOOL_MODELS)}, "
                f"so it cannot be passed {model}: run the prompt with "
                f"`claude --model {model}`, or start the session with "
                f"CLAUDE_CODE_SUBAGENT_MODEL={model} and pass no model to the Agent tool."
            )
        for candidate in approved:
            other = str(candidate["model"])
            if other != model and other not in AGENT_TOOL_MODELS:
                note += (
                    f" The Agent tool cannot run the fallback {other}: after "
                    f"unavailability or refusal, use `claude --model {other}`."
                )
        enforcement["instruction"] += note

    def record_route_selection(
        self,
        project_id: str,
        selection: RouteSelection,
        *,
        prompt_metadata: Mapping[str, Any] | None = None,
        served_handoff_id: str | None = None,
    ) -> str:
        """Record routing provenance with the existing decision event convention.

        `served_handoff_id` is the pending handoff this dispatch serves; ingest
        against the dispatch completes it (prop-002).
        """
        if not project_id:
            return ""
        policy = self._audit_persistence_policy()
        required = policy == "required" or selection.verification_required
        try:
            from core.engine.event_recorder import EventRecorder

            persisted_selection = selection.to_dict()
            if served_handoff_id:
                persisted_selection["served_handoff_id"] = served_handoff_id
            stable_prefix = (
                (prompt_metadata or {}).get("stable_prefix", {}) or {}
            )
            fingerprint = str(stable_prefix.get("sha256") or "").lower()
            if len(fingerprint) == 64 and all(
                char in "0123456789abcdef" for char in fingerprint
            ):
                persisted_selection["stable_prefix_sha256"] = fingerprint
            action_id = EventRecorder().record_simple(
                project_id=project_id,
                actor=selection.agent_id,
                action_type="decision_recorded",
                intent=f"Execution route selected: {selection.profile}",
                phase=selection.phase or None,
                payload={
                    "decision_type": "execution_route_selection",
                    "route_selection": persisted_selection,
                },
            )
            if action_id:
                return action_id
            if required:
                raise RouteAuditPersistenceError(
                    "required route audit persistence failed: event was not persisted"
                )
            warnings.warn(
                "best-effort route audit was not persisted",
                RuntimeWarning,
                stacklevel=2,
            )
        except RouteAuditPersistenceError:
            raise
        except Exception as exc:
            if required:
                raise RouteAuditPersistenceError(
                    f"required route audit persistence failed: {type(exc).__name__}"
                ) from exc
            warnings.warn(
                f"best-effort route audit was not persisted: {type(exc).__name__}",
                RuntimeWarning,
                stacklevel=2,
            )
            return ""
        return ""

    def record_canary_route(self, catalog_name: str) -> tuple[RouteSelection, str]:
        """Select and record the route a live canary launches.

        The audit gate comes first, because reading the provider's model list is
        already a provider request.
        """
        def resolve(live: bool) -> RouteSelection:
            return self.resolve(
                "catalog_validator", "validation", explicit_profile="standard",
                provider_catalog=catalog_name, live=live,
            )

        offline = resolve(False)
        action_id = self.record_route_selection("mas-system", offline)
        catalog = (self.llm.get("provider_catalogs", {}) or {}).get(catalog_name, {}) or {}
        if catalog.get("client_only"):  # no adapter, so nothing to list or launch
            return offline, action_id
        selection = resolve(True)
        if selection.model != offline.model:
            action_id = self.record_route_selection("mas-system", selection)
        return selection, action_id

    def _candidate_chain(
        self,
        *,
        provider: str,
        model: str,
        profile_target: dict[str, Any] | None,
        catalog_cfg: dict[str, Any],
        surface: str,
        exact_model: bool,
        reasoning_effort: str | None,
    ) -> list[dict[str, Any]]:
        """Return an ordered, surface-ready chain of approved model routes."""
        raw_fallbacks = (
            []
            if exact_model or not isinstance(profile_target, dict)
            else list(profile_target.get("fallbacks", []) or [])
        )
        raw_candidates: list[dict[str, Any]] = [
            {
                "provider": provider,
                "model": model,
                "reasoning_effort": reasoning_effort,
                "fallback_on": (
                    _fallback_conditions(raw_fallbacks[0])
                    if raw_fallbacks and isinstance(raw_fallbacks[0], dict)
                    else []
                ),
            }
        ]
        for index, raw in enumerate(raw_fallbacks):
            if isinstance(raw, str):
                item: dict[str, Any] = {"model": raw}
            elif isinstance(raw, dict):
                item = dict(raw)
            else:
                raise RouteConfigurationError(
                    "model fallback entries must be strings or mappings"
                )
            next_raw = (
                raw_fallbacks[index + 1]
                if index + 1 < len(raw_fallbacks)
                else None
            )
            candidate = {
                "provider": str(item.get("provider") or provider),
                "model": str(item.get("model") or ""),
                "reasoning_effort": item.get("reasoning_effort"),
                "fallback_on": (
                    _fallback_conditions(next_raw)
                    if isinstance(next_raw, dict)
                    else []
                ),
            }
            if not candidate["model"]:
                raise RouteConfigurationError("model fallback is missing model")
            if item.get("version") == "previous":
                candidate["previous"] = True
            if surface == "opencode":
                candidate["provider"] = str(
                    item.get("opencode_provider")
                    or item.get("surface_provider")
                    or catalog_cfg.get("opencode_provider")
                    or candidate["provider"]
                )
                candidate["model"] = str(
                    item.get("opencode_model")
                    or item.get("surface_model")
                    or candidate["model"]
                )
            raw_candidates.append(candidate)
        # A pin whose fallback is a family tries its own model first.
        if len(raw_candidates) > 1 and model_families.catalog_families(
            self.llm, raw_candidates[1]["provider"], raw_candidates[1]["model"]
        ):
            same = model_families.same_model(self.llm, catalog_cfg, surface, raw_candidates[0])
            if same:
                raw_candidates.insert(1, {**raw_candidates[0], **same})
        return raw_candidates

    @staticmethod
    def _model_constraint(
        values: list[str] | tuple[str, ...] | set[str] | None,
        *,
        env_name: str,
    ) -> set[str] | None:
        if values is None:
            raw = os.getenv(env_name)
            if raw is None or not raw.strip():
                return None
            values = raw.split(",")
        return {str(value).strip().lower() for value in values if str(value).strip()}

    @staticmethod
    def should_fallback(
        candidate: dict[str, Any],
        result: dict[str, Any],
    ) -> bool:
        """Allow fallback only for failure classes approved by the route."""
        error_type = str(result.get("error_type") or "").strip().lower()
        allowed = {
            str(value).strip().lower()
            for value in candidate.get("fallback_on", []) or []
        }
        return bool(result.get("error") and error_type and error_type in allowed)

    def _audit_persistence_policy(self) -> str:
        policy = str(self.routing.get("audit_persistence", "best_effort"))
        if policy not in {"best_effort", "required"}:
            raise RouteConfigurationError(
                "route audit persistence must be 'best_effort' or 'required'"
            )
        return policy

    def _validate_catalog_lifecycle(
        self, catalog_name: str, catalog: dict[str, Any]
    ) -> str | None:
        """Raise on a mistake in the metadata; return a warning when it is only old."""
        policy = self.routing.get("catalog_lifecycle", {}) or {}
        if not policy.get("enabled", False):
            return None
        source = str(catalog.get("source_url") or "")
        if not source.startswith("https://"):
            raise RouteConfigurationError(
                f"provider catalog {catalog_name!r} lifecycle source must be HTTPS"
            )
        lifecycle = str(catalog.get("lifecycle_state") or "")
        if lifecycle != "active":
            raise RouteConfigurationError(
                f"provider catalog {catalog_name!r} lifecycle is not active"
            )
        raw_validated = str(catalog.get("validated_at") or "")
        try:
            validated_at = date.fromisoformat(raw_validated)
        except ValueError as exc:
            raise RouteConfigurationError(
                f"provider catalog {catalog_name!r} lifecycle validation date is invalid"
            ) from exc
        raw_as_of = policy.get("as_of_date")
        try:
            as_of = date.fromisoformat(str(raw_as_of)) if raw_as_of else date.today()
        except ValueError as exc:
            raise RouteConfigurationError(
                "catalog lifecycle as_of_date must use YYYY-MM-DD"
            ) from exc
        try:
            max_age_days = int(policy.get("max_age_days", 92))
        except (TypeError, ValueError) as exc:
            raise RouteConfigurationError(
                "catalog lifecycle max_age_days must be an integer"
            ) from exc
        age_days = (as_of - validated_at).days
        if age_days < 0:
            raise RouteConfigurationError(
                f"provider catalog {catalog_name!r} lifecycle validation is future-dated"
            )
        if age_days > max_age_days:
            return (
                f"model catalog {catalog_name!r} was last validated on {raw_validated}, "
                f"{age_days} days ago (limit {max_age_days}); update it with "
                f"`mas model-catalogs --update {catalog_name}`"
            )
        return None

    def _profile_target(self, profile: ExecutionProfile) -> tuple[str, str]:
        raw = self._configured_profile_target(profile) or {}
        return self._target_values(profile, raw, "generic")

    @staticmethod
    def _profile_environment_values(profile: ExecutionProfile) -> tuple[str | None, str | None]:
        prefix = profile.upper()
        return os.getenv(f"MAS_{prefix}_PROVIDER"), os.getenv(f"MAS_{prefix}_MODEL")

    def _validate_environment_override(
        self, profile: ExecutionProfile, surface: str
    ) -> None:
        if surface != "generic":
            return
        provider, model = self._profile_environment_values(profile)
        if bool(provider) != bool(model):
            missing = f"MAS_{profile.upper()}_{'MODEL' if provider else 'PROVIDER'}"
            raise RouteConfigurationError(
                "partial profile environment override is unsafe: "
                f"{missing} is missing; set provider and model together"
            )

    def _target_values(
        self,
        profile: ExecutionProfile,
        raw: dict[str, Any],
        surface: str,
    ) -> tuple[str, str]:
        if isinstance(raw, str):
            raw = {"model": raw}
        env_provider, env_model = (
            self._profile_environment_values(profile)
            if surface == "generic"
            else (None, None)
        )
        provider = env_provider or raw.get("provider")
        model = env_model or raw.get("model")
        provider = str(provider or os.getenv("MAS_PROVIDER") or self.llm.get("provider", "anthropic"))
        if not model:
            model = self._legacy_model(
                "master_orchestrator" if profile == "reasoning" else "default"
            )
        return provider, str(model)

    def _configured_profile_target(self, profile: ExecutionProfile) -> dict[str, Any] | None:
        raw = (self.llm.get("execution_profiles", {}) or {}).get(profile)
        if raw is None:
            return None
        if isinstance(raw, str):
            return {"model": raw}
        if isinstance(raw, dict):
            return raw
        return None

    def _legacy_model(self, agent_id: str) -> str:
        if agent_id == "master_orchestrator":
            return str(os.getenv("MAS_MASTER_MODEL") or self.llm.get("master_model", "opus"))
        return str(os.getenv("MAS_DEFAULT_MODEL") or self.llm.get("default_model", "sonnet"))

    def _profile_for_model(self, model: str | None) -> ExecutionProfile | None:
        if not model:
            return None
        for profile in VALID_PROFILES:
            if self._profile_target(profile)[1] == model:
                return profile
        for profile in VALID_PROFILES:
            rule = model_families.catalog_families(self.llm, *self._profile_target(profile))
            if rule and model_families.version_of(rule, model):
                return profile
        return None

    def _normalize_profile(self, profile: str) -> ExecutionProfile:
        normalized = profile.strip().lower()
        if normalized not in VALID_PROFILES:
            raise ValueError(
                f"execution profile must be one of {VALID_PROFILES}, got {profile!r}"
            )
        return normalized  # type: ignore[return-value]

    def _agent_override(
        self, override: Any
    ) -> tuple[ExecutionProfile, str | None, str | None]:
        if isinstance(override, str):
            if override.strip().lower() in VALID_PROFILES:
                return self._normalize_profile(override), None, None
            return self._profile_for_model(override) or "standard", None, override
        if isinstance(override, dict):
            model = override.get("model")
            provider = override.get("provider")
            if bool(provider) != bool(model):
                raise RouteConfigurationError(
                    "partial agent provider/model override is unsafe; "
                    "configure both provider and model, or use only a semantic profile"
                )
            profile = self._normalize_profile(
                str(override.get("profile") or self._profile_for_model(model) or "standard")
            )
            return profile, provider, model
        raise ValueError(f"invalid agent override for routing: {override!r}")

    def _escalation(
        self, agent_id: str, risk_level: str | None, retry_count: int
    ) -> tuple[ExecutionProfile, str, str] | None:
        critical_agents = set(self.routing.get("critical_agents", []) or [])
        if agent_id in critical_agents:
            profile = self._normalize_profile(
                str(self.routing.get("critical_agent_profile", "reasoning"))
            )
            return profile, "critical_agent", f"critical agent escalation for {agent_id}"
        levels = {
            str(level).strip().lower()
            for level in self.routing.get("risk_escalation_levels", ["high", "critical"])
        }
        if risk_level and risk_level.strip().lower() in levels:
            profile = self._normalize_profile(
                str(self.routing.get("risk_escalation_profile", "reasoning"))
            )
            return profile, "risk_escalation", (
                f"risk escalation for {risk_level.strip().lower()} risk"
            )
        threshold = int(self.routing.get("retry_escalation_threshold", 1))
        if threshold >= 0 and retry_count >= threshold and retry_count > 0:
            profile = self._normalize_profile(
                str(self.routing.get("retry_escalation_profile", "reasoning"))
            )
            return profile, "retry_escalation", f"retry escalation at attempt {retry_count}"
        return None


def build_manual_envelope(
    project_id: str,
    agent_id: str,
    phase: str,
    prompt: str,
    selection: RouteSelection,
    prompt_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the shared CLI/MCP manual execution envelope contract."""
    return ExecutionProfileRouter().build_manual_envelope(
        project_id=project_id,
        agent_id=agent_id,
        phase=phase,
        prompt=prompt,
        selection=selection,
        prompt_metadata=prompt_metadata,
    )
