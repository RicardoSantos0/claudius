# What stays stable

A project started on one 0.x version can be resumed, audited and closed on any later 0.x version, because the record it writes and the manual loop that writes it change only through the procedure at the end of this page. Everything else may change in any release, with a changelog entry. Version 1.0 will promise the same list without the 0.x escape hatch: a breaking change to it will then need a new major version.

## The stable surface

**The manual loop and the governed record.** These commands keep their names, their required arguments and the meaning of their exit codes: `init`, `status`, `resume`, `pending`, `prompt`, `ingest`, `decide`, `decisions`, `approve-plan`, `release-check`, `handoff-complete`, `log-tokens`, `snapshot`, `close`, `reopen` and `sync`. An option may be added, and a new refusal may be added where the governed record would otherwise be wrong, but an option is not renamed or removed. Each command except `resume` keeps its MCP twin; MCP clients read what `resume` prints from `mas_status`, `mas_pending` and `mas_next_agent`.

**The wire block.** A reply is applied through a fenced `json` block with `_v` and `s`, and with `art`, `rsn`, `dispatch_id`, `next_action` and `tasks_completed` where the reply uses them. The status codes `task:complete` (the phase continues) and `phase:complete` (the phase ends) keep their meaning. A reliability reply carries `verdict`, `defects`, `rechecked` and `kit`.

**The project files.** These keep their path and their fields, and a later version reads what an earlier one wrote:

| File | Stable content |
|---|---|
| `shared_state.yaml` | The section names and the owned fields of each |
| `decisions/decision_log.yaml` | A flat list; `decision_id`, `value`, `rationale`, `source`, `related_to`, `supersedes_acceptance`, `criteria_unchanged`; the short keys `id` and `v` stay readable |
| `execution/task_board.yaml` | Tasks, milestones, and units with `stage`, `aliases`, `open_findings`, `reviewed_commit` |
| `execution_plan.yaml` | `approval_status` and `approval_decision` |
| `governance/standing_rules.yaml` | Rule id, text, scope, check, status, `retired_by` |
| `memory_routing.yaml` | `note`, `lesson`, `home`, `ref`, `reason` |
| `CHECKPOINT.md` | The text between `<!-- session-notes:start -->` and `<!-- session-notes:end -->` |
| `PROJECT_SUMMARY.md` | The summary the close embeds in the `project_closed` event |

## What may change in any release

Everything outside that surface may change, because it is where the engine still learns: the Python modules and their functions, the text and order of the sections in a prompt envelope, the memory ranking, the metrics and their weights in `evaluation_policy.yaml`, the routing profiles and model lists, the autonomous loop of `mas run`, the agent definitions, and every command not listed above. A score computed by one version need not equal the score another version computes from the same record.

## How a stable item changes

A change that breaks the stable surface is announced under "Breaking changes" in `CHANGELOG.md` and released in a new minor version. Where the old form can still be read, it is read for at least one further minor version, and the engine says what to change. Release 3 (0.4.0) is the pattern: `mas decide` began to require `--source`, the changelog named it, and decisions recorded without a source remained valid.

## Known limitations

- One machine writes a project at a time; a second machine takes it over through `mas project handover` and `mas project import`. There is no multi-user deployment.
- State lives in a local SQLite store by default. The PostgreSQL adapter passes contract tests only and has not run against a live server.
- Memory retrieval by task carries about half of the decisions a person would brief by hand (42 of 73 on ten past handoffs, measured in release 4); a brief should still name the rulings it depends on.
- `mas run` needs credentials for its catalog and is less tested than the manual loop.
- No package is published on PyPI; install from the repository or a built wheel.
