---
name: dryheave-results
description: Grade, report and compare saved Dryheave runs with retained cheat-check evidence and role spending. Use when asked to analyze benchmark results, compare a model or skill change, resume grading, or export a portable benchmark report.
---

# Analyze retained benchmark results

## Instructions

0. A benchmark from `dryheave-case` is `dryheave bench NAME --variant NAME=MODEL ... --judge MODEL --budget-from-baseline BASELINE_RUN`,
   which runs, grades and writes `reports/RUN_ID.json` and `.html` in a workspace.
   Its `data.results` summarizes each variant's attempts, and the passed baseline
   appears as a baseline row labelled `baseline (n=1)` with its larger budget; it
   shows the unaided score a weak model reached and is not a benchmark repetition.
   It is shown only when the baseline's case, simulated user, scoring and follow-up setting match.
   Read a single attempt with `dryheave transcript RUN_ID --attempt ATTEMPT_ID`
   (the conversation the agent saw, what happened behind the scenes, the gaps left),
   or the Review card in the viewer's Attempt detail. In `ask` mode offer to commit
   the reported `commit_paths` of `bench`/`report` with `bench: RUN_ID` or
   `report: RUN_ID`; in `auto` report `commit.state`; in `off` say nothing.
1. Inspect saved inputs with `dryheave --store STORE advanced bench-spec show BENCH_ID --json`.
   Frozen case/profile/simulated user/scoring IDs determine the comparison. An alias
   move cannot change historical runs. Repetitions require fresh workspaces.
2. For an authorized new trial, run
   `dryheave --store STORE run BENCH_ID --mode native --tui-test TUI_TEST_PATH --runtime-root SHORT_ROOT --json`.
   Inspect `doctor` and profile preflight first; native agent calls can spend money.
   Explicit `--mode offline-fixture` requires saved synthetic fixture turns and
   never measures a real model. Keep execution modes separate.
3. Inspect `run --status RUN_ID --json`; use `run --resume RUN_ID --json` to
   reconcile retained progress. `--retry TRIAL_ID` creates a new retained attempt
   and may spend again. Never resend ambiguous native input manually.
4. Run `dryheave --store STORE grade RUN_ID --json`, then `report RUN_ID --json`.
   `data.attempts[].result` carries grading evidence; missing results remain
   pending. Read `data.groups` for scheduled/attempt/completed/scored/counted
   counts, exclusions, duration/token (including cache read/write) distributions,
   `known_spend_by_currency`, `cost_by_role`, `unknown_cost_records` and
   `partial_cost_attempts`. Role records retain agent, simulated user and judge
   costs independently, including failures and retries, each with the price
   table version/date it used.
   Explain the criterion-based results this way:
   - Outcome (`result.outcome`, with `outcome_reason`): `pass` means every
     must criterion was met at the end (an unmet nice-to-have never fails). `fail`
     means a must criterion was unmet (`unmet`), or the agent ran out of turns or simulated user replies
     (`budget_exhausted`), or it stopped on the agent's side with later phases
     unreached. `indeterminate` means the result is not safe to call: a must criterion
     was `disputed` (the done-check judge and final judge disagreed on an unchanged
     snapshot) or `unclear`, a phase was never reached for a harness-side reason
     (`phase_unreached`), or grading failed (`grading_error`).
   - Unaided score (`unaided_score`, 0 to 1): the mean credit over the must
     criteria the user does not volunteer, in the phases the run reached. A criterion
     is `unprompted` (met, never nudged or mentioned) for 1.0, `mentioned` for 0.75
     (the simulated user voiced it in an ordinary reply before any nudge), `nudged` for
     0.25 (met only after a nudge named it, however many, even one the agent's
     terminal never accepted) and `missed` for 0. `unreached` criteria are left out
     and reported separately. It is null when nothing was scored or a scored
     criterion lacks a met/unmet verdict.
   - Criterion split: `groups[].facts` tallies per criterion the verdicts (`met`,
     `unmet`, `unclear`, `disputed`), the credits (`unprompted`, `mentioned`,
     `nudged`, `missed`, `unreached`), how often it was nudged, whether it was already right first time and
     found it met, and regressions (met, then unmet after the files changed).
     `nudge_rounds_by_phase` counts nudge rounds and nudged criteria per phase. `user_replies`
     counts the simulated user's ordinary replies.
   - `groups[].criteria` and `groups[].metrics` summarize non-gating quality rubrics and metrics
     commands per case; they never change the outcome. Three default rubrics
     (`code-quality`, `codebase-consistency`, `test-quality`) grade every case with
     a judge unless a case overrode or disabled one; `rubric_set` on each grading
     records the default version used. `result.other_problems` lists problems the judge
     saw that no fact covers: candidates for new facts.
   Do not call a run better because its unaided score is higher on one attempt;
   report `n`, outcomes and attrition beside it.
5. Compare `compare BEFORE_RUN AFTER_RUN --json`, or compare two variants within
   one run using `compare RUN_ID RUN_ID --before-variant base --after-variant changed --json`.
   Read `paired_count`, `excluded_before/after`, `pairs` and both metric lists.
   Require matching case/criteria/simulated user/scoring/repetition/seed/mode identities.
   Present counted performance beside attrition and spending across every attempt.
6. To re-grade existing captures without relaunching agents — after a rubric,
   check or metrics-script change — run
   `dryheave --store STORE grade RUN_ID --regrade --json`, or
   `--regrade --case REPLACEMENT_CASE_ID --json` to grade against a
   replacement case that shares the original's `[source] repository` and
   `[start] opening_prompt`. Each regraded attempt gets a new grading chained to
   its prior one via `previous_id`; `graded_case_id` is set only when a
   replacement case was used. An interrupted regrade resumes by re-running the
   same command; plain `grade` refuses while a regrade is unfinished.
7. Serve the results interactively with `dryheave --store STORE view RUN_ID --open`
   (Results tab for cost/tokens/turns/outcome/unaided score/fact split/criteria/metrics
   per variant, Case tab for the frozen case, attempt detail for judge reasoning),
   or write one shareable file with
   `dryheave --store STORE report RUN_ID --html report.html`. Add
   `--include-sensitive grading-evidence` to include judge rationale in the
   file, and `--force` to overwrite an existing path.
8. Export with `export RUN_ID --output results.tar --json`; import with
   `dryheave --store NEW_STORE import results.tar --json`, then inspect
   `report PORTABLE_ROOT_ID --json` using `data.roots[0]` from import. Default
   exports omit raw captures, source transcripts and grading evidence. Select
   `--include-sensitive captures`, `grading-evidence` or `source-sessions`
   only when those exact bytes are authorized for sharing.

Cheat-check exclusions remain evidence. A reviewed suspected finding can use
`cheat-review RUN_ID --attempt ATTEMPT_ID --finding FINDING_ID --decision dismiss --reviewer NAME --reason TEXT`;
review never repairs corrupted inputs. Missing native telemetry is partial coverage,
not evidence of no access or zero spending. Saved price rates are estimates for
their declared version/date/currency, not current market quotes. Small samples
establish no significance.

## Examples

For “did my new review skill help?”, capture the changed skill bytes as a derived
profile, hold all other inputs fixed, run repeated paired trials, and grade.
Report the paired sample count and quality changes, excluded/unstarted trials,
duration spread and each role's known spend plus unknown coverage. A synthetic
offline example demonstrates this workflow but supports no claim about model quality.

## Troubleshooting

- `grade` is interrupted: repeat grading on the same run. It preserves
  finished IDs and marks ambiguous external calls as errors without relaunching them.
- No counted pairs: inspect exclusion reasons and input compatibility; do not
  combine differing cases/scoring or dismiss tampering without evidence.
- Unknown/partial cost: retain nulls and observed subtotals. Do not substitute
  current web prices or count cached input twice.
- `grade` or a regrade with a different `--case` refuses while a regrade pass
  is unfinished: finish or resume that regrade first rather than starting a
  second grading pass on the same attempts.
- A regrade with `--case` rejects a replacement whose repository or
  opening prompt differs from the original: pick a case that shares both,
  or regrade without `--case` to keep the original case.
