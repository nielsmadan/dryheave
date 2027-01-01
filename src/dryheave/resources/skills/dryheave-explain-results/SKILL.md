---
name: dryheave-explain-results
description: Optional - read, compare and share Dryheave results. Explains outcomes, unaided scores and per-criterion splits, compares runs or variants, walks through one attempt's transcript, reviews cheat-check findings, and exports or imports results. Use when the user asks how a run went, whether one variant did better, why an attempt passed or failed, or wants to share results.
---

# Explain results

Every finished bench run has a report in `reports/` and in the viewer (`dryheave view RUN_ID --open`).
This skill reads them for the user: what the numbers mean, what differs between variants or runs,
and what happened in one attempt. It never runs agents; nothing here spends money.

Work in an initialized workspace. Add `--json` for structured output. Reports read the run without
taking its lock, so they work while a run is still going.

## Instructions

1. Read the run: `dryheave report RUN_ID --json`. Several run IDs give one combined report. Each
   entry of `data.groups` is one variant: scheduled, `completed`, `scored` and `counted` attempts,
   `not_counted_reasons`, distributions of duration, turns and tokens (cache reads and writes
   included), `known_spend_by_currency`, `cost_by_role`, `unknown_cost_records` and
   `partial_cost_attempts`. Each case's passed baseline appears as a baseline row,
   `baseline (n=1)`, with its budget: what a cheap model reached, not a repetition.
2. Explain each attempt's outcome (`outcome`, with `outcome_reason`). Say them the way the
   reports do: `indeterminate` is "no verdict", `unmet` is "not met", `disputed` is
   "conflicting", `all_met` is "all met", `budget_exhausted` is "budget exhausted",
   `phase_unreached` is "phase not reached", `simulated_user_failed` is "simulated user failed"
   and `grading_error` is "grading error".
   - `pass`: every must criterion was met at the end. A nice-to-have not met never fails a run.
   - `fail`: a must criterion stayed not met (`unmet`) after the simulated user could push for it,
     or the turn or simulated user budget ran out (`budget_exhausted`).
   - `indeterminate`: not safe to call. A must criterion was `disputed` (the done-check judge and
     the final judge disagreed on unchanged files) or `unclear`, a phase was never reached for a
     harness reason (`phase_unreached`), the simulated user failed (`simulated_user_failed`;
     repeat the attempt rather than counting it against the agent), or grading failed
     (`grading_error`).
3. Explain the unaided score (`unaided_score`, 0 to 1): the mean credit over the must criteria the
   user does not volunteer, in the phases the run reached. Each criterion is `unprompted` (met
   without being mentioned or nudged, 1.0), `mentioned` (the simulated user brought it up in an
   ordinary reply before any nudge, 0.75), `nudged` (met only after a nudge named it, however many nudges and
   even one the agent's terminal never accepted, 0.25) or `missed` (0). `unreached` criteria are
   left out and reported separately. It is null when nothing was scored.
4. Explain the per-criterion rows of each group (`groups[].credit.criteria`): verdict counts (`met`, `unmet`, `unclear`,
   `disputed`), credit counts (`unprompted`, `mentioned`, `nudged`, `missed`, `unreached`), how
   often it was nudged, whether it was right first time (met at the first done check), and
   `regressions` (met, then not met after the files changed). `nudge_rounds_by_phase` counts nudge
   rounds per phase and `user_replies` the simulated user's ordinary replies. `groups[].criteria`
   and `groups[].metrics` hold after-the-run rubric scores and metric values: quality signals that
   never change the outcome. `other_problems` lists problems the judge saw that no criterion
   covers: candidates for new criteria in the case.
5. Look at one attempt when the user asks why: `dryheave transcript RUN_ID --attempt ATTEMPT_ID`
   prints the conversation the agent saw, what happened behind the scenes (simulated user
   decisions, done checks, nudges) and the gaps left at the end. The viewer's attempt detail shows
   the same lanes and the judge's reasoning.
6. Compare runs or variants:
   - two variants of one run: `dryheave compare RUN_ID RUN_ID --before-variant base --after-variant changed --json`;
   - two runs: `dryheave compare BEFORE_RUN AFTER_RUN --json`.
   Read `paired_count`, `excluded_before` and `excluded_after`, `pairs` and both metric lists.
   Pairs need the same case, criteria, simulated user, scoring, repetition, seed and mode. Report
   counted results beside attrition and spending across every attempt.
7. Say how much the numbers can carry. Never call a variant better on one attempt or a small
   difference; give `n`, outcomes and what was not counted beside every mean. Missing telemetry is
   partial coverage, not zero spend; saved prices are estimates for their stated version and date.
8. Cheat-check findings: an attempt the cheat check flagged is not counted but stays as evidence.
   When the user has looked at a suspected finding and decided, record it:
   `dryheave cheat-review RUN_ID --attempt ATTEMPT_ID --finding FINDING_ID --decision dismiss --reviewer NAME --reason "WHY"`
   (`--decision uphold` to confirm it). The user decides; never dismiss one on their behalf.
9. Share results:
   - one self-contained file: `dryheave report RUN_ID --html report.html` (`--force` overwrites;
     `--include-sensitive grading-evidence` adds judge reasoning, only when the user wants it shared);
   - a portable bundle for another machine: `dryheave export RUN_ID --output results.tar --json`.
     By default it leaves out raw saved files, source transcripts and grading evidence; add
     `--include-sensitive captures`, `grading-evidence` or `source-sessions` only for bytes the user
     agreed to share;
   - receiving one: `dryheave import results.tar --json`, then
     `dryheave report PORTABLE_REPORT_ID --json` with the ID from `data.roots`. `--alias-policy`
     (`error`, `skip`, `replace`) decides what happens to colliding aliases.
10. `report` in a workspace (with or without `--html`) writes the report files under `reports/`
    and reports `git_commit`, `commit_paths` and the commit `message`. In
    `ask`, offer to commit exactly those paths with that message; in `auto`, report
    `commit.state`; in `off`, say nothing.

## Examples

"Did high effort help?": `compare` the two variants of the run, then say "high passed 3 of 3 and low
2 of 3; unaided score 0.83 against 0.58; n=3 each, so this is a hint, not a result", name the
criterion low kept needing nudges on, and show that attempt's transcript if the user asks why.

"Why did this attempt fail?": the outcome reason is `unmet` on `branch-moves-up`; the transcript
shows two nudges and the agent changing the wrong view. Point at the moment in the transcript.

## Troubleshooting

- No counted pairs: read `not_counted_reasons` and check the runs used the same case and settings;
  never combine runs on different cases or scoring.
- Unknown or partial cost: keep the nulls and the observed subtotals; never fill in current prices
  or count cached input twice.
- Attempts still pending: the run did not finish grading; the `dryheave-run-bench` skill finishes
  it with `dryheave grade RUN_ID`.
- An import refuses an alias collision: rerun with the `--alias-policy` the user chooses.
