---
name: dryheave-case
description: Curate Dryheave cases as phased facts, run their red/green check, freeze them, baseline them on a weak model, review and iterate for the benchmark. Use when asked to prepare a benchmark case, turn an imported session into a reusable task, baseline or review a case, or freeze an agent configuration for comparison.
---

# Prepare, baseline and freeze a case

A case is a task plus the requirements the user knew they wanted. Requirements are
`[[phase.criterion]]` entries grouped into ordered `[[phase]]` tables. A run measures how much of the problem
the agent solves on its own against how much the simulated user has to point out.
The process is: draft facts, red/green check, freeze, baseline, review, iterate, benchmark.
Work in an initialized workspace; commands find the store themselves.

## Instructions

1. Draft: `dryheave case draft SESSION_ID --repo SOURCE_REPO --commit FULL_SHA --start EVENT_ID --end EVENT_ID --name NAME --voice VOICE --json`
   writes the case folder `cases/NAME/` with `case.toml` and `source.json` (omit
   `--name` for `case-<session>`; outside a workspace `--out FOLDER` is required;
   `--voice` may be omitted when the workspace has one voice). Take EVENT_ID from the `dryheave-collect`
   hand-off or `dryheave collect show SESSION_ID --json` (`data.session.events`);
   for a session in a selection, `dryheave collect evidence SELECTION --session SESSION_ID --kind user --json`
   also lists them. Supply the verified full starting SHA
   explicitly. Use `--initial-patch PATH` only for verified initial uncommitted work.
   Source repositories remain read-only. Offer the checkpoint (see Checkpoints).
2. Review title, `initial_prompt`, event range and `evidence`. Set
   `intent_confirmed` and `facts_reviewed` only after review. Resolve each
   `unresolved_issues` entry before clearing it. Keep solutions, future messages,
   hidden tests and solution patches out of agent-visible content.
3. Voice: resolve the simulated user's voice by name with `dryheave voice inspect NAME --json`
   (curate one with `dryheave-voice-profile` first) and pass that name as `--voice`;
   `case.toml`'s `voice` holds it.
4. Declare `phases`: an ordered list of names, earliest first (for example
   `["reproduce", "fix", "polish"]`). The runner works on the earliest phase that
   still has an unmet requirement, so order them by what the user would insist on
   first. Every phase needs at least one `requirement` fact.
5. Write each `[[phase.criterion]]` in `case.toml`. Each criterion has:
   - `id` and `must`: `must = true` gates pass/fail and the unaided score;
     a nice-to-have (`must = false`) is graded and nudged but never gates. Background
     the simulated user may share goes in `[user] background` and is never graded.
   - `user_knows`: what the user knows, in plain prose (required for `must`). The
     simulated user sees it and voices it in its own words.
   - `pass_if`: the precise pass condition, for the done-check judge and final judge only. Write
     what a person using the result would observe, never a file, type or symbol
     the agent has not mentioned. The simulated user and the agent never see it.
   - `verifier`, instead of `pass_if`: a hidden script whose result decides the
     criterion (step 6).
   - `user_volunteers = true` lets the simulated user share it unasked (not scored for
     unaided score).
   - A quote in `source.json` under its id, or the id in `written_by_hand`.
   A criterion needs exactly one of `pass_if` or `verifier`. A criterion is one
   observable thing; split one that bundles several outcomes.
6. A verifier has `command` (its `argv` must contain the exact element
   `{verifier}/ENTRYPOINT`), `entrypoint`, `expected_stdout`, preferably a distinct
   `expected_failure_stdout`, and optional `suite_id`. Map
   `hidden_files["check.py"]` to the script's path relative to the draft (keep it
   inside `cases/NAME/`). Emit success only after all assertions pass; catch only
   expected assertion failures, print the failure marker there and exit 1 (a failure
   marker with exit code 0 is an error, not a failure). Keep imports and setup
   outside that wrapper. During the red/green check, a missing runtime, syntax/import
   errors or absent markers mean the verifier is broken; once red/green checked, a
   verifier that crashes on the agent's tree counts the fact as unmet. Put the
   known-good solution in `solution_patch` (a path relative to the draft) for
   red/green check.
7. Look through the session for the author's follow-ups after the agent's work:
   skill invocations such as `/code-review` or `/qa`, docs requests, re-reviews, and
   how they answered a skill's dialogs. Encode them in order as `[[phase.follow_up]]`
   entries under the phase whose must criteria have to be met before each is sent:
   `prompt` and optional `if_asked` (how the simulated user answers a dialog it
   triggers); ids are `<phase>-follow-up-<n>`. Claude receives the
   prompt verbatim; a Codex variant receives `/name args` as `$name args` and needs
   `skills/name/SKILL.md` in its live Codex config. Write skill steps as `/name`
   for every agent; a prompt starting with `$` or `!` is refused. At every done
   point the done-check judges every criterion of the reached phases. Ask the author when a follow-up's intent is unclear rather than
   guessing one.
8. Optional non-gating quality: `criteria` (`criterion_id`, `kind: "judge"`,
   `rubric`) score quality without deciding the outcome. Three default rubrics
   (`code-quality`, `codebase-consistency`, `test-quality`) grade every case once it
   has a judge; override one by reusing its `criterion_id` or drop it via
   `disabled_rubrics`. Add `metrics` entries (`metrics_id`, substantive
   `description`, `entrypoint` mapped in `hidden_files`, `command.argv` containing
   `{verifier}/ENTRYPOINT`) to count things a script can count. The script runs in a
   copy of the final files with `DRYHEAVE_STARTING_DIR` and `DRYHEAVE_METRICS_OUTPUT`
   in its environment and writes `{"metrics": [{"metric_id": "tests_passed",
   "label": "Tests passed", "value": 12, "unit": "tests", "better": "higher"}]}` to
   that file (at most 64 entries). A failing script is recorded as a metrics error.
9. Validate and run the red/green check before any agent spend:
   `dryheave case validate cases/NAME --json`, then ask which judge model to use and
   run `dryheave case red-green cases/NAME --judge MODEL[@EFFORT] --json`. `--judge`
   is required when any checked criterion has no verifier; a case whose checked
   criteria all have verifiers needs none. The check grades every phase criterion,
   and every after-the-run criterion with `pass_if` or a verifier, on the starting
   snapshot (red: it must be unmet) and with `solution.patch` applied (green: it
   must be met); rubric files are not checked. `data.flagged` lists criteria met on
   red or unmet on green; `data.red_green.status` is `passed` only when every
   criterion behaves, `failed` when any is flagged, and `unavailable` when a
   criterion got no verdict on a side with nothing flagged: read
   `criteria[].{red,green}_execution.error` for a verifier (often a failure marker
   printed with exit code 0; see step 6), `criteria[].{red,green}_judgment` for a
   judged criterion, and add `solution.patch` when the green side is missing.
   `data.next` names those criteria. Inspect
   `dryheave case red-green --show RED_GREEN_ID --json` and `--evidence PATH` from its
   `evidence_files` list. Offer the checkpoint. Fix flagged or unavailable criteria (tighten
   the `pass_if` or verifier) and check again. Verifier copies do not run
   `start.setup`: required tools and declared environment references must already
   be available.
10. Freeze: `dryheave case freeze cases/NAME --json`. Freeze refuses a case without
    a red/green check, and one changed since its check ("run case red-green NAME
    again"). Freezing the folder `cases/NAME/` also points the alias `NAME` at the
    new case ID (replacing an earlier target) and reports it as `data.alias`; the
    commands take `NAME`. If freeze fails with `Froze case CASE_ID, but the alias ...
    was not set`, the case is frozen but the alias is not. When it says `NAME`
    already points at another kind of object (a profile or bench alias), rename
    the case folder or move that alias first, as the message says; never `--replace`
    it. Only when the alias write itself failed (an I/O error), run the
    `dryheave store alias set NAME CASE_ID --replace` command it names. Offer the
    checkpoint (in `auto` mode usually `nothing_to_commit`, since the check already
    committed the folder).
11. Baseline. Ask the user which model to baseline on. Suggest Claude Haiku 4.5 with no
    effort, because a weak model leaves the simulated user real work to do and shows
    whether the facts and wording hold up. For a hard case suggest a stronger one
    such as Sonnet at low effort: Haiku may fail for lack of capability, which says
    nothing about the case. A baseline is a normal bench run with one variant named
    `baseline` and one repetition, using the generous default budget:
    `dryheave bench NAME --variant baseline=claude-haiku-4-5 --judge JUDGE_MODEL --simulated-user SIMULATED_USER_MODEL --repetitions 1 --json`
    (for Sonnet, `--variant baseline=claude-sonnet-4-6@low`). Remember the `--judge`,
    `--simulated-user`, `--done-check-judge` and `--no-follow-ups` settings you chose: the benchmark
    must use the same ones. This spends
    money and needs the credential bench reports as missing; tell the user before
    running. Save `data.run_id` as BASELINE_RUN. Offer the checkpoint for `bench`.
12. Review the baseline. Read `data.results.baseline.attempts[]` for `outcome`,
    `outcome_reason`, `unaided_score`, `nudge_rounds` and `stop_reason`, and the
    per-fact `facts` tallies. Then read `dryheave transcript BASELINE_RUN` (three lanes:
    the conversation the agent saw, what happened behind the scenes, and the gaps
    left at the end) or `dryheave view BASELINE_RUN --open` and the Review card in
    Attempt detail. Check that the simulated user's wording sounds like the user, that
    each fact's verdict matches what you can see in the transcript, and that the
    gaps list holds nothing a missing fact should cover.
13. Iterate without paying for a whole new baseline where a replay is enough:
    - Voice wording is off: edit the voice, create it under a new name, then
      `dryheave replay BASELINE_RUN --attempt ATTEMPT_ID --all-simulated-user --voice NEW_NAME`
      shows the old reply beside the new one. `--call c-ID` replays one call. To
      adopt the new voice, set the draft's `voice` to NEW_NAME
      (`dryheave voice inspect NEW_NAME --json` shows its `id`), then red/green check, freeze and baseline
      again.
    - A fact is wrong, missing or mis-phased: edit the draft, validate, red/green check,
      freeze (which moves the alias), then baseline again.
    - The done-check judge misjudged a fact: fix that fact's `check`, red/green check and freeze
      the new case, then `dryheave replay BASELINE_RUN --attempt ATTEMPT_ID --call j-ID --case NEW_CASE_ID`
      re-sends that done check with the new check. Re-grade the final verdicts with
      `dryheave grade BASELINE_RUN --regrade --case NEW_CASE_ID` when the final grading had it
      wrong.
    Any change to the case makes a new case ID, so the benchmark then needs a fresh
    baseline on the new case (step 11); replay and re-grade only tell you whether that
    is worth doing.
    Replay output goes to `replays/<id>` and is never committed.
14. A baseline that did not pass (`outcome` `fail` or `indeterminate`): say which, with
    its `outcome_reason`, and offer two ways forward. Iterate on the case (step 13)
    when the review shows a wrong fact, check or voice; or run the baseline again on a stronger
    model when the facts look right and the agent simply could not do the task.
    `--budget-from-baseline` accepts only a passed baseline.
15. Freeze: the case that passed the baseline is the one to benchmark; do not edit it
    afterwards (a different case, simulated user, judge, done-check judge or follow-up setting no
    longer matches the baseline). Benchmark with the baseline as the budget source and baseline:
    `dryheave bench NAME --variant base=MODEL --variant changed=MODEL --judge JUDGE_MODEL --simulated-user SIMULATED_USER_MODEL --budget-from-baseline BASELINE_RUN --json`.
    It derives ceil(used x 1.5) + 5 turns, simulated user replies and done checks from the
    baseline, prints the budget before starting, and shows the baseline in the summary as a
    baseline row. Do not pass `--max-turns`, `--max-user-replies` or
    `--max-done-checks` with it. Continue with `dryheave-results`.
16. For profiles, copy the public examples with `dryheave example write --target FRESH_DIRECTORY`
    and follow its `real-workflow.md` to select actual config, instructions and skill
    resources explicitly, then `profile capture NAME --spec capture.json --json`. Derive
    one actual behavior change; the `workflow` field alone is only a label.

## Checkpoints

Commands that write authored files (`voice create`, `case draft`, `case freeze`,
`case red-green`, `problem freeze`, `bench`, `report`) print `git_commit`
(`ask`, `auto` or `off`) and `commit_paths`. Act on `git_commit`:

- `ask`: offer to commit exactly the listed `commit_paths` with the message the CLI
  uses in `auto` mode: `voice: create NAME`, `case: draft NAME`, `case: freeze NAME`,
  `case: red-green NAME`, `bench: RUN_ID` or `report: RUN_ID`. On a yes, run
  `git commit -m "MESSAGE" -- PATH PATH ...` (stage new files first with
  `git add -- PATH ...`). Never commit other paths or use `git add -A`.
- `auto`: the CLI already committed; report `commit.state` (`committed` with the
  `commit` hash, `nothing_to_commit`, or `failed` with its `error`; a failed commit
  leaves the command's work done).
- `off`: say nothing about commits.

`replays/` is scratch and is never committed.

## Examples

For “benchmark whether asking first helps”, curate a task with an unspecified
punctuation fact: a `requirement` fact with `disclosure: on_request` and a verifier
for punctuation and empty-name behavior, in one phase. Retain a solution patch for
red/green check. Baseline on Haiku, read the transcript to see whether the agent asked
before the simulated user had to volunteer it, then benchmark a baseline and a variant
whose instructions replace only the clarification policy.

For a task that adds a parser function and its tests, use two phases, `parse` and
`tests`. Make `error-path-handled` a `requirement` fact in `parse` with a `check`
("A malformed input returns an error result instead of raising") and
`tests-cover-error-path` a requirement in `tests`. Keep the default
`code-quality` and `test-quality` rubrics, override `codebase-consistency` with this
project's conventions, and add one metrics script reporting `tests_passed`.

## Troubleshooting

- Validation reports unresolved intent/facts/voice: review the actual evidence;
  do not clear flags merely to make validation pass.
- Validation rejects a phase without a requirement, a fact naming an undeclared
  phase, a context fact carrying a phase, check or verifier, a requirement without
  a check or verifier, or a follow-up out of phase order: fix the declaration.
- Snapshot rejects shallow history, alternates or unsupported entries: supply an
  independently prepared complete supported source; never repair the original
  repository as an implicit authoring step.
- `case red-green` refuses without `--judge`: some checked criterion has no verifier. Pass
  `--judge MODEL[@EFFORT]` rather than adding placeholder verifiers.
- `bench` refuses a case with judge-graded facts or rubrics when no `--judge` was
  given: pass `--judge MODEL[@EFFORT]`.
- `bench --budget-from-baseline` refuses a baseline that did not pass, has more than one
  attempt, or used a different case, simulated user, judge, done-check judge or follow-up setting: baseline
  again with the exact options the benchmark will use.
- Preflight reports ambient sources or auth/permission uncertainty: retain those
  fidelity limits. `--strict` refuses them; it cannot prove full host isolation.
- Credentials remain opaque runtime references; never capture auth bytes. Operator
  skills are disabled for agents by default; do not re-enable them accidentally.
