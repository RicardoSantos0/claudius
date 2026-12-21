# /resume-mas

Resume a MAS project from its last checkpoint after a session break.

## Usage

```
/resume-mas [project-id]
```

Project IDs use the format `proj-YYYYMMDD-NNN-slug` (e.g. `proj-YYYYMMDD-NNN-session-scheduler`).
If `project-id` is omitted, you will be prompted to list active projects.

## What this command does

0. Checks that no other session is driving the project, and stops to ask if one is
1. Locates the latest `CHECKPOINT.md` for the project
2. Reads the checkpoint to reconstruct full project context
3. Reads current shared state to verify nothing has changed since the checkpoint
4. Invokes `master_orchestrator` with all context needed to continue from the exact point where the session ended

## Steps

$ARGUMENTS

You are resuming a MAS project after a session break.

**Step 0 — Check for a live concurrent driver**

Another session may be driving this project right now, and two sessions that both write to it can undo each other. Before anything else, look at three things for the project:

```bash
uv run mas events $PROJECT_ID --limit 20
uv run mas dispatches $PROJECT_ID
```

- Recent events: any event from the last few minutes that this session did not cause.
- Dispatches without a receipt: a dispatch sent a short while ago that has no receipt yet is work in flight.
- Uncommitted changes you did not make, in the repository the project edits (`git status`).

If any of them shows a driver, stop and ask the user whether to continue, wait or take over. Do not resume on a guess. When all three are quiet, go on to Step 1.

**Step 1 — Locate the project**

If a project ID was provided as the argument, use it directly.
Otherwise, run:
```bash
uv run mas roster
ls mas/projects/
```
Then ask the user which project to resume.

**Step 2 — Read the checkpoint**

```bash
cat mas/projects/$PROJECT_ID/CHECKPOINT.md
```

Read this file carefully, starting with the text between the `session-notes` markers at its end: it is written by people and survives every regeneration. The file tells you:
- The current phase
- The last accepted handoff
- Any pending handoffs
- Active delivery risks
- The execution plan path

**Step 3 — Verify current state**

```bash
uv run mas status $PROJECT_ID
uv run mas pending $PROJECT_ID
```

Read the "Stale delegation" block first, in the checkpoint and in the `mas status` output. It lists pending handoffs older than 14 days or older than the latest decision, with their age and the number of decisions recorded since. For each entry ask the master to complete it (record the work that answered it with `mas prompt` and `mas ingest --dispatch-id`, which closes the served handoff), expire it (`uv run mas pending $PROJECT_ID --expire-older-than <days>`), or re-delegate it. Do not accept a stale handoff as live work without that choice.

Cross-check with the checkpoint. Pending handoffs that are not stale take priority.

**Step 4 — Resume as master_orchestrator**

You are now acting as `master_orchestrator`. Based on the checkpoint:

- If there are **pending handoffs**: accept them and continue from the result
- If the last handoff was **accepted** and the phase is in progress: determine the next action from the execution plan and issue the appropriate handoff
- If a **phase just completed**: snapshot the state, advance the phase, and continue

Continue the project from exactly where it left off. Do not re-do completed work.

**Step 5 — Confirm resume to user**

Tell the user:
- Which project was resumed
- What phase it is in
- What the next action is
