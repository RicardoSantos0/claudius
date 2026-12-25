# Round kit

Copy this folder to `mas/projects/<project-id>/execution/rounds/<round-name>/` before a parallel round, and fill in the two lines below.

- decision: <id of the decision that ordered the round>
- handoff: <id of the handoff the round answers>

| Folder | Holds | Written by |
|--------|-------|------------|
| `brief/` | one brief per agent | parent, before dispatch |
| `out/` | what each agent produced | the agent named by the brief |
| `verify/` | verifier reports and their evidence | verifiers |
| `parent/` | integration scripts, release hashes, the final verdict | parent |

Briefs and outputs stay here, under the project, and never in a session scratchpad, because a restart empties the scratchpad while agents still read from it. The reliability reply that closes the round names this folder as `kit`.
