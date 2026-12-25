# Runtime Storage Contract

This document separates canonical source from active MAS runtime state and
defines safe reconciliation and cleanup behavior.

## Active Store and Project Workspaces

`mas/data/episodic.db` is the active local SQL runtime database. It stores event
history, FTS search tables, shared-state projections, graph rows, and
registry-derived tables. It is runtime state, not source, and is gitignored.

`mas/projects/` contains per-project workspaces. A `shared_state.yaml` file is the
compact operational projection; `agent_events` is the queryable event ledger.
Projects may be flat (`projects/<id>/`) or grouped
(`projects/<family>/<id>/`). Do not keep two workspaces with the same project id,
and do not treat a state-less stub as a valid project.

The configured relational backend is authoritative for both shared-state and
event operations. With SQLite, `MAS_SQLITE_FALLBACK_URL` redirects default
initialization, append, and query operations together; an explicit `db_path`
still wins. Higher-level database helpers and `EventRecorder` must defer omitted
paths to runtime configuration rather than re-passing the repository default.

For a migrated project the SQL `shared_states` row is the authority. A project
is migrated when its row carries a render hash; until then `shared_state.yaml`
is authoritative and the row is a mirror. A migrated state write is one
transaction holding the versioned row and its event (for a decision, the
`decision_recorded` event under the reconciler's deterministic key, so
`mas sync` adds none; for a phase change, its `phase_transition` event, matched
by `from_phase`). `shared_state.yaml` and `decisions/decision_log.yaml`
are then rendered from the committed row and their SHA-256 is recorded. A
failed commit leaves both files unchanged. Load reads SQL for a migrated
project, so the files may be deleted and are re-rendered by the next write.

For a migrated project on SQLite, one manual ingest is one transaction: the
state row with its handoff, the handoff events, the dispatch receipt, the
token record and the route-telemetry row commit together or not at all, and
the files are rendered from the committed row afterwards. An unmigrated
project keeps separate writes.

A project becomes migrated only through `mas state import --from-yaml`
(`mas_state_import` over MCP), for one project or `--all`. The import covers
every folder with a `shared_state.yaml`, active or closed, flat or inside a
family folder; a folder without one is skipped and reported, not an error.
It takes an online backup of the SQLite store first, merges any decision that
exists only in `decisions/decision_log.yaml` into the state, commits the row,
renders both files and records `state_imported` for the project. A second run
finds the render hash and adds nothing, including no backup. On PostgreSQL the
import takes no file backup, so run `pg_dump` first; that path has not run
against a live server. The command is the only way to read a YAML file back
into SQL. Nothing in the engine migrates a project on its own, so a clean
checkout keeps YAML authority until the import runs.

Because SQL is the authority, a hand edit of a rendered file is drift, not a
change. `mas doctor` reports every migrated project whose files no longer match
the recorded render hash and lists every project that is still unmigrated. A
migrated project whose files were deleted is not drift; the next write renders
them again.

`mas sync` is the repair for two kinds of debt. It adds the canonical events a
project lacks, and for a migrated project it re-renders both files from the row
after saving the edited copies as `*.hand-edit-<time>`. Both repairs are
idempotent, and `mas sync --dry-run` names what each would do. `mas close`
refuses a migrated project while that debt is above zero and names the
`mas sync <project>` command that clears it. A project that has not been
migrated receives a warning instead, because its events were never written with
its state and the debt is expected until the import.

Governed reads open the SQL store read-only through `core/engine/readers.py`;
a migrated project answers every read from its row with `shared_state.yaml`
absent. `agent_events` has a nullable `dispatch_id` column, added additively
by `init_db`. Each manual ingest writes one `ingest.manual` observability
sample after its commit. `core/client.py` is the read-only typed client; it
imports only `core/engine/readers.py`, and `readers.query` (also behind MCP
`mas_query`) never opens a write connection.

Under topology B each machine has its own SQLite database, which is never
shared between machines; only project folders travel. A project may name an owner machine
(`core_identity.owner_machine`); a write elsewhere is refused before anything
is written, naming `mas project handover`. `mas project handover` writes the
state row, the render hash and every event of the project to
`handover/handover.json` in the synced project folder and releases ownership;
`mas project import` on the other machine inserts the missing events by a
deterministic key, replaces the state and takes ownership in one transaction,
and a second import adds nothing.

The MCP server fingerprints `mas/core/**/*.py` at start and refuses tool calls
while the files on disk differ from the loaded ones; a restart clears it.

## Provider Memory Boundary

MAS has no Claude memory, Codex memory, OpenCode memory, or Copilot memory.
Provider-local auto-memory is generated client state and is never part of the
MAS storage model.

Repository instructions have one content-bearing source per scope:

- `AGENTS.md` for repository-wide instructions;
- `mas/AGENTS.md` for MAS-specific instructions.

`CLAUDE.md`, `mas/CLAUDE.md`, and
`.github/copilot-instructions.md` are discovery shims only. Provider-local
memory may remain enabled as a non-authoritative recall cache.

`mas close` is the provider-neutral synchronization boundary. It preserves an
existing hand-authored `PROJECT_SUMMARY.md` or creates a compact one from final
shared state, then embeds the exact same text and path in the `project_closed`
event. Because event payloads are indexed by the shared SQL/FTS path, Claude,
Codex, OpenCode, GitHub Copilot, and other surfaces retrieve the same closed
project memory through MAS prompt assembly and MCP tools. MAS never writes into
provider-private memory formats.

The pytest suite uses a session-scoped temporary SQLite URL. Tests needing their
own database override that URL or pass an explicit path. A clean suite must
leave operator event/state counts unchanged; the cleanup tool is a detector and
recovery path, not a substitute for isolation.

Each closed project contains `PROJECT_SUMMARY.md`, preserved or generated at
close and mirrored into the `project_closed` event for cross-provider recall.

## Deterministic Reconciliation

`mas sync` reconciles file state into the event ledger with deterministic
per-project keys:

- `project_initialized`;
- `phase_transition:<phase>`;
- `decision_recorded:<decision>`; and
- `project_closed`.

A second reconciliation over unchanged state must add zero events. Use
`mas sync --dry-run` before and after repairs; the final preview must report zero
additions and no re-render.

## Backups, Integrity, and Recovery

`mas/data/backups/` contains gitignored local recovery copies. Maintenance that
deletes runtime rows must create a consistent SQLite online backup before
mutation. Validate recovery copies with `PRAGMA quick_check`; copying a live WAL
database file directly is not an acceptable backup procedure.

`mas doctor <project-id>` reports:

- SQLite `PRAGMA quick_check` integrity;
- deterministic state-to-event reconciliation debt;
- split-brain, ungrouped, and stub workspace layout;
- disk/state decision consistency; and
- migrated projects whose rendered files differ from SQL, and projects not yet
  migrated;
- incomplete decision records plus probable plan/board identifier duplicates; and
- semantic capability drift between registry YAML and its SQLite projection.

`mas consistency <project-id> --repair-preview` shows the plan and board IDs,
descriptions, dependencies, statuses, and similarity scores for probable
duplicates. Exact IDs remain authoritative. Ambiguous candidates are never
merged automatically, and the preview does not write either store.

Repair registry drift with the roster/capability sync tools, not by editing
SQLite rows manually.

## Optional and Generated Stores

Optional vector storage belongs under `mas/data/`:

- `mas/data/chromadb`;
- `mas/data/vector_memory.db`.

Generated build, cache, and visualization output is not canonical runtime state.
Classify it before cleanup.

## Cleanup Rule

First classify, then archive or back up, then delete, then verify. No runtime DB,
project history, vector store, or build artifact should be removed solely because
it looks cluttered. `mas/tools/purge_test_noise.py` understands nested
family/project layouts, previews exact row classification, and creates an online
backup before `--apply`.
