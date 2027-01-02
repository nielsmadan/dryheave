---
name: dryheave-run-baseline
description: Run a frozen Dryheave case once on a cheap model sized to the case, show the user what the simulated user said ("is this you?"), fix the case or voice and run again until the case holds up. Use right after a case is frozen, when the user asks to baseline or try out a case, or before a bench that should take its budgets from a baseline.
---

# Run a baseline

A baseline run is one run of a frozen case on a model sized to the case: one variant named
`baseline`, one repetition, follow-ups on, the default budget. It shows, before a bench spends on
the case, whether its criteria are right, whether the done-check judge reads them as intended,
whether the simulated user sounds like the user, and which edge cases the case is missing. A
passed baseline also gives a bench its budgets (`--budget-from-baseline`) and its baseline row.

Work in an initialized workspace. Add `--json` for structured output. The run spends money on the
agent under test, the simulated user and the judge: say so before starting.

## Instructions

1. Know the case: `dryheave case show NAME --json` reads the frozen case. `baseline` refuses a
   `cases/NAME` folder edited since its freeze: finish it with the `dryheave-create-case` skill
   first.
2. Use the agent you are running in as the agent under test: `--agent claude` in Claude Code,
   `--agent codex` in Codex, or `--agent pi --model MODEL[@EFFORT]` in Pi. `dryheave doctor --json` shows whether each agent is installed and its
   credential visible; the simulated user and judges are Claude and need `CLAUDE_CODE_OAUTH_TOKEN`.
   Never read a credential's value.
3. Settle the roles with the user. The simulated user defaults to `claude-sonnet-4-6@low` and the
   judge to `claude-sonnet-4-6@medium`. A bench can use the baseline only with the same simulated
   user, the same done-check judge and follow-ups on, so pick what the bench will use and note it.
4. Optionally check the launch first without any model call:
   `dryheave baseline NAME --agent AGENT --check-only --json`.
5. Run it: `dryheave baseline NAME --agent AGENT --json` (add `--simulated-user MODEL[@EFFORT]`
   and `--judge MODEL[@EFFORT]` when not the defaults). It sizes the case as small, medium or large
   and prints one reason line per signal: the source session's user messages and active minutes
   are the main signals, then the solution patch size, the must criteria and the phases. It
   suggests that tier's model for your agent from a table in the package; show the user the tier
   and reasons. When they want another model, run with `--model MODEL[@EFFORT]`. It checks every
   credential first and names what is missing before launching anything. Running the command
   again starts another run; an interrupted one resumes. Keep `data.run_id` as RUN_ID.
6. Read the result: `data.results.baseline.attempts[]` has `outcome` (`pass`, `fail`,
   `indeterminate`), `outcome_reason`, `unaided_score`, `nudge_rounds`, `right_first_time` and
   `stop_reason`. The transcript and reports print the words instead of these codes:
   `indeterminate` is "no verdict", `unmet` is "not met", `disputed` is "conflicting",
   `all_met` is "all met", `budget_exhausted` is "budget exhausted", `phase_unreached` is
   "phase not reached", `simulated_user_failed` is "simulated user failed" and `grading_error`
   is "grading error".
7. Read what happened: `dryheave transcript RUN_ID`. It prints three lanes: the conversation the
   agent saw, what happened behind the scenes (the simulated user's decisions, done checks and
   nudges, with call IDs `c-...` and `j-...`), and the gaps left at the end.
8. **Show the user the simulated user's messages**, verbatim, and ask: "Is this you?" Ask what
   they would have said differently. Then check with them, criterion by criterion, that each
   verdict matches what the transcript shows, and read the gaps list together: anything there
   the user would have caught is a missing criterion.
9. Iterate. Fix the smallest thing that explains what went wrong:
   - **The wording is off.** Change the voice with the `dryheave-create-voice` skill and save it
     under a new name, then try it on the stored calls without a new run:
     `dryheave replay RUN_ID --attempt ATTEMPT_ID --all-simulated-user --voice NEW_VOICE`
     (`--call c-ID` replays one call). Old and new replies show side by side; replays go to
     `replays/` and are never committed. To adopt it, set `voice` in `case.toml` to the new name, then check, red/green and
     freeze again (the create-case skill, steps 3 to 6); red/green spends a judge call on both
     sides.
   - **The done-check judge misjudged a criterion.** Tighten its `pass_if`, then check, red/green
     and freeze the case again (the create-case skill, steps 3 to 6), and re-send that done check:
     `dryheave replay RUN_ID --attempt ATTEMPT_ID --call j-ID --case NAME`. When the final verdicts
     were wrong too, re-grade: `dryheave grade RUN_ID --regrade --case NAME`.
   - **A criterion is wrong, missing or in the wrong phase.** Edit `case.toml`, then check,
     red/green and freeze again. Edge cases the run exposed become nice-to-haves unless the user
     says the work would be refused without them.
   Any change to the case makes a new case ID, so a bench needs a fresh baseline on it: replay and
   re-grade only tell you whether that is worth running. Run the baseline again after a change.
10. Decide what the result means:
    - **Passed too easily**: every must was met at the first done check (`right_first_time` is
      `passed`). One easy pass can be luck, and a case nobody needs to steer tests little: offer
      another run before relying on it.
    - **Passed with nudges**: the case works as intended. This is the baseline a bench uses.
    - **Failed for lack of capability**: the simulated user nudged the right thing and the agent
      still could not do it. That says nothing about the case: offer the next tier's model with
      `--model` (Claude: `claude-haiku-5-5@low`, then `claude-sonnet-5-5@low`, then
      `claude-sonnet-5-5@high`; Codex: `gpt-5.6-luna@low`, `gpt-5.6-terra@low`,
      `gpt-5.6-terra@high`).
    - **Failed because a criterion or its wording was wrong**, or `indeterminate` (`disputed`,
      `unclear`, `phase_unreached`, `grading_error`): fix the case (step 9) and run again.
    - **`indeterminate` with `simulated_user_failed`**: the simulated user failed (not the
      agent); repeat the baseline run instead of changing the case or counting it as a failure.
    Only a passed baseline counts; `bench run` refuses a bench that names one that did not pass.
11. The user may skip the baseline. It is strongly recommended, so say what is lost before they
    decide: the case stays untested, every bench uses the default budgets for it (60 turns, 40
    simulated user replies, 20 done checks), `--budget-from-baseline` cannot derive its budget, and
    there is no baseline row to compare against. `bench create` then records
    `"baseline": "skipped"` for the case, and every report says "No baseline: case untested,
    default budgets."
12. Next: the `dryheave-create-bench` skill (`/dryheave-create-bench` in Claude Code,
    `$dryheave-create-bench` in Codex) to compare models, effort or agents on the case.

## Checkpoints

The baseline reports `git_commit`, `commit_paths` and the commit `message` for the report files it
writes. In `ask`, offer to commit exactly those paths with that message; in `auto`, report
`commit.state`; in `off`, say nothing. `replays/` is scratch and never committed.

## Examples

A small case runs on `claude-haiku-5-5@low`. The transcript shows the simulated user writing
"Could you please make sure the rows stay aligned?" where the user writes "rows are jumping
around when I hide the folder". The user says that is not them: revise the voice, save it as
`me-2`, replay with `--all-simulated-user --voice me-2`, adopt it, check, red/green, freeze and run again.

A medium case fails with `unmet`: the transcript shows two nudges for the branch line and the
agent never finding the view. The criterion is right, so offer `--model claude-sonnet-5-5@high`.

## Troubleshooting

- `Missing credentials; nothing was launched.`: the message lists each one. Ask the user to make
  it visible to this process; never look for it yourself.
- `baseline` outside a workspace is refused: it needs the workspace's runtime folder.
- A Haiku model before 5.5 with an effort is refused: drop the `@EFFORT`.
- `baseline` refuses with "cases/NAME changed since it was frozen": check, red/green and freeze
  the case again (the `dryheave-create-case` skill), then run the baseline.
- `bench run` refuses the baseline: it did not pass, is for an older version of the case, or
  used another simulated user or done-check judge. Run the baseline again with the bench's settings.
