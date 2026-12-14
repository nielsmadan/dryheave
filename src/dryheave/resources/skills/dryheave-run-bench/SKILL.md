---
name: dryheave-run-bench
description: Run a saved Dryheave bench - show the user the plan, wait for their go, run dryheave bench run NAME, finish grading if it stopped, and end with dryheave view RUN --open. Use when the user asks to run, resume or re-run a bench, or to grade a run again.
---

# Run a bench

`dryheave bench run NAME` reads `benches/NAME.json`, checks that every case is frozen and every
named baseline matches and passed, freezes the bench, runs the launch check, then runs every
attempt, grades it and writes the report to `reports/NAME-DATE-ID6.json` and `.html`. It spends
money on every attempt. The user can also run it in their own terminal; this skill is for when
they want you to.

Work in an initialized workspace. Add `--json` for structured output; progress lines go to stderr.

## Instructions

1. Read `benches/NAME.json` and show the user the plan in a few lines:
   - the cases, each with its baseline run ID or `skipped`;
   - the variants (agent, model, effort, removed MCP servers);
   - repetitions, and attempts = cases x variants x repetitions;
   - the simulated user, judge and done-check judge, whether follow-ups run, and the budget
     (from the baselines, or the figures);
   - for a skipped baseline, that the case is untested, runs on default budgets and every report
     will say "No baseline: case untested, default budgets."
   If the bench does not exist, use the `dryheave-create-bench` skill first.
2. Check it without spending: `dryheave bench run NAME --check-only --json`. It refuses a case
   folder edited since its freeze ("freeze CASE first"), a baseline that did not pass, is for an
   older version of the case or used another simulated user or done-check judge, and a variant
   whose agent, credential or tui-test is missing. Fix what it names (see Troubleshooting) and
   check again.
3. **Wait for the user's go.** Say plainly that the run calls models for every attempt and may take
   a long time. Do not start without an explicit yes.
4. Run it: `dryheave bench run NAME --json`. With budgets from the baselines it prints each case's
   budget before starting. Let it finish; do not interrupt it or send input to the agents yourself.
   - Running the same command again resumes an unfinished run of this bench.
   - When the last run already finished, it reports that run instead of spending again; pass
     `--new-run` only when the user wants another run.
   - When an unfinished run used an earlier version of the bench, it refuses and prints what
     changed; `--new-run` starts fresh after the user agrees.
5. Keep `data.run_id` as RUN_ID. When some attempts stopped without a grading (the output or
   `dryheave report RUN_ID --json` shows them pending; in a workspace `report` also writes
   `reports/` files and reports `git_commit`, committed as in step 7), finish grading with `dryheave grade RUN_ID --json`;
   it can be repeated after an interruption and keeps finished gradings. After a case's `pass_if` or
   verifier was fixed and frozen again, re-grade the stored attempts against it without new
   agent runs: `dryheave grade RUN_ID --regrade --case NAME --json` (same repository and opening
   prompt); `--regrade` alone re-grades against the original case.
6. Summarize in a few lines from `data.results`: per variant, the attempts with their `outcome`,
   `unaided_score` and `nudge_rounds`; each baseline row (`baseline (n=1)`) for comparison; and
   anything not counted with its reason. Give `n` beside every number; one attempt per variant
   shows an anecdote, not a difference.
7. Commit the report. `bench run` reports `git_commit`, `commit_paths` and the commit `message`.
   In `ask`, offer to commit exactly those paths with that message (`git add -- PATH` then
   `git commit -m "MESSAGE" -- PATH`); in `auto`, report `commit.state`; in `off`, say nothing.
8. End with the viewer, which shows every variant, attempt and transcript:
   `dryheave view RUN_ID --open`. For explanations, comparisons with other runs or sharing, offer
   the `dryheave-explain-results` skill (`/dryheave-explain-results` in Claude Code,
   `$dryheave-explain-results` in Codex).

## Examples

"Run the effort bench": show two cases (one baseline, one skipped), two variants, three
repetitions, twelve attempts, budgets from the baseline for the first case and the defaults for the
second. `--check-only` passes; after the user's yes, run it, summarize "high passed 3 of 3 with a
mean unaided score of 0.83, low passed 2 of 3 at 0.58; n=3 each", commit the report and open the
viewer.

## Troubleshooting

- "freeze CASE first": the case folder changed since its freeze. Freeze it with the
  `dryheave-create-case` skill (check, red/green, approval, freeze), run its baseline again, then
  recreate the bench with `bench create` and `--replace` so it names the new baseline.
- A baseline is refused: run the baseline again with the bench's simulated user and
  done-check judge (the `dryheave-run-baseline` skill), then recreate the bench.
- `--budget-from-baseline` is refused when no case has a baseline: run a baseline for at least
  one case, or recreate the bench without it.
- The launch check names a missing credential, agent or tui-test: `dryheave doctor --json` shows
  each; ask the user to fix it. Never read credentials yourself.
- `grade` refuses while a regrade is unfinished: run the same regrade command again to finish it.
- An attempt is not counted after a cheat-check finding: it stays as evidence; the
  `dryheave-explain-results` skill covers reviewing it.
