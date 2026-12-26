# Phase-Aware Model Routing

MAS chooses a semantic execution profile before it chooses a vendor model. This
keeps lifecycle policy stable across Anthropic, OpenAI, Gemini through LiteLLM,
Codex, OpenCode, and future provider catalogs.

## Routing policy

| Lifecycle phase | Default profile | Intent |
|---|---|---|
| intake, specification, planning | `reasoning` | Ambiguous requirements and consequential decisions |
| capability discovery | `standard` | Matching and bounded synthesis |
| execution | `economy` | Efficient delivery for well-scoped work |
| review, evaluation | `reasoning` | Independent judgment and final gates |
| improvement, closure | `economy` | Bounded documentation and record work |

Route precedence is: authorized explicit override; risk, critical-agent, or retry
escalation; per-agent override; phase profile; legacy fallback. Provider/model
overrides are atomic pairs—a partial pair is rejected rather than combined with a
different catalog.

Role tiers in `llm.agent_overrides` make different tasks use different models
without pinning any provider. Planning and judgement roles (`master_orchestrator`,
`inquirer_agent`, `product_manager_agent`, `project_manager_agent`, `hr_agent`,
`spawner_agent`, `evaluator_agent`, `trainer_agent`) keep `reasoning` in every
phase, and clerical roles (`scribe_agent`, `session_scheduler`) use `economy`, so
routine work does not consume the strongest model. Escalation still outranks
these overrides. The selected surface/catalog determines the concrete provider.

## Ordered candidates and fallback

Each route records a unique `dispatch_id`, ordered approved candidates, selected
index, reason, and receipt requirement. The Anthropic reasoning chain is:

1. `anthropic/opus`;
2. the previous version of `opus`, only after `model_unavailable` or `refusal`.

When the primary is an exact ID, for example one set by `MAS_REASONING_MODEL`, a
fallback of its own family launches and accepts only versions below it, so a pin
on `claude-opus-5-5` allows 5.5 and then 5, and one on `gpt-6.2-sol` allows 6.2
and then 6.1. If nothing lies below, there is no fallback. A pin of another
family leaves the fallback as configured, and keeps a previous-version fallback
below the newest known version. A candidate that would launch the same model as
an earlier one is dropped, so no route calls one model twice.

Default routes name a model family, never a version, because vendors release new
versions more often than the catalogs are reviewed:

| Catalog | Reasoning | Standard | Economy |
|---|---|---|---|
| Anthropic | `opus`, then the previous `opus` | `sonnet` | `haiku` |
| OpenAI and Codex | `astra`, then `sol` | `sol` | `luna` |
| Gemini / LiteLLM | `flash`, then the previous `flash` | `flash` | `flash-lite` |

Fable is declared as a family but is in no default route, because it draws on usage
credits: it runs only through a complete override pair (`--provider anthropic
--model fable`, or `MAS_REASONING_PROVIDER` with `MAS_REASONING_MODEL`). The known
versions were checked against each provider's documentation on 2026-12-26.

Constrain a client or subscription plan before launch:

```powershell
mas prompt <project-id> product_manager_agent --surface claude `
  --exclude-model claude-opus-5-6 --json
mas prompt <project-id> project_manager_agent --surface claude `
  --available-model opus --json
```

The equivalent environment constraints are `MAS_AVAILABLE_MODELS` and
`MAS_EXCLUDED_MODELS` as comma-separated family names or model IDs, with or
without `provider/`. For an exact candidate, a date, `[1m]` or the API prefix on
either side is ignored, so excluding `claude-opus-5-6` also excludes a pin on
`claude-opus-5-6[1m]`. Excluding one version refuses its receipt and skips it when
MAS chooses what to launch; when the excluded version could be the one a family
alias resolves to, the `claude` surface launches an ID instead. Excluding a
family name removes the whole family. A family candidate that the available list
leaves without a version is neither called nor accepted; an unavailable exact
fallback stays in the route. MAS fails closed when no candidate remains.

Autonomous dispatch does not cross models for rate limits, transient faults,
authorization failures, or unclassified errors.

## Model families

Each catalog declares its families once, under `families`: the form of an ID and
the known versions, newest first. That list is the only place a version appears
in the default configuration. A model that is not a family name names one exact
version, in configuration, environment variables, `--model` and stored
dispatches, so Ollama tags and Copilot and Antigravity ids launch unchanged.

What is launched depends on who makes the call:

| Caller | Launched |
|---|---|
| `claude` surface | the family name, which Claude Code resolves to the newest version |
| `codex` surface | the newest listed version in `~/.codex/models_cache.json` (or `$CODEX_HOME`), else the first known one |
| `mas run` and the live canary | the newest version in the provider's model list, read once per process, else the first known one |
| other surfaces and previews | the first known version |

A version named with `--available-model` or `MAS_AVAILABLE_MODELS` can be newer
than the known list. It is launched when no other allowed version remains, and
its `model_source` is then `available_models`.

Versions compare as numbers, so 6.10 is newer than 6.9. Previews, dated
snapshots and variants such as `-fast` are never chosen. Gemini calls go through
LiteLLM, which offers no model list, so they launch the first known version. The
route records the ID launched and its `model_source`.

A receipt is accepted when the reported model belongs to an approved family of
the same provider, and it records the exact version as reported. The match is
anchored: for `opus`, `claude-opus-5-6` and a later `claude-opus-6` pass, while
`opus`, `claude-opus-5-6-fast` and a Fable model are refused. Each dispatch stores
what it accepts, so a later configuration change does not alter a verdict.

An accepted version may carry one trailing snapshot date, `-YYYYMMDD` or
`-YYYY-MM-DD`, or the `[1m]` that Claude Code appends on the Anthropic provider.
The receipt records the name as reported, and an exclusion of the version refuses
these forms too. An exclusion written with a date, `[1m]` or both means the
version. MAS never launches them, and listing a dated ID, in a provider list or as
available, does not make its version launchable. A date without a version is
refused, as are `-fast` and `-preview` with or without a date.

An exact model without a date reads the same suffixes: a pin on `claude-opus-5-5`,
with or without `[1m]`, accepts that version bare, with one date or with `[1m]`,
because these are the same model. It accepts no other version, although the
fallback of an environment pin accepts versions below it, as described under the
fallback contract. A model pinned with a date accepts only itself; its ceiling,
exclusion and availability are those of its version, with or without `[1m]`. The
rule is applied when the receipt is read, so a dispatch stored earlier with an
exact model gains it too.

## Provider catalogs and lifecycle

Catalogs live under `llm.provider_catalogs` in `mas/system_config.yaml` and map
`reasoning`, `standard`, and `economy` to provider targets. Choose one with
`--catalog`, `MAS_MODEL_CATALOG`, or `default_provider_catalog`.

Anthropic is installed with the base package. Autonomous OpenAI routes require
`claudius[openai]`; Gemini and other LiteLLM routes require `claudius[litellm]`.
Install `claudius[providers]` for both. Manual/MCP envelopes can still recommend
these catalog targets without the SDK because the host surface performs the call.

Each catalog carries `source_url`, `validated_at`, `lifecycle_state`, and
`credential_env`. When lifecycle checks are enabled, MAS rejects inactive,
future-dated, stale, or unprovenanced catalogs. Runtime validation uses the current
date; a fixed date is supported only through injected test configuration.

```powershell
mas model-catalogs
mas model-canary --catalog openai          # preview; no provider call
mas model-canary --all                     # preview every configured route
mas model-canary --catalog openai --live   # explicit bounded call
```

Live canaries use a fixed prompt and require the provider to report a model that the
route approves. Missing credentials skip cleanly. Missing or mismatched
identity fails closed. Credentials, prompt/response content, and arbitrary provider
payloads are never persisted.

## Manual client surfaces

`mas prompt` always selects and audits a route. Plain output includes a route
header; JSON and MCP envelopes carry structured routing metadata. MCP clients
should use `mas_prompt_envelope` whenever they can apply a route and return its
receipt. The compatible `mas_prompt` is reserved for prompt-only clients where
dispatch verification is not required.

```powershell
mas prompt <project-id> product_manager_agent --surface claude --json
mas prompt <project-id> --surface copilot --json
mas prompt <project-id> --surface codex --json
mas prompt <project-id> --surface antigravity --json
mas prompt <project-id> --surface opencode --catalog gemini --json
mas prompt <project-id> --surface local --provider openai --model my-local-model --json
```

Claude uses the Anthropic catalog. Codex launches `--profile mas-<tier> -m
<model>`, where `~/.codex/mas-<tier>.config.toml` pins the model and reasoning
effort. Copilot uses its own dotted selector ids with `--model`, and Antigravity,
which replaces the Gemini CLI, uses `agy --model`. OpenCode inherits the catalog
and receives `-m provider/model`. The local surface uses the Ollama catalog. A
fallback re-renders the launch arguments, so a client is never launched with the
primary model it just rejected. GitHub Copilot remains advisory unless its active
host can select and report a model.

Map client surfaces to the models the installed client actually lists
(`agy models`, `opencode models`, the Copilot model picker,
`~/.codex/models_cache.json`) rather than to vendor documentation: an account's
catalog can differ from the public list, and Copilot silently substitutes
another model for an unknown `--model`.

Manual accuracy has four distinct claims:

| Claim | Evidence |
|---|---|
| Selection | MAS chose an approved route. |
| Client application | The host was instructed/configured to use it. |
| Receipt | The host/operator/provider reported what ran. |
| Verification | Provider-reported identity matched an approved candidate. |

`client_selectable` is not enforcement. Client/operator reports are
attestations. Reasoning-profile manual dispatches require a matching receipt
before `advance_phase` or `delegate`:

```powershell
mas ingest <project-id> --agent product_manager_agent `
  --dispatch-id <id> --reported-provider anthropic `
  --reported-model <exact-model-id> --verification-source client < response.txt
```

MCP clients pass the same fields to `mas_ingest`. An incomplete, mismatched,
replayed or superseded receipt refuses the whole ingest before any write. A
missing required receipt blocks state change. Legacy projects without a
persisted selection remain compatible. Autonomous `mas run` is
`engine_enforced` and checks provider-reported identity.

Claude Code custom-agent invocation should pass the envelope model explicitly.
The `CLAUDE_CODE_SUBAGENT_MODEL` environment setting has higher precedence than
per-invocation and frontmatter settings, so the receipt remains necessary.
The envelope lists `accepted_families` beside `accepted_models`.

Agent prompt frontmatter uses `model: inherit` and `model_profile: auto`, and
`scripts/validate_agents.py` refuses any pinned value. The canonical registry
leaves its legacy `model` override empty. Role tiers, phase, risk policy, catalog,
and surface mapping therefore determine the actual provider/model.

## Audit and telemetry

`llm.routing.audit_persistence` controls route-audit durability:

- `best_effort` continues with a visible warning if persistence fails.
- `required` blocks before any provider execution if the audit cannot be stored.

Receipt-required routes always require the selection audit to persist,
regardless of the general setting.

Live calls write only allowlisted route metadata: catalog/profile/model, phase,
latency, retry/escalation, token counts, result, error type, nullable
adapter-supplied cost/quality, dispatch/action IDs, provider-reported model,
bounded provider request ID, verification source, and opaque stable-prefix hash.
SQLite and PostgreSQL expose equivalent aggregates.
An entirely unpriced or unscored result remains `null`; `priced_route_count` and
`quality_scored_count` expose measurement coverage.

```powershell
mas route-metrics
mas route-metrics --catalog openai --profile economy
```

Cache-hit rates and billed-token reductions use provider-verified counters only.
Grouping by stable-prefix hash diagnoses cache effectiveness without storing
prompt content.

MCP clients have equivalent `mas_model_catalogs`, `mas_model_canary`, and
`mas_route_metrics` tools.

## Source basis

- [Anthropic model overview](https://platform.claude.com/docs/en/models/overview)
- [Anthropic model IDs and versioning](https://platform.claude.com/docs/en/about-claude/models/model-ids-and-versions)
- [Anthropic refusals and fallback](https://platform.claude.com/docs/en/build-with-claude/refusals-and-fallback)
- [Claude Code subagents and model precedence](https://code.claude.com/docs/en/sub-agents)
- [Claude Code model configuration](https://code.claude.com/docs/en/model-config)
- [OpenAI model catalog](https://developers.openai.com/api/docs/models)
- [Codex subagent model guidance](https://developers.openai.com/codex/subagents)
- [Gemini model catalog](https://ai.google.dev/gemini-api/docs/models)
- [OpenCode model selection](https://opencode.ai/docs/models/)
- [OpenCode providers, including Ollama](https://opencode.ai/docs/providers/)
- [Codex profiles](https://learn.chatgpt.com/docs/config-file/config-advanced)
- [Antigravity models](https://antigravity.google/docs/models/)
- [Ollama library](https://ollama.com/library)

Revalidate configured IDs against the official sources before changing defaults,
and evaluate quality on your own workload before production rollout.
