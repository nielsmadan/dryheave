# The v1 naming: one word per idea, and what fails a run

Status: accepted. Date: 2026-12-13.

Before 1.0 the same idea carried several names. A task fact was also a requirement,
a check and a criterion; a persona and a stand-in were both the thing that talked for
the user; "baseline" meant a starting commit, a calibration side and a pilot run;
"capture" meant a profile capture, an attempt record and the files kept from a
workspace. A reader of the CLI, a report or a skill had to know the history to know
which was meant. The rename gave every idea one plain word, in code, CLI, JSON, files,
docs, skills and the viewer, with no aliases and no migration: stores, workspaces and
bundles written by earlier builds are refused with a message naming the paths to remove
(store format 3).

Decisions:

- Each old term is replaced everywhere by the new one in the table below. Words that
  look similar but name something else stay: `AbortController`, `capture_output`,
  pytest `capsys`, `.github/workflows`, `experimental_*` config keys, `CheckExecution`,
  `launch_check`, `--check-only`, `checkpoint`, `checkout`, `inspect` as a generic verb,
  git commit subjects, "independent(ly)", the `dryheave.drivers` package, the `profile`
  object and its modules, the profile recipe's `workflow` comparison label, red/green's
  inner `checks/` folder, store references (`references=`, `EnvironmentReference`),
  the attempt record `capture` (`ObjectKind.CAPTURE`, `capture_id`, `advanced capture`)
  and `profile capture`.
- `tests/test_naming.py` fails on every old term in `src`, the skills, the viewer, the
  examples, `README.md`, `AGENTS.md` and `docs/` except `docs/decisions`, `docs/tests`
  and `docs/plans`. It matches word-boundary regexes on identifiers split at case and
  underscore boundaries, so `FactRow`, `fact_id` and "the fact" are all hits. Each
  exception is named in the test with its reason, removes only a matching fragment of a
  line, and is scoped to the files that need it where the word is live elsewhere.
- An agent fails only when it cannot do the task at all within a reasonable time (the
  budget). Nothing minor fails a run. Only a `must` criterion can fail a run, a `must`
  is something the user would refuse the work without, and every `must` has
  `user_knows`, so the simulated user can always push for it; failure means it was
  still unmet after that. Implementation detail and edge cases the user never stated
  are nice-to-have criteria, or are judged after the run.
- Metric scripts read the pre-task snapshot from `DRYHEAVE_STARTING_DIR` (it was
  `DRYHEAVE_BASELINE_DIR`). "Baseline" now means only a baseline run: one run of a
  case with a weak model, used to test the case and size its budgets.
- The report JSON key `facts` is now `credit` for a variant group (a `CreditSummary`
  whose per-criterion rows, `CreditRow`, are its `criteria`); the group's own
  `criteria` list holds the per-criterion pass and score summaries. The attempt-level
  `Grading.fact_account` is `criterion_account`, `PairChange.fact_changes` is
  `verdict_changes`, the `bench run` summary key `facts` is `verdicts`, and transcript
  `SceneEntry.facts`, `Gaps.facts` and `GapFact` are `criteria` and `GapCriterion`.
  Reports are produced from the store by this build, and format-2 stores are refused, so no
  released data carries the old key and no exception is needed.

Old to new:

| Old | New | Word the user sees |
|---|---|---|
| persona, `Persona`, `personas.py` | `Voice`, `ObjectKind.VOICE = "voice"`, `voices.py` | voice |
| stand-in, `stand_in`, `StandIn*`, `--stand-in*`, `--stand-in-replies` | `simulated_user`, `SimulatedUser*`, `ObjectKind.SIMULATED_USER = "simulated-user"`, `--simulated-user*`, `--max-user-replies` | simulated user |
| controller as the generic role runner (`controllers.py`, `controller_*.py`, `claude_controller.py`, `ControllerRecipe`, `ControllerResponse`, `controller_calls`, `controller-intent/-result`) | `role_calls.py`, `role_*.py`, `claude_role.py`, `RoleRecipe`, `RoleResponse`, `role_calls`, `role-intent/-result` | internal |
| `conversation_policy = "facts-only"` | `"user-knows-only"` | none |
| subject (the role under test); evidence visibility `"subject"` | `agent` (`agent_seconds`, `agent_tokens`, `fixture_agent.py`); visibility `"agent"`; `agent_under_test` where `agent` is already an `AgentKind` | agent under test |
| fact, `TaskFact`, `fact_id`, `fact_ids`, `FactKind` | `Criterion`, case `id`, `criterion_id`, `criterion_ids`, `must: bool` | criterion; must, nice-to-have, background |
| fact `text`, `check`, `disclosure="proactive"` | `user_knows`, `pass_if`, `user_volunteers = true` | none |
| `FactResult` and the old `CriterionResult` | one `CriterionResult` | none |
| `FactCredit` own / elicited / corrected / unmet / unreached | `unprompted` / `mentioned` / `nudged` / `missed` / `unreached` | same |
| `fact_metrics.py`, `FactAccount`, `FactProgress`, `FactGroup`, `FactRow`, `FactJudgment`, `fact-judge-*`, `fact-grade` | `criterion_metrics.py`, `CriterionAccount`, `CriterionProgress`, `CreditSummary`, `CreditRow`, `CriterionJudgment`, `criterion-judge-*`, `criterion-grade` | criterion |
| report key `facts`, `Grading.fact_account`, `PairChange.fact_changes`, `bench run` summary `facts`, transcript `SceneEntry.facts`, `Gaps.facts`, `GapFact` | `credit` (group, `CreditSummary` with `CreditRow` rows), `criterion_account`, `verdict_changes`, `verdicts`, `criteria`, `GapCriterion` | credit, criteria |
| workflow step, `PromptStep`, `case.workflow`, `step_id` | `FollowUp`, `phase.follow_up`, derived `follow_up_id` | follow-up |
| workflow mode, `RunOptions.workflow`, `workflow.py`, `WorkflowOutcome`, `WorkflowEvent`, `--no-workflow` | `RunOptions.follow_ups`, `feedback_loop.py`, `FeedbackOutcome`, `FeedbackEvent`, `--no-follow-ups` | follow-ups |
| inspection, `inspection.py`, `InspectionResult`, `max_inspections`, `inspections/` | done check, `done_checks.py`, `DoneCheckResult`, `max_done_checks`, `done-checks/` | done check |
| inspector role, `--inspector` | `done_check_judge`, `--done-check-judge` | done-check judge |
| raise, fix request, `RaisedFact`, `RaiseEvent`, `fix_requests`, `fix_rounds`, `corrections` | nudge, `NudgedCriterion`, `NudgeEvent`, `nudges`, `nudge_rounds`, `nudge_rounds_by_phase` | nudge |
| independence | `unaided_score` | unaided score |
| uncovered | `other_problems` | other problems |
| capture as saved workspace files (`WorkspaceCapture`, `CapturedFile`, `capture_models.py`, `final_capture.py`, `CapturePolicy`) | `SavedFiles`, `SavedFile`, `saved_files_models.py`, `saved_files.py`, `SavedFilesLimits` | saved files |
| audit, `AuditReport`, `AuditFinding`, `AuditReview`, `review`, `TrialStage.AUDITED` | cheat check, `CheatCheck`, `CheatFinding`, `CheatReview`, `cheat-review`, `TrialStage.CHECKED` | cheat check |
| the verifier-execution `grading.py` | `verifiers.py` | none |
| assess, assessment, `assessments.py`, `Assessment`, `assessment_id`, `ASSESSMENT_EVIDENCE`, `run --assess`, `assessment-evidence` | grade, grading, `grading.py`, `Grading`, `grading_id`, `GRADING_EVIDENCE = "grading-evidence"`, `run --grade`, `grading-evidence` | grade, grading |
| eligible, unscorable, `exclusion_reasons` | counted, not counted, `not_counted_reasons` | counted, not counted |
| first-inspection met rate, `first_inspection*` | `right_first_time*` | right first time |
| pilot, floor, `pilot_run`, `pilot_budget`, `check_pilot_matches`, `--budget-from` | baseline, `baseline_run(s)`, `baseline_budget`, `check_baseline_matches`, `--budget-from-baseline` | baseline run |
| experiment, matrix, `ObjectKind.EXPERIMENT`, `experiment_id`, `experiments.py`, `ExperimentDraft`, `FrozenExperiment` | bench, `ObjectKind.BENCH = "bench"`, `bench_id`, `benches.py`, `BenchSpec`, `FrozenBench` | bench |
| `experiment validate/create/inspect`, `experiment_setup.py` | `advanced bench-spec validate/create/show`; `experiment setup` removed | none |
| the old `bench.py` | `bench_run.py` | none |
| calibration, `calibrations.py`, `ObjectKind.CALIBRATION`, `calibration-evidence`, `calibration.tar` | `red_green.py`, `ObjectKind.RED_GREEN = "red-green"`, `red-green-evidence`, `red-green.tar` | red/green check |
| calibration status demonstrated / ineffective / unavailable; sides `baseline` / `reference`; `met_on_baseline`, `unmet_on_reference`, `verifier_uncalibrated` | `passed` / `failed` / `unavailable`; `red` / `green`; `met_on_red`, `unmet_on_green`, `verifier_unchecked` | none |
| reference patch, `reference.patch`, `reference_patch_file` | solution patch, `solution.patch` | solution patch |
| baseline as the pre-task snapshot: `baseline_commit`, `session_baseline`, `recorded_baseline`, `baseline_rationale`, `sessions_with_baseline`, `baseline_unknown`, `metrics_baseline_changed`, `DRYHEAVE_BASELINE_DIR`, "baseline parent" | `starting_commit`, `session_starting_commit`, `recorded_starting_commit`, `starting_rationale`, `sessions_with_starting_commit`, `starting_commit_unknown`, `metrics_starting_changed`, `DRYHEAVE_STARTING_DIR`, "starting parent" | starting commit |
| problem request, record, gap, validate and freeze, list and inspect; `mining.py` | `case suggest`, `case suggestion record/reject/accept/show`; `log_sets.py`, `voice_evidence.py`, `suggestions.py` | suggestion |
| authoring folder, `authoring_catalog.py`, `AuthoringCatalog`, `authoring_cli.py`, `mining_cli.py` | `.dryheave/logs`, `log_catalog.py`, `LogCatalog`, `case_cli.py`, `logs_cli.py`, `voice_cli.py` | none |
| selection (of logs), `--selection`, `selection_id`, `Selection`, `SelectionTriage` | set, `--set`, `set_id`, `LogSet`, `LogSetTriage` | set |
| `.dryheave/rt`, `store/calibrations`, `store/checks` | `.dryheave/running`, `store/red-green`, `store/failed-launches` | none |
| attempt folders `controller`, `assessment`, `driver`, `recovery-driver`, `profile`, `role-runtime` | `simulated-user`, `grading`, `terminal`, `recovery-terminal`, `agent-home`, `roles` | none |
| docs `tech/facts.md`, `tech/authoring.md`, `user/selected-log-authoring.md`, example `real-workflow.md` | `tech/criteria.md`, `tech/cases.md`, `user/logs-to-cases.md`, `real-bench.md` | none |

Consequences:

- A string such as `fact_id` or `baseline_commit` in a source file, a skill, the
  viewer or the docs fails `tests/test_naming.py` with its file and line. A new
  exception needs a named entry and a reason in that test.
- Decision records 0003 and 0004 and the dated run records under `docs/tests` keep the
  old terms they were written with; read them through the table above.
- Metric scripts written against `DRYHEAVE_BASELINE_DIR` must read
  `DRYHEAVE_STARTING_DIR`. Cases and benches in the old shapes are refused rather than
  converted.

Rulings that constrain later work:

- No migrations and no readers for earlier shapes, including shapes written by
  unreleased builds. Store format 3 is unreleased, so runs, catalogs and bundles
  written by earlier commits on the rename branch simply stop loading; the remedy is
  to remove the paths the message names. Do not add a converter to fix this.
- Every budget stop (turns, simulated-user replies, role calls, done checks) that
  leaves a must criterion unmet, including one in a phase never reached, fails the run
  as `budget_exhausted`. Exhausting a budget never hides a failure as `unmet` or
  `indeterminate`.
- Recovery, cleanup and the cheat check act only on paths derived from the current
  store. A recorded absolute path outside it, or a process recorded under another store
  root, is reported as unresolved and never deleted or signalled. Persisted attempt
  paths are relative to the run; launch plans and host runtime settings stay absolute
  because they are evidence and host-local ([moved stores](../tech/storage.md#moved-stores)).
- Verification of immutable objects is never skipped to save time. A cache of verified
  objects may live only inside one process and must not be consulted after an agent,
  verifier or role process has run; a closure is re-verified at each operation boundary
  that follows untrusted execution. `ObjectStore.verified_once()` opens such a cache for
  one command, and `verify(..., fresh=True)` clears it and re-hashes the real bytes; the
  post-verifier tamper checks in grading, the cheat check and red/green use it.
- `clean` takes only the run lock for a run and the store native lock, without waiting,
  for failed launches. Taking the native lock per run would stall it behind any active
  bench.
- Raw red/green evidence, rubric rationale and source transcripts stay opt-in
  `--include-sensitive` classes; a frozen case references only the red/green summary,
  and never its source session.
- Retired skill folders are removed only when dryheave owns them and their files are
  unedited; an edited one is reported and a foreign one is left alone silently.
