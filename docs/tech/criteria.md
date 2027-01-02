# Criteria model: why runs are built this way

This page keeps the reasons. The contracts live in [cases](cases.md),
[runner](runner.md), [results](results.md) and [storage](storage.md); the decision
record is [ADR 0004](../decisions/0004-feedback-only-inspection.md).

A run measures how much of the problem the agent solves on its own versus how much
the simulated user has to point out. That needs one catalogue of requirements that
the simulated user, the done-check judge, the final judge and the metrics all share.

## Criteria

- A criterion belongs to an ordered `[[phase]]`. `must = true` gates pass/fail; a
  nice-to-have (`must = false`) is graded and nudged but never gates. Background
  the simulated user may mention lives in `[user] background` and is never graded.
- A criterion carries `user_knows` (what the user knows; the simulated user sees it;
  for a must criterion it must contain everything its `pass_if` or verifier requires) and
  either `pass_if` (the precise pass condition; only the done-check judge and the
  final judge see it, so it can be strict without leaking into the conversation) or
  a deterministic `verifier` that replaces the judge for that criterion.
- `[after_the_run]` criteria are graded once on the saved files: `pass_if` by the
  judge, `verifier` by its script, `rubric_file` as a scored quality rubric.
  `[graders] context` goes to every judge call (done-check, final, rubric and
  red/green) and never to the simulated user or the agent.
- Gating lives only on must criteria. Quality rubrics are scored but never gate.
  Freeze requires at least one phase and a must criterion in every phase.

## Loop: nudging the earliest phase with a must criterion not met

At each done point the done-check judges every criterion of the reached phases.
The runner nudges the earliest phase with a must criterion not met, so a regression
in an earlier phase is repaired before later work, and a follow-up is delivered
only once no phase up to its own phase blocks. The simulated user is handed each not-met
criterion's id, `user_knows` and a fixed category (`not met` or `check crashed`),
never `pass_if`, a verifier's output or the judge's observation, and says in the user's
words that the result does not match what the user wants yet (for both `not met` and
`check crashed`, without claiming to have seen an error) and repeats what `user_knows` asks
for as a wish, never as a finding about the result, without inventing details or
claiming to have run, tried, tested or seen anything. Every nudge is journaled as a `nudge` event with the
handed set and whether the agent's terminal accepted the submission. Pacing is the
harness's job: nothing in a voice asks for one criterion at a time.

A done check is feedback only. It never yields pass or fail and its snapshot is
never graded, though it can withhold a verdict: through phase reach for stops the
agent did not cause, and through a dispute when the saved files are the checked
snapshot. This keeps the loop's vocabulary equal to the grading vocabulary without
making the final grade circular (ADR 0004). Verifier criteria read each execution
with one shared classifier in both places: a verifier that ran and exited without
its pass marker, crashes and import errors included, is not met; only a harness-side
failure (not launched, copy not restored, deadline cut it short) gives no result.
An attempt where a must verifier crashed (not met without its fail marker) while its
own red/green status at grading is not `passed` is excluded (`verifier_unchecked`), so a
broken verifier cannot fail it; a marker-confirmed failure needs no red/green check.

## Credit and unaided score

Each must criterion in a reached phase is credited `unprompted` (1.0: met, never
nudged, never mentioned), `mentioned` (0.75: the simulated user cited it in an ordinary
reply or dialog answer before any nudge), `nudged` (0.25: met only after a nudge,
however many nudges it took; wins over mentioned) or `missed` (0). A nudge counts
even when the agent's terminal never accepted its submission: the journal records
it with `accepted: false` and the criterion is still `nudged`. The score is the mean
over must criteria with `user_volunteers = false` in reached phases and is unknown,
not zero, when nothing is scorable or when any such criterion ended unclear,
conflicting or without a result. The credit values are fixed constants rather than
case fields, so scores stay comparable across cases.

## Outcomes

`pass` means every must criterion is met in the final grading. A must criterion not met
at the end is a `fail`, including when turns or simulated user replies ran out, because
running out of budget with work undone is the agent's result. Withholding a verdict
(`indeterminate`) is reserved for missing, unclear or conflicting observations and for
stops the agent did not cause. The exact classification is in
[results](results.md#final-grading-and-outcome).

## Budgets and the baseline

Budgets are run options, not case fields: a case describes the work, a run decides
how long to let an agent try. The defaults (60 turns, 40 simulated user replies, 20
done checks) are generous because a baseline is a bench run with one variant named
`baseline`, one repetition, done checks and follow-ups. `baseline CASE` (baseline_cli.py)
makes one and records `RunOptions.baseline_of` = the frozen case ID. A run is the
baseline for case C when `baseline_of` is C, its bench has C as its only case, one
variant named `baseline` and one repetition, and its grading passed;
`baseline.newest_baselines` scans run metadata newest first and stops at the first
such run per case.

The baseline model is sized to the case (baseline.py). Main signals: genuine user
messages in the source session's `from_event..to_event` range (`classify_user_event`)
and active minutes, the sum of gaps between consecutive timestamped events with each
gap capped at 10 minutes; minutes alone are unknown when fewer than two events are
stamped or any stamp cannot be parsed. Secondary signals: changed lines inside `solution.patch`
hunks, must criteria and phases. A signal reaches medium or large at the thresholds
in `resources/baseline/tiers.json`; the tier is the highest one a known main signal
reaches, or, when both are unknown (session not in the store, range missing), the highest tier at least two secondary signals
reach. The same file maps agent and tier to `MODEL@EFFORT`, deliberately weak for
small cases, and holds the default simulated user and judge. Before anything is
captured, the command names every missing credential: Claude's
`CLAUDE_CODE_OAUTH_TOKEN` for the simulated user and judges (and a Claude agent
under test), and Codex's `auth.json` for a Codex one, each checked for presence
only (`doctor.credential_problem`). Pi runs require an explicit `--model` on
`baseline` and accept custom/local endpoints via `models.json` or provider
environment variables; `baseline` and `bench` do not block Pi on missing files,
and `doctor` reports `visible` only when `models.json` exists (`auth.json` is
not copied into isolated Pi runs). A second `baseline` after a finished one starts
a new run; an unfinished one resumes.
`bench create --budget-from-baseline` records each case's newest passed baseline and, at `bench run`,
derives that case's budget (`RunOptions.budgets`, ceil(used x 1.5) + 5 per figure, clamped to the field
maxima) from it; cases without a baseline keep the default budget. It is refused with follow-ups off, since
a baseline always runs with follow-ups. The simulated user
recipe is frozen with a fixed 100-call ceiling so the reply budget never changes the
bench ID; that is what lets a baseline and its benchmark share identities and lets
the report show the baseline as a baseline row (`baseline (n=1)`, with its larger budget).

## Reviewing and replaying

The review lanes (Conversation, Behind the scenes, Gaps) are derived from the
journal by one pure builder shared by the viewer and `dryheave transcript`; nothing
extra is journaled for display. `replay` re-sends only stored simulated user and done-check judge
requests, takes no run lock, writes only to its own output directory (plus the shared native lock file) and refuses
before sending when a stored request is missing. It exists to test wording changes
(`--voice`, a revised `pass_if`) against recorded baselines instead of paying for
new runs.

## Workspace git and the store marker

Authored files are plain visible files in a git repository at the workspace root;
`.dryheave/` is ignored state. Checkpoint commits stage only the paths a command
wrote, through a temporary index seeded from HEAD, and touch the user's real index
only after the commit lands, so a failure never disturbs staging. HEAD is updated
compare-and-swap against the HEAD the index was seeded from, so a concurrent commit
fails the checkpoint rather than being reverted. `case freeze`
points the alias named after the case folder at the new case ID; aliases are
mutable pointers and runs record IDs, so history is unaffected. The store carries
`format.json` (format 3) and refuses non-empty stores without it ([storage](storage.md#store-format-marker)).
