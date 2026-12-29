# Multi-Agent System (MAS)

A governed agent network for project delivery. Coordinates 16 specialized agents through
a formal handoff protocol, shared state with access control, and a full evaluation +
improvement loop.

All commands must be run from the **repo root** (the directory containing `pyproject.toml`).

## Memory Sources

- `mas/data/episodic.db` is the durable, queryable event memory for MAS runtime history.
- `mas/projects/<project_id>/shared_state.yaml` is the compact current-state projection used for orchestration.
- `mas/roster/registry_index.yaml` is the design-time source of truth for agents, capabilities, and skill registry data.
- Human docs (`CHECKPOINT.md`, `CLOSED.md`, summaries) are generated reports, not canonical event storage.
- `mas/AGENTS.md` is the canonical MAS instruction source for every provider
  surface; `mas/CLAUDE.md` is only a Claude Code import shim.
- Claude, Codex, OpenCode, GitHub Copilot, and other client-local memories are
  non-authoritative recall caches. At project close, `mas close` preserves or
  creates `PROJECT_SUMMARY.md` and embeds the same text in the `project_closed`
  SQL event. Every provider retrieves that shared summary through the normal
  MAS prompt/MCP path instead of synchronizing private client formats.
- Before `mas close`, durable provider-local learnings must be recorded through
  the normal handoff/shared-state flow or a curated `PROJECT_SUMMARY.md`.
- `storage.new_projects_sql_authority` in `mas/system_config.yaml` (default `false`):
  when `true`, `mas init` and `mas_init` create new projects under SQL authority.
  Set it to `true` once existing projects have been imported with
  `mas state import --from-yaml --all`.

## DB Registry Index (proj-YYYYMMDD-NNN-db-registry)

`mas/data/episodic.db` now contains 7 registry tables that index MAS architecture artifacts:

| Table | Indexed artifact |
|-------|------------------|
| `mas_agents`    | `agents/*.md` |
| `mas_skills`    | `skills/*/SKILL.md` |
| `mas_commands`  | `commands/*.md` |
| `mas_templates` | `mas/templates/*.yaml` |
| `mas_domains`   | `mas/domains/*.md` |
| `mas_codebase`  | source modules under `mas/core/` |
| `mas_policies`  | `mas/policies/*.yaml` (11 governance policy files) |

**Runtime query order**: DB registry first → filesystem fallback. The query-first pattern is implemented in:
- `prompt_assembler.py` (agent template lookup)
- `skill_bridge.py` (skill resolution)
- `capability_registry.py` (agent + skill discovery)

**CLI**:
```bash
mas registry seed              # idempotent re-seed of all tables from filesystem
mas registry list              # list all registry contents
mas registry list --table mas_agents
```

Auto-sync: registry tables are refreshed automatically on project close. The DB stores the index (paths + metadata) only — file content remains on the filesystem.

**Recommended: activate the venv once per session, then use bare commands.**

```powershell
# Windows — activate venv (run once per shell session, from the repo root):
.venv\Scripts\activate

# After activation, all bare commands work:
mas init session-scheduler
mas init --mode=lite quick-task
mas status proj-YYYYMMDD-NNN-true-mas-integration
pytest mas/tests/
```

`uv run` also works but rebuilds the wheel each time, which is slower and fails
if Windows App Store Python is active. Prefer the activated venv.

---

## Execution Modes

### Mode 1 — Manual provider surfaces (no API credits needed) Primary

Invoke `master_orchestrator` from Claude Code, Codex, OpenCode, GitHub Copilot,
or another compatible client. Use `mas prompt` to assemble the next agent
prompt, then run the agent in the selected surface; no provider API key is
required for the manual loop.

The Python engine handles all state, handoffs, governance, and shared memory.
The selected manual surface supplies model execution and returns the response.

```bash
# 1. Initialize project
mas init my-project

# 2. Invoke master_orchestrator in Claude Code and continue manually with `mas prompt` as needed

# 3. Get the assembled prompt for any agent (useful for debugging or manual spawning)
mas prompt proj-YYYYMMDD-NNN-my-project               # next agent auto-detected
mas prompt proj-YYYYMMDD-NNN-my-project inquirer_agent
mas prompt proj-YYYYMMDD-NNN-my-project product_manager_agent --surface claude --json

# 4. Check status
mas status proj-YYYYMMDD-NNN-my-project
```

Apply `routing.model` when launching the agent and return
`dispatch.dispatch_id`, actual provider, and the exact model version through
`mas ingest`/`mas_ingest`; a family name such as `opus` is not a version and is
refused. Planning and judgement roles keep the reasoning profile; Claude selects
`opus`, its previous version only after declared unavailability/exclusion or
refusal, and Fable only on explicit request. A manual receipt is an attestation
unless the provider reports the model identity; route selection alone is not proof.

### Mode 2 — `mas run` CLI (selected provider credential + adapter)

```powershell
# 1. Select a catalog and set its credential (example: OpenAI)
$env:MAS_MODEL_CATALOG = "openai"
$env:OPENAI_API_KEY = "<your-api-key>"
# Anthropic uses ANTHROPIC_API_KEY; Gemini/LiteLLM uses GEMINI_API_KEY.

# 2. Run the loop
mas run proj-YYYYMMDD-NNN-my-project

# 3. Token usage
mas tokens proj-YYYYMMDD-NNN-my-project

# Manual mode token accounting
# `mas prompt` records a non-billable preview estimate.
# `mas ingest` records an observed response with heuristic token counting.
# Use `mas log-tokens` for exact provider/cache/billable counts or corrections.

# 4. Maintenance
mas db rebuild-fts                       # refuses, creating nothing, when there is no store
mas db migrate-postgres
mas model-catalogs --update              # refresh dates and versions; --update NAME --reviewed after a manual check
```

---

## Quick Reference

```bash
# Project lifecycle
mas init    <slug-or-id>               # Initialize new project
mas init    --mode=lite <slug>         # Lite mode: 3 phases, no consultation
mas doctor                             # Runtime diagnostics
mas status  <project-id>              # Current phase [lite], owner, pending handoffs
mas resume  <project-id>              # Resume summary + next action; lists open questions older than 30 days
mas state   <project-id>              # Full shared state dump
mas pending <project-id>              # Unresolved handoffs
mas decide  <project-id> --value … --rationale … --source <instructor|master_orchestrator|user_authorized_bypass|measurement> [--unit <unit>] [--supersedes-acceptance <id>[:<remainder>] …] [--criteria-unchanged] [--alternative …] [--related-to …]  # Record a decision in both stores (MCP: mas_decide)
mas approve-plan <project-id> --decision <id>  # Record the master's approval in the execution plan (MCP: mas_approve_plan)
mas release-check <project-id> --unit <id> --commit <sha> [--decision <id>]  # Read-only check before a unit is published; exits 1 with every reason (MCP: mas_release_check)
mas consistency <project-id> [--json]  # Store drift check; exits 1 on a finding above low severity
mas state import --from-yaml [<project-id>|--all] [--dry-run]  # Move YAML-authority projects into SQL after an online backup (MCP: mas_state_import)
mas sync [<project-id>] [--dry-run]    # Repair: add missing events, re-render hand-edited files of a migrated project; skips a project another machine owns (MCP: mas_sync)
mas close <project-id> [--preflight-only] [--force --decision <id>]  # Refuses while pending handoffs, open questions older than 30 days, released units without an approvals row, a missing memory_routing.yaml, repair debt, or an acceptance criterion that is missing or neither superseded nor met with evidence remain (MCP: mas_close_preflight); --force needs a logged decision and records close_forced
mas handoff-complete <project-id> <handoff-id> (--by-handoff <id> | --decision <id>) --reason <text>  # Complete a pending handoff; never touches an accepted or completed one (MCP: mas_handoff_complete)
mas dispatches <project-id> [--agent] [--since] [--json]  # Read-only: id, agent, phase, time, route, receipt, served and answering handoffs (MCP: mas_dispatches)
mas decisions  <project-id> [--filter <text>]  # Print the decision log (MCP: mas_decisions with filter)
mas events     <project-id> [--action-type <t>] [--limit <n>]  # Numeric id, action UUID, dispatch id, and the handoff recipient and id where the event carries them (MCP: mas_events with event_id)
mas explain    <project-id> <numeric id or UUID>  # One event in full
mas log-tokens <project-id> ... --dispatch-id <id or unique prefix>  # Exact provider counts, tagged with the dispatch
# All governed reads go through mas/core/engine/readers.py on read-only connections.
# MCP mas_query projects, filters, pages and counts state, decisions, handoffs, dispatches, events or a memory
# full-text search (fields as dot paths; where: eq, ne, in, contains, gte, lte; limit 50, max 500; count_only;
# reply at most 8,000 characters with a truncated notice). Shell clients use MasReader in mas/core/client.py.
mas project handover <project-id>    # Release write ownership: writes handover/handover.json (MCP: mas_project_handover)
mas project import   <project-id>    # Take ownership from the journal in one commit; idempotent (MCP: mas_project_import)
mas projects                         # List project ids (MCP: mas_list_projects)
# Topology B: a write on a machine that does not own the project (core_identity.owner_machine) is refused;
# machines identify themselves with MAS_MACHINE_ID, else the hostname. mas state import --from-yaml (adopt) and the
# all-projects import make the machine that runs them the owner and refuse a project another machine owns; mas project handover
# needs a migrated project; mas close and mas sync do nothing on a project another machine owns.
mas snapshot <project-id>             # Snapshot state at current phase
mas roster                            # All registered agents
mas prompt  <project-id> [agent-id]   # Assemble agent prompt (manual surface mode)
# mas prompt <project-id> <agent-id> --unit <unit-id> [--mentions <id> ...] adds a Unit Rulings block: every recorded
# decision naming the unit, one of its aliases (`aliases` on its board row) or a mentioned id, newest first, with any
# superseding decision. A brief that contradicts a listed decision goes back to the master. The command warns when a
# project with units serves a delivery agent without --unit, or has no standing-rule register (MCP: mas_prompt and
# mas_prompt_envelope with unit, mentions).
# A reply whose wire block lists tasks_completed sets those open board tasks to completed, once the reply is
# committed (mas ingest, mas_ingest, and dispatched agents in mas run). Completed, failed and cancelled tasks,
# unknown ids and projects without a board are left alone; a board fault is a warning, never a failed ingest.
# A receipt is verified against the dispatch it names. Several pending handoffs for one agent need --handoff-id.
# While a dispatch for that agent and handoff is open in the phase, mas prompt refuses and names it; --reissue
# (MCP: mas_prompt_envelope reissue=true) supersedes it, and a later receipt naming it is refused.
# mas prompt <project-id> [agent-id] --preview shows the prompt, route and warnings the real call would give now and
# writes nothing: no dispatch, event, estimate or file. It works while a dispatch is open and says so. The envelope
# has kind mas_manual_preview and no dispatch_id, so never launch or ingest from it. It excludes --reissue
# (MCP: mas_prompt_envelope preview=true). One exception to "the prompt the real call would give": while rules and
# lessons are not indexed, the recent events recalled for a consultant or the inquirer can differ.

# Tests
pytest mas/tests/                     # Full suite
pytest mas/tests/unit/                # Unit tests only
pytest mas/tests/integration/         # Integration tests only
```

Resume across sessions is local to this repository via `/resume-mas <project-id>`.

---

## Manual Surface Mode — Governance Checklist

When running projects through any manual surface (no API credits), enforce these
steps to keep evaluation metrics meaningful:

**Project memory file shapes (ip-001 / proj-YYYYMMDD-NNN):**
- `decisions/decision_log.yaml` is a **flat YAML list** of decision entries (`[]` on init, never a dict). Every append to `decisions.decision_log` writes the file in the same call (write-through, `_flush_decisions_to_disk`) and appends the `decision_recorded` event under the key `mas sync` uses, so `mas sync --dry-run` adds none; the flush reads and rewrites the file as a flat list. If the file write fails, or the file is unreadable (a hand edit left invalid YAML), the append is undone and the error is raised, so a decision is in both stores or in neither; fix the file and append again. Editing either store by hand can still make them diverge. Legacy dict-shape files are tolerated on read for backward compatibility, but writes always normalize to the flat list form.

**Before advancing to execution phase — HARD GATES (missing = 0 score):**
- [ ] The execution plan is approved (standard mode). The engine refuses the move into execution until
  `planning/execution_plan.yaml`, or the legacy `execution/` copy when `planning/` has none, reads
  `approval_status: approved` and names an `approval_decision` that is in the decision log. Record the
  decision first, then run `mas approve-plan <project-id> --decision <id>`, which writes both fields and
  today's date and keeps every other byte. `mas run` applies the same gate and stops with
  `human_escalation`; after the approval, start it again. Lite mode is not gated.
- [ ] `project_definition.success_criteria` — at least 1 entry (from inquirer spec)
- [ ] `project_definition.acceptance_criteria` — at least 1 entry per success criterion:
  ```python
  sm.append("master_orchestrator", "project_definition", "acceptance_criteria",
            {"criterion": "...", "met": False})
  ```
- [ ] `intake/clarified_spec.yaml` on disk — written by inquirer_agent (phase gate)
- [ ] Task board populated — at least 1 milestone + 1 task per deliverable (scope_adherence gate)

> **Enforced across manual/MCP surfaces:** `lifecycle_guard.check_phase_transition`
> applies the departing phase's artifact contract before any state or handoff
> mutation and composes the task-board gate for standard-mode execution. Use a
> formal handoff for delegated work and apply phase changes through
> `mas ingest`/`mas_ingest`; a valid transition snapshots the phase and records
> one typed event.

**During execution — HARD GATES:**
- [ ] Log each significant decision to `decisions.decision_log` (minimum 1 per phase):
  ```python
  sm.append("master_orchestrator", "decisions", "decision_log", {
      "decision_id": "d-NNN",
      "value": "chosen approach",
      "rationale": "why",
      "alternatives_considered": ["alt1", "alt2"],
      "recorded_at": datetime.now(timezone.utc).isoformat(),
      "source": "master_orchestrator",
  })
  ```
  The documented path is `mas decide <project-id> --value … --rationale … --source … --alternative … --related-to …`
  (MCP: `mas_decide`), which mints the next numeric id from the higher of both stores
  and writes both. Do not edit `decision_log.yaml` or `shared_state.yaml` by hand.
  `--source` is required and names who ruled. When a task named in `--related-to` cites
  criteria still in force, the command refuses and names their ids until the decision gives
  `--supersedes-acceptance <id>` (retired in whole) or `<id>:<remainder still owed>` (in
  part), or states `--criteria-unchanged`. The refusal comes before anything is written, and
  `mas_decide` takes the same parameters. A decision appended without the command is still
  stored, with a missing source named in the field advisory, and `mas ingest` warns when it
  drops a refused decision. When `--supersedes-acceptance` names none of the criteria the
  related tasks cite, or the task board cannot be read, the decision is recorded with a warning.

**After delivery, mark each acceptance criterion met, with evidence:**
```bash
uv run python mas/core/engine/shared_state_manager.py mark-acceptance-met --project-id <id> --criterion-id <criterion> --agent master_orchestrator --evidence "<what shows it>"
```
`<criterion>` is its id, or its text up to the first colon. `mas close` refuses while a criterion is neither met with
evidence nor retired with `mas decide --supersedes-acceptance <id>`, so write only criteria that can be met before the close.

**For `global_graph_contribution`:** After closing a project, key facts (architecture decisions, agent performance patterns, lessons learned) persist to the SQL event store (`mas/data/episodic.db`) and the SQLite `agent_graph` tables read by `prompt_assembler._graph_context()`. (The legacy `graph_memory.py` YAML writer was removed — req-005 / decision d-003.)

**Note:** `handoff_quality` is not applicable in manual mode. The engine leaves it out of the
weighted agent score, because `mas ingest` creates manual handoffs and their acceptance says
nothing about the agent; a project with `_meta.execution_mode: autonomous` keeps it. See
`evaluation_policy.yaml`, `claude_code_mode_metrics`. Each manual ingest also writes one
`ingest.manual` sample: read it with `mas events <project> --action-type observability.metric`,
or with the MCP tool `mas_observability_recent`.

---

## Project Naming Convention

Project IDs follow the format: `proj-{YYYYMMDD}-{NNN}-{slug}`

- **Date**: UTC date of creation (auto-generated)
- **Sequence**: 3-digit, zero-padded, auto-incremented per day
- **Slug**: human-readable identifier (lowercase, hyphens, max 40 chars)

Examples:
- `mas init session-scheduler` → `proj-YYYYMMDD-NNN-session-scheduler`
- `mas init proj-YYYYMMDD-NNN-my-project` → accepted as-is

Folder name matches project ID: `mas/projects/proj-YYYYMMDD-NNN-session-scheduler/`

---

## Project Lifecycle

```
intake → specification → planning → capability_discovery → execution
       → review → evaluation → improvement → closed
```

Each phase transition requires the current phase's artifact contract to pass.
Standard-mode execution additionally requires a populated canonical task board.
Change `task_board.yaml` through the engine: it takes a lock per board, which an edit by hand does
not. The lock covers one user on one machine.
When `mas ingest` applies a valid transition, it snapshots the departing phase,
updates `workflow.completed_phases`, and records one typed `phase_transition`
event. Do not duplicate these mutations by hand. Every engine write that changes
`current_phase` (ingest, the autonomous loop, close, reopen) records its `phase_transition`
event itself; on a migrated project the phase and the event commit in one transaction, and a
failed commit changes neither.

`task:complete` closes one handoff and leaves the phase where it is, because the
parser maps it to `wait`. A phase advances only on `phase:complete`, on a named
phase-ending status (`spec:ready`, `product_plan:ready`, `exec_plan:ready`,
`eval:pass`, `eval:fail`, `scribe:recorded`, `ok`, `consult:approve`), or on an explicit
`next_action: advance_phase` from `master_orchestrator`. A worker that sends
`next_action: advance_phase` with a status that does not end a phase is held at
`wait` and the parse error `advance_phase_requires_master_orchestrator` is
reported. Any other status resolves to `wait`, and `output_lint` reports it.
A lite project leaves intake the same way: the master orchestrator writes the
collapsed intake and specification, then ingests as `master_orchestrator` with
`s: "phase:complete"`.

**Intake gate.** No project leaves intake, or closes from it, while a required field is missing.
Standard projects need `project_goal`, `problem_statement`, `scope_inclusions`,
`scope_exclusions`, `constraints`, `success_criteria`, `expected_outputs`, `house_conventions`,
`artifact_stated_rules`, `shared_artifact_coupling`, `hard_budget` and `must_not_change`. Lite
projects need `problem_statement`, `scope_inclusions` (or `scope.files_to_change`),
`scope_exclusions`, `success_criteria` and `constraints`. A field counts in
`project_definition`, in `project_definition.clarified_specification` or in
`intake/clarified_spec.yaml`. An explicit `none` passes for `scope_exclusions`, `constraints`
and the last five standard fields. `mas close --force --decision <id>` closes past the gate and
records the missing fields.

In `mas run`, while a gate field is missing, the fields an inquirer's wire block states under
`specification` are recorded in `project_definition.clarified_specification`. While any is still
missing, the run stops after that reply and names them; record them and run again. A value already
recorded stands: the reply fills only blank fields, a `none` that the gate does not accept included,
and the run prints an `[intake_warn]` line for each field where the reply differs. If
`intake/clarified_spec.yaml` exists but cannot be read, the run stops before it calls the inquirer
and names the file and the cause.
While a field is missing, it stops there too for an entry that the gate cannot read, in that file, in
a recorded `clarified_specification` or in a recorded `scope`, and names each one: `Constraints`,
`scope.in`, `specification` as text. Blank entries and the ones MAS writes itself do not stop it.

### Handoff ledger (prop-002)

`mas prompt` records the pending handoff the dispatch serves: the oldest pending
handoff addressed to that agent, or the one named with `--handoff-id` (MCP:
`mas_prompt_envelope` `handoff_id`). `mas ingest --dispatch-id <id>` then marks the
served handoff `completed`, with `completed_by_handoff` on it and `answers_handoff`
on the new record. The new handoff's task text is the wire `summary`, else `rsn`,
cut to 200 characters; the old default text appears only when the reply has
neither, and `output_lint` flags it. An ingest without a dispatch receipt leaves
every pending handoff untouched. `mas resume`, `mas status` and `CHECKPOINT.md`
print a "Stale delegation" block for pending handoffs older than 14 days or older
than the latest decision. `mas pending <project> --expire-older-than <days>`
(MCP: `mas_pending` `expire_older_than_days`) sets `expired` with a reason and
prints each handoff it touched; it never changes accepted or completed ones.

A receipt that does not verify (mismatched, replayed, unmatched or superseded) stops the
whole ingest before any write, whatever the reply asks for. The dispatch it named stays
open, so ingest again with the right dispatch id, provider and model. A dispatch is open
until a receipt consumes it, a handoff records it or a reissue supersedes it. A dispatch that
`mas run` selected (stored as `enforced`) is never open, because the engine makes that call
itself and no receipt follows. `mas resume --show-prompt` refuses like `mas prompt` while a
dispatch is open, and the dispatch guard does not accept a superseded id. `mas registry seed`
and `list` use the configured database.

On a migrated SQLite project, one ingest commits the reply's handoff, decisions, artifacts, events
and phase change in a single transaction. If the commit fails, nothing is written and the dispatch
stays open. Unmigrated projects and PostgreSQL still commit call by call. Engine reads use the
configured database, never a fixed `mas/data` path.

Each entry of a stored HR plan has an id, `plan_entry`. A master delegation names the entry it serves with
`plan_entry` in its wire block or handoff payload. A second HR plan is merged with the stored one: an old entry
leaves only when a handoff from the master that names it is accepted or completed, or when a master decision
carries `withdraw:<plan_entry id>` in `related_to`. A pending, rejected or expired handoff removes nothing.
In `mas run`, a delegation that names no entry gets suggested parameters only from the plan HR returned in that
run; a named entry brings its own. No override is logged for a named entry that is open, `ready` and planned
for the agent it is given to; every other delegation is checked against that run's plan only.

### Checkpoint notes, snapshots, trust review and owners (release 3)

`CHECKPOINT.md` keeps the text between `<!-- session-notes:start -->` and
`<!-- session-notes:end -->` byte for byte whenever the engine rewrites it, so session
notes belong there; no checkpoint backups are written. While a project is open, each
snapshot keeps the newest 10 and the first of each label and deletes the other
`shared_state_snapshot_<label>_<timestamp>.yaml` files; nothing under `decisions/` is
deleted, and `mas close` still removes the snapshots.

`mas status` prints "Trust review due" for a T3 agent with more than 25 handoffs, or
with more than 20% of them once the project has 10. A decision whose `related_to` holds
`trust-review:<agent_id>` settles it. The check changes no tier and blocks nothing.

`mas sync` prints a skip line for each project that another machine owns or that waits
for an owner. `mas doctor` prints this machine's id and the owner counts, and
`mas doctor <id>` prints that project's owner. `mas status` answers from the project files
within a second when another process holds the store, and prints tokens as unavailable.

`mas reopen <project> --phase execution` (MCP: `mas_reopen`) applies the plan approval gate
to a standard project and refuses with its reasons; approve the plan with `mas approve-plan`
first. Lite projects and other phases reopen as before.

### Parent-side work and approvals (prop-003)

Parent-side integration or release work runs on a self-dispatch: run
`uv run mas prompt <project> master_orchestrator --surface <s> --json` first,
do the work, then `mas ingest` it with task text 'release <unit>: <what>' and a
payload `approvals: [{unit, variant, decision, commit, date}]`. Each row lands in
`decisions.approvals`; a row without its approving decision, or sent by any agent
other than the master, is skipped with a warning. An implementation decision
names `covers_handoff` (or a bypass decision), or `mas consistency` exits 1.
An approvals row for a unit that is not on the task board is written with a warning.

Before a unit is published, run `mas release-check`. It refuses a unit that is not on
the board, is at a stage other than `approved` or `released`, was reviewed at another
commit, or has an open finding. A decision can accept open findings only, and it must
name each finding id. The check informs whoever orders the release and does not
replace that decision. A sha may be short, from 7 characters. The review records its
results on the unit with `uv run python -m mas.core.engine.task_board add-finding`,
`close-finding` and `set-reviewed-commit` (MCP: `mas_add_finding`,
`mas_close_finding`, `mas_set_reviewed_commit`).

After `mas release-check` passes, or a decision orders the release over its refusal, run the
`release-verification` skill: it freezes the source before integration, compares numbers
within stated tolerances afterwards, proves a prose-only pass left the code unchanged, checks
that the released bytes equal the approved variant, and writes
`release/<decision-id>/release_manifest.json` and `FINAL_VERIFICATION.md`.

### Surface parity and the loaded-version guard (prop-028)

CLI and MCP surfaces are held at parity by `mas/core/surface_parity.yaml`: every
command and tool is paired, or one-sided with a reason, and
`mas/tests/test_surface_parity.py` fails on an unmapped command or tool, on a
pair that does not share its core call, and on a JSON-payload tool whose
docstring omits a field its validator requires. JSON-payload tools return the
validator's message (for example the missing `completion_criteria`) instead of
raising. MCP twins added in release 2 include `mas_log_tokens`, `mas_tokens`,
`mas_check_artifacts`, `mas_skill_usage`, `mas_reopen` and `mas_close` (same
preflight and `--force --decision` rule as `mas close`). The MCP server records
a fingerprint of `mas/core/**/*.py` at start and refuses every tool, naming the
changed files and 'Restart mas-server', when the core on disk differs from what
it loaded; restart `mas-server` after any engine change, and develop engine
changes in a worktree, not the tree that serves live projects. Build that worktree with the
Python version of the live environment (`uv sync --python <version> --all-extras`), because
`uv` otherwise picks the newest one installed and the tests then miss faults of the live version.

`mas doctor` and `mas_surface_check` compare each surface and tier with the models
its client lists. `MAS_SURFACE_CHECK=off` removes the lines from `mas doctor`.

### Dispatch guard and standing rules (prop-001, prop-012)

`mas check-dispatch --agent-type <type> --prompt <text|-> [--cwd <dir>] [--surface <name>] [--json]`
(MCP: `mas_check_dispatch`) decides whether launching a roster agent carries an
engine dispatch. It blocks, with exit code 2, only when the type maps to a roster
agent, the launch is governed, and the prompt names no engine dispatch for that
project and agent (`dispatch <uuid>`, `dispatch_id: <uuid>`, `dispatch_id=<uuid>`
or `"dispatch_id": "<uuid>"`). `MAS_BYPASS_DECISION=<id>`, naming a
`user_authorized_bypass` decision in the project, turns a block into an override.

A launch is governed when an active project opts in by listing directories in
`project_definition.governed_paths` and the working directory, or a path in the
prompt, lies under one. Only `master_orchestrator` writes that field; a project
without it is never blocked. Governed launches append a line to the project's
`logs/dispatch_guard.log`.

The standing-rule register is an optional `governance/standing_rules.yaml` in the
project directory; copy `mas/templates/standing_rules.yaml` to start one. Each rule
has an `id` that starts with the decision that set it (or with its source name, such as
`prose-craft/always`, when the rule comes from repository policy), a one-line `text` of at most
200 characters, a `scope` (`agents`, optional `units`), a `check`, a `status` and,
for a retired rule, the replacing decision in `retired_by`. A malformed register
stops prompt assembly with an error. The envelope for each agent in scope gains a
"Standing Rules" section listing every active in-scope rule id with its text; the
text is cut at a size cap, the ids never are, and retired rules and rules scoped to
other agents are not shown. A project with no register gets no section.

### Review-driven projects — re-baseline before planning (proj-008 / prop-008-004)

When a project's brief is an external review, audit, or bug report, treat each
finding as a **hypothesis, not ground truth** — reviews are point-in-time
snapshots and the live repo may have moved on. Before committing the execution
plan, verify every finding against the current `HEAD` (run the suite, the
validators, `mas doctor`, and check the specific files named). Skip or downscope
findings that are already resolved, and surface the re-baseline as a scope
decision. In proj-YYYYMMDD-NNN ~70% of a fresh review was already fixed;
verifying first avoided writing tests for failures that no longer existed.

---


### Memory by task (release 4)

Prompt assembly chooses memory by the dispatch: the serving handoff, its unit and the rules in
scope. Decisions come first, then close summaries and routed lessons of the project family,
then earlier handoffs, within about 1,200 tokens; housekeeping events are never injected, and
consultants and the inquirer get no task memory.
Decisions the task names come first. In a log of at most 25 standing decisions the newest follow.
In a longer log the rest are taken in turn from the unit, the text match and the rules in scope,
and a dispatch with no task text, or with a text that the engine wrote and that names no work (a
delegation record, an ingest record or a parallel dispatch), is searched by the project goal and
takes the newest decisions in turn as well. Standing rules (`governance/standing_rules.yaml`,
still the edited source) and the lessons routed at close (`memory_routing.yaml`) are indexed as
events when a prompt is assembled and at close, so the MCP tool `mas_query` finds a rule by its
decision id. Assembling a prompt can therefore write those index events.

### Delivery pointer and reliability verdicts (release 4)

`mas close` records each delivery tree (`project_definition.governed_paths`, and `target_area`
when it is a directory) in `PROJECT_SUMMARY.md` and in the `project_closed` event: repository
root, HEAD, whether the tree was clean, and the sha256 of the committed governance and
release-manifest files. A path that is not a git repository is recorded as such and does not
stop the close.
A relative path is read from the repository root of the MAS tree, not from the working
directory, and is recorded as absolute.

A `reliability_engineer` reply carries `verdict` (`pass` or `fail`), `defects`, `rechecked` and
`kit` in its wire block, and `mas ingest` warns when the verdict is missing. The evaluation
report counts the verdicts from the handoffs. Parallel rounds start from
`mas/templates/round_kit/`.

When `evaluation/PROCESS_FINDINGS.yaml` exists, `training_engine.py analyze` (MCP:
`mas_analyze_training`) proposes one candidate per went_badly finding of medium or higher
severity and marks it systemic when the same component recurs elsewhere; candidates from
scores are labelled `score-only`, and a score measured before a rejection that names its fix
is not proposed again.
## Agent Network

The diagram below shows the current live network used by orchestration, delivery,
consultation, supervised work, and session automation.

### Invoking the Network
Always start by invoking `master_orchestrator`. It reads the project brief, initializes
state, and coordinates the rest of the network.

```
User → master_orchestrator
  ├── scribe_agent          (project memory, folder init)
  ├── hr_agent              (capability discovery, gap certs)
  ├── inquirer_agent        (intake, clarification Q&A)
  ├── product_manager_agent (requirements, product plan)
  ├── project_manager_agent (milestones, tasks, execution)
  ├── evaluator_agent       (metrics, evaluation report)
  ├── trainer_agent         (improvement proposals — L0 advisory)
  ├── delivery_engineers
  │   ├── canonical_engineer   (schemas, provenance, validation)
  │   ├── analysis_engineer    (flattening, reports, QA views)
  │   ├── integration_engineer (connectors, dry-run diffs)
  │   └── reliability_engineer (tests, gates, coverage)
  ├── supervised_agents
  │   ├── spawner_agent        (draft agent packages — T2 supervised)
  │   └── librarian_agent      (FTS, vacuum, graph migration)
  ├── consultant_panel
  │   ├── risk_advisor
  │   ├── quality_advisor
  │   ├── devils_advocate
  │   ├── domain_expert
  │   └── efficiency_advisor
  └── infrastructure
      └── session_scheduler    (scheduled resume + project locks)
```

### Consultation Triggers
**All 5 consultants** (`spawn`, `scope_change`):
These are mandatory types — the full panel is always convened.

**Core-three consultants** (`governance`, `escalation`, `architecture`):
Scoped panel: `risk_advisor`, `quality_advisor`, `efficiency_advisor`.

If **all responding** consultants return `high` risk → `human_escalation_required = true` (hard stop).

---

## Core Modules

Modules in `mas/core/` (top-level, always use these paths):

| Module | CLI entry | Purpose |
|--------|-----------|---------|
| `cli.py` | `mas` / `uv run mas` | Top-level CLI entry point |
| `db.py` | — (library) | Central SQL access layer; `semantic_search()`, `query_token_usage()`, shared-state SQL helpers |
| `wire_protocol.py` | — (library) | Compact wire format for handoff payloads |
| `config.py` | — (library) | System configuration loader |

Modules in `mas/core/engine/` (engine subpackage — use full path):

| Module | CLI entry | Purpose |
|--------|-----------|---------|
| `shared_state_manager.py` | `python mas/core/engine/shared_state_manager.py` | Project state, access control, snapshots |
| `handoff_engine.py` | `python mas/core/engine/handoff_engine.py` | Handoff creation, acceptance, SQL logging |
| `intake_checker.py` | `python mas/core/engine/intake_checker.py` | Spec quality scoring (threshold ≥ 0.85) |
| `capability_registry.py` | `python mas/core/engine/capability_registry.py` | Roster, gap certificates, match scoring |
| `task_board.py` | `python mas/core/engine/task_board.py` | Milestones, tasks, dependency chains |
| `metrics_engine.py` | `python mas/core/engine/metrics_engine.py` | Project + agent scoring, eval reports |
| `spawn_policy.py` | `python mas/core/engine/spawn_policy.py` | Spawn validation; `LITE_MODE_NO_SPAWN` check |
| `training_engine.py` | `python mas/core/engine/training_engine.py` | Proposal generation, backlog management |
| `consultation_engine.py` | `python mas/core/engine/consultation_engine.py` | Consultation lifecycle, synthesis |
| `agent_runner.py` | — (library) | Provider-adapter runner for Anthropic, OpenAI-compatible, LiteLLM, and custom transports; logs token and route telemetry |
| `prompt_assembler.py` | — (library) | State projection + FTS5-aware prompt building |
| `access_control.py` | — (library) | Field-level write permissions matrix |
| `skill_bridge.py` | — (library) | Agent-to-skill gateway with auth matrix |
| `audit_logger.py` | — (library) | Structured YAML event logging |
| `checkpoint_writer.py` | — (library) | Human-readable project checkpoints |
| `output_linter.py` | — (library) | Wire protocol compliance scoring: `check_wire_compliance(payload)` → `(float, list[str])`; `wire_compliance_rate(payloads)` → `float` |
| `lifecycle_guard.py` | — (library) | Handoff count policy: `check_handoff_count(phase, count)` → ok/warn/flag; stale handoff expiry: `expire_stale_handoffs(pending, phase_closing)` → `(still_pending, expired)` |

The audit log rotates at 5 MB. A rotation deletes rotated files older than 365 days. A log that cannot be
written never fails a governed write; the next successful write records how many events the process lost.

> **Note:** Always use the activated venv (`mas/core/engine/`) not `uv run python` (slower; fails with Windows App Store Python).

---

## Key File Locations

```
mas/
├── core/               Python engine
│   ├── cli.py          CLI entry point
│   ├── db.py           SQL access layer (semantic_search, query_token_usage)
│   ├── wire_protocol.py
│   ├── config.py
│   └── engine/         Engine subpackage (20 modules)
├── data/
│   └── episodic.db     Local SQLite fallback store
├── agents/             → see ../agents/ at repo root (symlinked globally)
├── policies/           Governance rules (YAML)
├── templates/          Handoff, spawn, eval report templates (YAML)
├── domains/            Domain context injected into domain_expert (Markdown)
├── foundation/         Shared state schema, memory types, folder structure
├── roster/
│   ├── registry_index.yaml     Active agent registry
│   ├── version_history.yaml    All roster changes (append-only)
│   ├── training_backlog.yaml   Created at runtime by training_engine
│   └── trust_tiers/            Tier definitions
├── tests/
│   ├── unit/           Per-module unit tests
│   ├── integration/    Per-phase integration tests
│   ├── governance/     Access control and immutability tests
│   └── prompts/        Agent prompt tests
├── projects/           Runtime project data (gitignored)
├── system_config.yaml  Master configuration
└── AGENTS.md           ← canonical MAS instructions
```

---

## Governance Rules (summary)

| Rule | Detail |
|------|--------|
| Handoff protocol | Every delegation uses `handoff_engine.py` — no informal routing |
| Access control | Each shared state field has an owner; writes from non-owners fail |
| Approval authority | Only `master_orchestrator` can call `sm.approve()` |
| Spawn limits | Max 3/project · max 1/phase · no recursive spawn |
| Spawn prerequisites | Gap cert (master-approved) + consultant review + worthiness check |
| Training authority | L0 — proposals only; Trainer cannot apply changes |
| Trust promotion | Requires human approval — not automated |
| Unanimous risk | 5/5 consultants at `high` → human escalation required (hard stop) |
| Delivery handoff field | Delivery agents (`canonical_engineer`, `integration_engineer`, `reliability_engineer`) MUST include `tasks_completed` in their handoff payload; `handoff_engine.py` warns if missing |

---

## Adding a New Domain

Drop a Markdown file in `mas/domains/{domain_name}.md`.
The `domain_expert` consultant will inject it automatically when `decision_type` matches.

Current domains: `software_engineering` · `data_science` · `content_creation` · `research` · `learning_analytics`

---

## Running Tests

```bash
pytest mas/tests/                      # Full suite (activate venv first)
pytest mas/tests/ -x                   # Stop on first failure
pytest mas/tests/unit/                 # Unit tests only
pytest mas/tests/ --cov=mas/core       # With coverage

# Or via uv (slower, rebuilds wheel):
uv run pytest mas/tests/
```

The legacy graph-memory subsystem (`graph_memory.py` and its tests) has been removed; the repo uses the SQL-backed path — `mas/data/episodic.db` plus the SQLite `agent_graph` tables read by `prompt_assembler._graph_context()` (req-005 / decision d-003).
