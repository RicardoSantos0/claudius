---
name: release-verification
description: Use when someone asks to verify a release, check that integration changed no results, prove a prose-only pass left the code alone, confirm the published files equal the approved ones, or write the release manifest and FINAL_VERIFICATION.md.
argument-hint: "<project-id> <unit-id> <commit> [release-decision-id]"
---

# Release Verification

A release is verified when someone other than its author can re-run the evidence and get
the same answer, so this skill records every check as a file and never as a sentence. It
runs after `mas release-check` and before anything is published. Its five steps freeze the
source before integration, compare the results after it, prove that a prose-only pass left
the code untouched, prove that the released bytes are the approved bytes, and write a
manifest of what was published with one FINAL_VERIFICATION.md per release decision.

The steps apply to any built artifact: a package, a report, a data release. The worked
example below is a notebook, because a notebook mixes code, prose and printed numbers in
one file and so exercises every step.

## Before you start

Run the release check for the unit and the commit you intend to publish:

```bash
uv run mas release-check <project-id> --unit <unit-id> --commit <sha> [--decision <id>]
```

Save its output as `release/<release-decision-id>/release_check.txt`. If it refuses,
stop and hand that output, unchanged, to whoever orders the release. The
check informs that decision and does not replace it. The person who owns the release (a
maintainer, an instructor, a client) may still order the release early or over a refusal;
continue only once a recorded decision says so, and cite that decision and every refusal
line in FINAL_VERIFICATION.md. Two readings are wrong and are refused here:

- A sign-off that a draft is ready (camera ready, review passed) is not an approval and not
  a release. The release needs its own approving decision.
- An approval is dated when it is recorded. Never backdate one to the day the work was
  done; a late approval says it is late.

Keep every record in the delivery repository under `release/<release-decision-id>/`, and
commit it with the release. When that repository is one of the project's
`governed_paths`, `mas close` hashes the committed manifest into the project's delivery
pointer, because it records files whose name contains "manifest" under a path that
contains "release".

Below, `$SKILL_DIR` is the folder that holds this file. The script needs only the Python
standard library. Each command prints JSON, exits 0 on a pass, 1 on a failure and 2 on a
usage error; save its output next to the record it checks.

## Step 1: Freeze the source before integration

Before any integration edit, record a digest of each code cell or module and every number
the files print:

```bash
python $SKILL_DIR/scripts/release_verify.py freeze --root <tree> \
  --out release/<id>/frozen.json [--ignore-lines '<regex>'] <files or folders>
```

Freeze the files whose results the release quotes: executed notebooks, results files,
modules. Pass `--ignore-lines` for output lines that change on every run, such as timings
or dates; the pattern is stored in the record, so step 2 applies the same rule. Do not
freeze after integration has started, because the record would then certify the edit
it should test.

## Step 2: Compare after integration within stated tolerances

After integration, re-run the artifacts and compare their numbers with the frozen record:

```bash
python $SKILL_DIR/scripts/release_verify.py compare release/<id>/frozen.json --root <tree> \
  --abs-tol 1e-9 --rel-tol 1e-12 > release/<id>/compare.json
```

Both tolerances are required, so the record always states them. Choose them before the
run and justify them in FINAL_VERIFICATION.md; widening a tolerance after a failure turns
the check into a description of the failure. A changed count of numbers fails as surely as
a changed value, because a lost line of output is a lost result. When a value moves for a
reason the release intends, record the decision that accepts it rather than re-freezing.

## Step 3: For a prose-only pass, prove the code is unchanged

When a pass was meant to change prose only, compare syntax trees rather than text:

```bash
python $SKILL_DIR/scripts/release_verify.py code-unchanged release/<id>/frozen.json \
  --root <tree> > release/<id>/code_unchanged.json
```

Comments, blank lines, spacing and line endings do not count; everything that executes
does, including docstrings, string literals and IPython magic or shell lines. An added or
removed code cell fails. Run the check on the artifact whose code must not change: when a
builder script carries prose inside string literals, its own tree changes with the prose,
so check the notebooks it emits instead.

## Step 4: Assert the released bytes equal the approved variant

Compare what is about to be published with the variant the approving decision names, byte
for byte:

```bash
python $SKILL_DIR/scripts/release_verify.py same-bytes <approved file or folder> \
  <released file or folder> > release/<id>/same_bytes.json
```

For folders, a file present on one side only fails, as does any differing byte; the
report gives the first differing offset. A line-ending conversion is a byte difference.
Fix the release, not the check, and never republish to correct a mismatch you could have
caught here.

## Step 5: Write the manifest and FINAL_VERIFICATION.md

Hash every published file, then re-hash from the published location to prove the manifest
describes what readers receive:

```bash
python $SKILL_DIR/scripts/release_verify.py manifest --root <published tree> \
  --out release/<id>/release_manifest.json <published files or folders>
python $SKILL_DIR/scripts/release_verify.py check-manifest release/<id>/release_manifest.json \
  --root <published tree>
```

Then write `release/<id>/FINAL_VERIFICATION.md` from the template below, one per release
decision. A release that combines several units still gets one file, listing each unit.

## Release checklist

Every item is either done with its evidence named, or the file says why it does not
apply.

1. `mas release-check` output, or the decision that orders the release over its refusal.
2. A self-dispatch covers the parent-side release: `uv run mas prompt <project>
   master_orchestrator --surface <s> --json` before the work, then `mas ingest` with task
   text `release <unit>: <what>` and a payload line
   `approvals: [{unit, variant, decision, commit, date}]`, so the approval lands in
   `decisions.approvals`.
3. The whole test suite ran in an isolated copy of the repository, and every failure is
   listed in `tests/known_failures.yaml` with its decision id. A failure absent from that
   file blocks the release. A nightly run is acceptable when this release reads its
   latest result.
4. Steps 1 to 5 above, each with its JSON record.

## FINAL_VERIFICATION.md template

```markdown
# Final verification: <release-decision-id>

Released: <units and variants> at <commit>, recorded <date of writing>.
Approving decision: <id>. Release check: passed | refused, released under <decision id>.

| Check | Record | Result |
|---|---|---|
| Release check | release_check.txt | <ok or each refusal line> |
| Frozen source | frozen.json | <n> files, <n> code units, <n> numbers |
| Numbers after integration | compare.json | <n> compared within abs <t>, rel <t>; <n> mismatches |
| Code unchanged (prose-only) | code_unchanged.json | <n> units checked; <n> changed, or "not a prose-only pass" |
| Released equals approved | same_bytes.json | <n> files; <n> differences |
| Manifest re-hash | release_manifest.json | <n> files; <n> problems |
| Whole suite | <run log> | <passed>, <failed>; new failures not in known_failures.yaml: <n> |
| Self-dispatch and approvals row | <dispatch id> | <approvals row written> |

Tolerances: <why these values>.
Exceptions: <each with its decision id, or "none">.
```

## Worked example: a notebook unit

A unit ships `lesson.ipynb` and `results.json`. Before integration, freeze both with
`--ignore-lines 'took .* s$'` so timing lines hold no numbers. The integration engineer
then merges reviewed prose into the notebook and re-executes it. `compare` checks every
printed score against the frozen record within the stated tolerances; `code-unchanged`
proves the merge touched no code cell, since the pass was prose only. The approved
variant sits in the review folder and the release copy in the public tree, so
`same-bytes` compares the two folders. Last, `manifest` hashes the public files and
`check-manifest` re-hashes them in place, and FINAL_VERIFICATION.md cites all five
records with the approving decision.

## Notes

- The script proves identity and agreement. It does not prove that the results are right,
  that the prose is accurate, or that the approval was given; those come from the review
  and the decision log.
- The verifier runs every command. A delivery agent's report that the bytes match is a
  claim to check, not a record.
- Never edit a frozen record, a manifest or a JSON result by hand. Re-run the command, and
  when a value changes on purpose, record the decision that accepts it.
- The script reads text outputs only: `text/plain` results and printed streams. Numbers
  inside images or HTML tables are not compared; print what the release quotes.
