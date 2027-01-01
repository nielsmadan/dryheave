# Grading and retained results

The design decisions behind checks, metrics commands, default rubrics, pricing,
summaries and regrade are in docs/decisions/0002-benchmark-results.md.

Execution and grading are explicit commands. `advanced run` stops writers and captures;
`grade RUN_ID` cheat-checks, grades and advances each retained attempt to `finished`.
`grade` and execution resume acquire the exclusive run and native locks. Repeating
grading preserves finished IDs and never relaunches an agent or simulated user.
Before loading grading inputs, recorded native ownership is reconciled across
the store under nonblocking run locks and the native lock. Active interrupted
attempts become stopped; absent or corrupt captures remain not scored. Successful
fresh cleanup permits later execution but preserves the original capture's failed
cleanup and exclusions.
An interrupted verifier/judge intent becomes an error on grading resume instead
of repeating an ambiguous external call. SIGINT/SIGTERM cancel the current grader
and stop recorded writers. The CLI exits 130 with a concise `cancelled` error and
a grading resume command; JSON errors use stderr. Observed verifier/judge
descendants are journaled during
execution; grading and agent resume reconcile those process identities before
snapshotting grading evidence or launching further native work. Truly unobserved
detached processes remain a native coverage limit. Optional judgments remain distinct
from trusted deterministic outcomes.

```sh
uv run dryheave --store .dryheave advanced run BENCH --mode offline-fixture --json
uv run dryheave --store .dryheave advanced run --status RUN_ID --json
uv run dryheave --store .dryheave grade RUN_ID --json
uv run dryheave --store .dryheave report RUN_ID --json
uv run dryheave --store .dryheave compare BEFORE_RUN AFTER_RUN --json
uv run dryheave --store .dryheave compare RUN_ID RUN_ID \
  --before-variant base --after-variant changed --json
```

The run ID is emitted to stderr immediately after reservation. JSON stdout remains
a single response. Status and report read a consistent complete event prefix
without acquiring or repairing the writer journal. An incomplete active final
line is ignored by this read-only view; resume repairs it only under its lock.
Each report takes one defensive journal snapshot and indexes grading events
by attempt. A running grader extends its local index from newly durable events;
completed judge calls and unmatched intents remain visible without rescanning
the whole journal for each attempt.

## Regrade

```sh
uv run dryheave --store .dryheave grade RUN_ID --regrade --json
uv run dryheave --store .dryheave grade RUN_ID --regrade --case CASE --json
```

`--regrade` is a separate grading pass with its own `regrade_id`. It grades
every attempt with a published capture in `captured`, `checked`, `grading` or
`finished`, including finished ones, and never relaunches agents. Each attempt
gets a new grading whose `previous_id` names the attempt's current grading;
older grading IDs stay unchanged and reviews of findings the new cheat check still
reports carry over. The pass uses the current default rubrics and the price-table
rule (bench table, else the built-in table). Judge recipe and budget come from
the bench's scoring; when the graded case has rubric criteria or judged criteria
(criteria without a verifier) and the bench has no judge, regrade fails before
changing anything.

`--case CASE` grades against a replacement case: its criteria (phases, `must`,
`pass_if` and verifiers), rubrics, metrics, grader files and solution patch. It must
share the original case's repository and opening prompt, and the input-integrity
cheat check, the journaled nudges and mentioned citations, and `case_id` still use the
capture's own case. A judged criterion is compared with the run's last done check
only when it is unchanged in the replacement, so correcting a criterion's `pass_if`
gives the new verdict instead of a dispute. The grading records the replacement as `graded_case_id`, and
`criteria_id` reflects the graded case.

Every verifier, rubric, criterion-judge, metrics and judge event of a regrade carries its
`regrade_id`, so ordinary grading resume and report reconstruction never see
them, and a regrade never reuses judge calls or evidence from an earlier pass.
Grading files live under `attempts/<id>/regrades/<regrade_id>/grading`, and the
new grading's evidence and judge spend cover only that pass. An interrupted
regrade resumes under the same `regrade_id` when the same command is re-run;
interrupted intents become errors as in ordinary resume. The new grading itself
records the `regrade_id` that produced it, so resume recognizes an attempt as
already regraded in this pass even if the process died after saving that
grading but before appending its `regrade-graded` marker, and never chains a
second grading onto it. While a regrade is
unfinished, plain `grade` and a regrade with another `--case` refuse and print
the resume command. A completed regrade is not repeated by `grade`; another
`--regrade` starts a new pass. The response adds `regrade_id`.

`grade` returns `grading_ids` and `report`. Grading objects use kind `result`,
schema version 1 and payload kind `grading`. IDs for the bench, case,
profile, capture, scoring, raw grading evidence and earlier result are provenance.
They do not pull raw artifacts into structured-result reference closure. Regrading
or reviewing requires independently verified exact inputs and capture bytes.
`graded_case_id` is present only on regrades against a replacement case.
`regrade_id` is present only on grading results a regrade pass produced.

The cheat check runs after capture and checks immutable closures, hidden verifier bytes,
known disallowed future Git objects and observed native tool requests for forbidden
source paths. It exempts the owned workspace even when nested beneath the original
source checkout. Command/config provenance and simple path mentions do not establish
reads. Native access and unknown future history coverage remain partial. A matching
solution, ordinary task commit or task-test edit is not a tampering finding.

Hash corruption is retained as an invalid grading even when ordinary capture
loading fails. Local evidence reads verify the capture's own manifest and blobs,
then label failed dependency verification explicitly. If capture publication fails,
a separate `quarantine` object retains evidence with `input_integrity: unverified`;
it is not a valid normal capture and blocks further agent launches. Old stopped
attempts with no published capture remain not scored. Corruption, missing capture,
incomplete files/Git/evidence and unresolved writer cleanup cannot be reviewed into
valid inputs. A suspicion can be reviewed without erasing its original finding:

```sh
uv run dryheave --store .dryheave cheat-review RUN_ID --attempt ATTEMPT_ID \
  --finding FINDING_ID --decision dismiss --reviewer curator \
  --reason 'Recorded invocation was investigated against the retained evidence.' --json
```

Checks run from frozen hidden entrypoints in independent copies. Criteria with
the same explicit `suite` share a workspace in their frozen criteria order;
independent criteria, shared suites and judge calls have separate directory namespaces.
Final, red and green copies remain separate. An interrupted shared suite
does not reconstruct its intermediate mutations; remaining results are errors.
Materialized hidden bytes are checked before and after each execution. Executables are
resolved outside agent-owned code; wrapper/inline-program prefixes are refused.
Each result records exit outcome, expected execution marker, elapsed time and exact
stdout/stderr hashes. Exit zero requires `pass_marker`; a positive nonzero exit
requires `fail_marker`, falling back to `pass_marker` when the separate
failure marker is absent. Missing markers and signal termination are execution errors,
and a done-check run that the done-check deadline cut short is recorded as
`deadline_exhausted` (final grading runs verifiers without that deadline).
Existing retained grading results are immutable.
The red/green check before freeze is separate: passed means red failed and green passed;
red passing is failed, and an absent or errored check is unavailable.
The check is stricter than grading: an errored red run means the verifier is
broken, not that the starting copy failed. This remains trusted native execution, not OS
isolation. Final grading reads each execution with the classifier done checks use
(`result_models.verifier_verdict`): a pass is `met`; a verifier that started and exited
without its success marker (a failure, crash, import or syntax error, signal, kill at
its output bound, or its own timeout) is `unmet`, and its evidence names the process outcome, exit code and
error. Only a harness-side failure gives the criterion no result: the verifier could not be
launched, its copy could not be restored, its cleanup was unconfirmed, its hidden
inputs changed, or grading was interrupted. Because `unmet` from a crash rests on the
verifier running cleanly, an attempt is excluded with `verifier_unchecked` when a must
verifier crashed on it and, in its own grading, that verifier's red/green status
(`CriterionResult.red_green`: red not met and green met is `passed`) is not `passed`; a marker-confirmed failure is not affected. Its outcome stays as graded, but it leaves pass rates. The
per-criterion pass rate counts verifier and judged criteria by `verdict` (`met` is a
pass, `unmet` a graded fail, no verdict is left out) and rubric criteria by `outcome`. Suspected/confirmed contamination is retained separately and excludes comparisons.

## Final grading and outcome

Pass and fail come only from final grading; done-check verdicts are feedback.
`Grading` (schema 2) holds one `CriterionResult` per graded criterion in `criteria`:
`phase` (none for after-run criteria and rubrics), `must`, `source` `verifier`, `judge` or
`rubric`, `outcome` (`pass`, `fail`, `error` or `not_run`; the execution layer that is
journaled for resume) and `verdict` (`met`, `unmet`, `unclear` or `disputed`, none when
the outcome is `error` or `not_run`) with an observation and evidence. A verifier that
ran has outcome `pass`/`fail` and verdict `met`/`unmet` (its `execution` keeps the raw
check outcome, and `red_green` is `passed`, `failed` or `unavailable` from the same
verifier run again on the starting snapshot and the solution patch); a verifier error has outcome `error` and no verdict; a judged criterion takes
outcome `pass` when met and `fail` otherwise; a rubric keeps its outcome and score, empty
observation (the rationale stays in grading evidence), and no verdict. The grading also holds the judge's
`other_problems`, the problems no criterion covers, and `outcome` with `outcome_reason`:

- `pass` / `all_met`: every must criterion is met; a nice-to-have not met never fails.
- `fail` / `unmet`: a must criterion is not met in a reached phase, or in a phase the
  attempt never reached when the attempt ended for an agent-side reason: `timeout`,
  `simulated_user_stop`, `done_check_passed` or a budget stop; `budget_exhausted` when
  `turn_budget`, `simulated_user_budget`, `role_budget` or `done_check_budget` ended it.
- `indeterminate` / `simulated_user_failed` (the run stopped with `role_error` because the
  simulated user failed a call or had a plain reply, dialog or screen answer rejected twice,
  and a must criterion is not met; repeat the attempt instead of counting it against the agent
  — if every must criterion is still met, the attempt passes), `grading_error` (a must criterion
  has no verdict), `disputed`,
  `unclear`, or `phase_unreached` (only unreached-phase must criteria are not met and the
  attempt stopped for any other reason, such as
  `done_check_unavailable`, `exited` or `delivery_uncertain`). No-verdict attempts are `not scored`, hence not counted.

Only stops the agent caused withhold nothing: a harness-side stop leaves unreached
phases unjudged. `exited` deliberately gives no verdict because a CLI exit can be
authentication or harness trouble as easily as an agent crash. Except after `role_error`, a
must criterion that is clearly not met fails the attempt even when another is unclear or
conflicting. Any stop reason added later gives no verdict until it is listed as agent-side in
`criterion_metrics.AGENT_STOPS`.

Criteria without a verifier (phase criteria and after-run `pass_if`) go to one final
judge call (`FinalJudgeInput`: the done-check prompt plus a request for `other_problems`)
over the saved files and transcript. Criteria missing from the answer are asked
again once on their own; still
missing, they have no result. A judgment without evidence is `unclear`. When the final
capture's snapshot digest equals the last completed done check's, a judged criterion whose
final `met`/`unmet` verdict contradicts that done check is judged once more; still
contradicting, it is `disputed`. The rubric call follows. Journal events
`criterion-judge-intent` and `criterion-grade` (the judged `CriterionResult`s and `other_problems`) and
`rubric-intent` make grading resumable without repeating a judge call; an intent with
no result leaves those criteria without a result or the rubrics `interrupted_judge`.

`Grading.criterion_account` (`criterion_metrics.py`, pure over the journal and results)
credits each phase criterion: `unprompted` (met, never nudged, never mentioned),
`mentioned` (the simulated user cited it in an ordinary reply or dialog answer before
any nudge), `nudged` (met after appearing in a `nudge` event's handed set, however
many nudges, including one whose submission the terminal never accepted, journaled
with `accepted: false`; wins over mentioned), `missed`, or `unreached` (its phase was
never reached). A phase is reached when a completed done check's earliest blocking
phase got that far; with `max_done_checks: 0` every phase is. Unaided score is the mean credit
(unprompted 1, mentioned 0.75, nudged 0.25, missed 0) over must criteria with
`user_volunteers = false` in reached phases, `None` when there are none or when any
such criterion ended unclear, conflicting or without a result. The account also keeps
simulated user replies (ordinary replies only), nudge rounds, reached and unreached phases,
nudged criteria per phase, and per criterion the times nudged, the first
completed done check's verdict and regressions (met then not met in the next completed
done check whose snapshot digest changed).

The judge uses the frozen JSON-command, Codex or Claude recipe and finite role
budgets; bench validation rejects judged criteria when there is no judge, and
any explicit scripted judge. For quality rubrics a JSON-command receives
`JudgeInput` on stdin: `opening_prompt`, `context` (the case's `[graders] context`),
`criteria` (`criterion_id` and `rubric`), `files`,
`omitted_binary_files`, `transcript` (`role` `user`, `assistant` or `action`, and
`text`), `transcript_truncated` and `instruction`. It returns `JudgeResponse`:

```json
{"judgments":[{"criterion_id":"quality","outcome":"pass","score":0.8,
"rationale":"The implementation satisfies the supplied rubric."}],
"usage":null,"observed_model":null,"observed_effort":null}
```

For criteria it receives `FinalJudgeInput` (`criteria` with `criterion_id`,
`user_knows` and `pass_if`, plus `context`) and returns
`{"judgments":[{"criterion_id":...,"verdict":...,
"observation":...,"evidence":...}],"other_problems":[...]}`. Rubric scores never gate.
Missing rubric judgments produce individual errors. Raw requests, responses and full
rationale remain in optional grading evidence; structured results carry evidence hashes
and leave the rubric result's observation empty.
For valid JSON with an invalid decision, unavailable criterion or invalid criterion IDs,
independently valid usage and observed model/effort survive in the failed call.
Observed settings are bounded to 256 characters without control characters;
invalid fields are omitted independently. Invalid JSON supplies no recovered
accounting fields. Saved-table estimates prefer the retained observed model.
Codex judge settings are recovered from its bounded response file; token usage
comes exclusively from native stdout, even when the response contains usage fields.

Role accounting retains agent, simulated user and judge observations independently.
Token categories do not overlap; reasoning is an output subset. Responses are
deduplicated, cumulative observations become deltas, and resets retain observed
segments with partial coverage. Codex exec all-zero fallback usage stays unknown.
Codex token normalization records its transport policy. The verified exec 0.153.4
protocol defaults an absent cache-write count to zero; explicit null or invalid
counts do not establish zero. Generic native/imported logs lack that guarantee,
so absent cache-write counts and the derived uncached count remain unknown.
Descendants without observed models are not priced at the requested root model.
Claude subagent records share the root's `sessionId` and differ by `agentId`
(`thread_id`), so root attribution checks both `session_id` and `thread_id`, and
per-record model metadata matches by `thread_id` (falling back to session match
only when metadata carries no `thread_id` and the record is a thread's own
session). On older data where a Claude subagent without an observed model was
previously priced as the root model, its cost now stays unknown (leaving it out
of `known_cost`, or leaving `known_cost` `null` when no other record is priced);
token totals are unchanged.
When an agent run records at least one subagent, `RoleMetrics.parts` splits the
`agent` role into `AgentPartMetrics` entries for `main`, each `subagent` (keyed
by `agent_id`, never merged by name or type), and `unassigned` (records that
cannot be attributed to `main` or a known descendant in `session_graph`). Each
part keeps uncached input, cache write, cache read and output separately with
unknowns remaining `null`, never zero; the parts sum to the role total, and the
role total stays unchanged. Subagent `name` and `agent_type` come from native
metadata where present: for Claude, joining `Agent` `tool_use.input` (`name`,
else `description`; `subagent_type`) to `toolUseResult` (`agentId`; fallback
`agentType`), keeping the first name on resume; for Codex,
`source.subagent.thread_spawn` (`agent_nickname` as `name`; `agent_role` or
`agent_type` as `agent_type`). `parts` is omitted when empty, including runs
without subagents even if records lack a thread ID, so old stored results load
and serialize unchanged. Detached or unobserved descendants remain outside
visibility, and subagent logs without a model keep unknown cost.
Requested-root estimates are labeled and use only the saved price version, date,
currency and per-million-token rates. `known_cost` is an observed subtotal; partial
coverage does not establish a complete total. Explicit fixtures/no-call roles can
establish zero; missing telemetry cannot.

`Grading.feedback` is a `FeedbackOutcome` built from the capture's
`FeedbackProgress` and the journaled `done-check` and `nudge` events, present
only when the run had done checks on (`max_done_checks` above 0). It reports declared
and delivered follow-ups, settled done checks (unavailable ones included), nudges and
fallback replies, dialogs answered, the first and final done-check verdicts and total
done-check seconds, plus the events in order. A done check is `failed` only when it nudged (its blocking phase was not
ahead of the next follow-up), so later-phase criteria not met do not fail it; an
intent with no result is `unknown`. `completed` is true when the attempt stopped
with `done_check_passed`.

`Grading.stalled_calls` and `AttemptReport.stalled_calls` carry the attempt's
`StalledCall` entries from `CapturedAttempt.stalled_calls` (report-only; they never
affect outcomes, counting or exclusions). A call counts as standing still when it has
been open for 10 minutes with no new native log event in its own thread (other threads
and screen redraws do not count as progress; done-check time is excluded), so a long
test run with no new log events is reported too. Each call is reported once while
running, records its final `duration_seconds` if it finishes later, and includes any
call still open when the attempt hit its time limit (`at_timeout: true`). Command
previews are redacted and shortened to 240 characters. When empty, `stalled_calls` is
omitted from serialized JSON so earlier stored results stay byte for byte unchanged.

Reports show scheduled trials, attempts, completed/scored/counted counts, reasons
for exclusion and distributions with observed/unknown counts. Spending retains
failed, interrupted, retried and excluded attempts. Unfinished grading results reconstruct
judge charges from their report's durable event prefix: unmatched call intents retain
unknown spending and completed calls retain their observed spending. Comparisons
require matching case, criterion, simulated user, scoring, repetition, seed and execution mode identities;
profile differences are allowed. Attempts graded against different cases, such as
regrades against different replacement cases, are not paired. Compatible partially completed runs retain
unstarted-trial attrition. The latest attempt per paired trial is selected,
including an ungraded retry as attrition, while all earlier spending stays in the
report. Selecting variants also filters each side's metrics and all-attempt spending
to that variant. Saved comparisons retain each supplied input, resolved immutable
report reference (or run ID), durable report sequence and selected variant. Moving
a portable-report alias cannot change the saved reference. Each pair lists the
before and after outcome, criterion verdict changes and criterion outcome changes. Two
trials imply no significance.

Each group carries `credit` (`CreditSummary`): outcome and reason counts over the latest
finished attempt per trial; pass rate, unaided score and nudge-round distributions and
per-criterion rows (verdict counts, credit split, nudged rate, right-first-time met rate,
regressions) over counted ones. A `bench run` records each case's baseline in
`RunOptions.baseline_runs`; its report adds one `baselines` entry per case (`case_id`, label
`VARIANT (n=1)`, the baseline's own budget and group) only when that baseline's case,
simulated user and done-check judge match
(`reports.baseline_differences`; the judge may differ, and the follow-up setting is not compared). The report states the run's own
`budget` and any per-case `budgets`. A bench-file run also carries `bench_name` and lists
each case whose baseline was `"skipped"` in `skipped_baselines`, which the HTML report and
the viewer show as "No baseline: case untested, default budgets."

## Reviewing an attempt: transcript and replay

```sh
uv run dryheave --store .dryheave transcript RUN_ID [--attempt ATTEMPT_ID] [--json]
uv run dryheave --store .dryheave replay RUN_ID --attempt ATTEMPT_ID \
  (--call CALL_ID | --all-simulated-user) [--voice NAME] [--case CASE] [--out DIR]
```

`transcript` prints each attempt (or only `--attempt`) as three lanes, built by the
pure `transcript.review_lanes` from loaded data; the viewer's `review` route calls the
same builder. **Conversation** is what the agent saw: every accepted user message
with its turn and author (the opening prompt, the simulated user call that wrote it, the
fallback nudge reply, a follow-up, or `unknown` when nothing in the journal
matches it) and each agent reply. **Behind the scenes** lists, in journal order,
every simulated user call with its purpose (`reply`, `nudge`, `dialog`, `screen`),
action, text, reason and citations; for a nudge also the set it was handed,
recomputed from the failed done check exactly as the runner nudges it; rejected
calls with their rejection code; fallback nudge replies; every done check with each
criterion's verdict, observation and evidence plus the done-check judge call IDs (`j-…`) to pass to
`replay --call` (a done check or simulated user call intent without a result is `unknown`); nudges from the journaled `nudge` events (handed set, the
simulated user's own citations, cause, and `not accepted` when the terminal never accepted
it); follow-ups; and the stop reason.
**Gaps** lists the criteria that ended not met, unclear or conflicting (with `user_knows`,
observation, evidence and grader), the judge's `other_problems` and unreached
phases, or says the attempt is not graded yet. The text form is for reading;
`--json` returns `RunTranscript` (schema 1) with one `ReviewLanes` per attempt.
Reading takes no lock. The case is read from its manifest only, never from its
hidden verifier files. Without a run journal (a portable report) the lanes come
from the capture: conversation from its dialogue, simulated user calls without turns and
done checks without per-criterion verdicts, and the lanes say so in `notes`; anything
that cannot be read is named in `notes` rather than guessed.

`replay` re-sends stored requests of one attempt: one simulated user (`c-…`) or done-check judge
(`j-…`) call with `--call`, or every simulated user call with `--all-simulated-user`. Requests are
read from the attempt's capture in the store (`evidence/simulated-user/CALL/` and
`evidence/done-checks/*/judge/CALL/`), falling back to the run directory
(`attempts/ATTEMPT/simulated-user/CALL/`, `done-checks/ATTEMPT/*/judge/CALL/`) for an
attempt not yet captured; a call whose request is in neither is refused with an
input error before anything is sent. `--voice` (a workspace voice name, voice ID
or `voice/NAME` alias) replaces the simulated user's voice; `--case` (case ID or alias) replaces the
simulated user's opening prompt, criteria, background and the `user_knows` of nudged
criteria, and for a done-check judge call rebuilds each criterion's `user_knows` and
`pass_if` and the `[graders] context` from that case, refusing a criterion the case
lacks. The bench's frozen simulated user and done-check judge recipes send
the request (a scripted simulated user keeps its original call index); the old output
(the simulated user call's recorded decision or error, the done-check judge's stored response)
is shown next to the new one. A re-send that fails is reported as `failed` with its
error, never filled in. The old done-check judge output goes through the same settling as a
run (a verdict without evidence is `unclear`). Replay takes no run lock and writes
nothing into the run or the store except the shared native lock file: `--out`
(default `<workspace>/replays/<id>`, else `./replay-<id>`) must be a new directory outside the store, and
receives each call's request, response and role artifacts plus `replay.json` (`ReplayReport`, schema 1). Role processes run under the
store's native lock and handle SIGINT/SIGTERM: the call in flight is stopped, replay exits 130 with a
`cancelled` error and writes no `replay.json` (the output directory is created only
once the lock is held; a SIGKILL or crash can leave a child process and credential
symlinks under `--out`, so do not point `--out` into a repository); a capture blob that fails its hash check is an
error, not a reason to fall back to the run directory; replay does not
reconcile other operations' ownership because that writes into run journals.

## HTML report

Inside a workspace, `report RUN [RUN ...]` without `--html` also writes
`reports/run-DATE-ID6.json` (the report; the printed `--json` output adds the checkpoint keys) and `reports/run-DATE-ID6.html` (several runs use
`combined-DATE-HASH6`), replacing earlier copies, and `bench run` writes the same pair for
its run. A run of a bench file is named `NAME-DATE-ID6` after the bench (`RunReport.bench_name`),
by `bench run` and by `report` alike. The stem carries only the first six characters of the
run ID, so two runs on one UTC date with the same prefix would share a name and the later
report replaces the earlier; `report RUN` regenerates a replaced one from the store. Both are checkpoint paths (`commit_paths`); see
[workspace setup](../user/workspaces.md). Explicit `--html PATH` writes only that
file.

```sh
uv run dryheave --store .dryheave report RUN_ID --html report.html
uv run dryheave --store .dryheave report RUN_ID --html report.html --force
uv run dryheave --store .dryheave report RUN_ID --html report.html \
  --include-sensitive grading-evidence
uv run dryheave --store .dryheave report RUN_ID OTHER_RUN_ID --html combined.html
```

`--html PATH` renders `report_run`'s `RunReport`, each referenced case's
`ViewerService.case()` summary and, when requested, each attempt's judge
reasoning into one self-contained HTML file: inline CSS with light/dark support
via `prefers-color-scheme`, no `<script>`, no external resource references, and
every value HTML-escaped. `render_report_html` in `report_html.py` is a pure
function from a list of `(RunReport, RunSetup | None)` entries, the cases and the
reasoning to the page string; the CLI does the I/O (resolving each reference, loading
run settings through `run_setups` when there are several, loading cases, optionally
loading reasoning, writing the file).
Both open with a Summary table: one row per variant, then one row per latest
attempt of each trial, giving the outcome (✓ pass, ✗ fail with its reason,
? no verdict with its reason; variant rows show passes, unaided score and nudge rounds over counted attempts only, the same population as the Credit by criterion table),
unaided score, accepted turns, right first time (✓ passed, ✗ failed,
? unavailable, – no done check), nudge rounds, follow-ups
(`delivered/declared`, `off` when follow-ups are off, or – without done checks), working time (agent time excludes
done-check seconds), total tokens (cache reads and writes included) and
API-equivalent cost, and a final baseline row per case baseline with its budget. Variant
rows show right-first-time passes over the attempts below them that have a done check,
delivered over declared follow-ups summed across them, and mean
unaided score and nudge rounds; retried attempts are excluded from every variant row, though
their spend stays in the sections below. These come from each attempt's and
each group's `topline`, derived in `reports.py`. An attempt's detail adds a
Credit card (outcome, unaided score, nudge rounds and nudge rounds by phase with the
criteria each nudged, ordinary simulated user replies, phases, and per criterion the final
verdict, credit, times nudged, right first time, observation and evidence, then the
other problems) and a Done checks card with its follow-up/done-check/nudge/dialog counts and its events in order
(ID, kind, outcome, turn, criteria not met); an attempt without retained
done checks shows that plainly instead. When an attempt's `agent` role has at
least one subagent part, the attempt detail also adds an `Agent usage` table
splitting `main`, each `subagent` (ID, type, name, model, uncached input, cache
write, cache read, output, estimated cost) and any `unassigned` records; runs
without subagents omit that card completely.
Sections mirror the viewer's Results and Case tabs: per-variant cost (API-equivalent
estimate, with price basis), tokens, turns, duration and simulated user replies, each labelled
with its population (every retained attempt including retries, or counted attempts
only); a Credit by criterion section from each group's `credit`; per-case criterion/metric summaries
keyed by `(case_id, id)`. The
report itself carries each group's `price_basis` and `credit` and each attempt's `counting`, computed once in
`reports.py`, so the HTML export and the viewer render them rather than
re-deriving them from attempts. The page then has an
`Attempts` table with a collapsible detail per attempt; and a `Cases` section per
referenced case (opening prompt, phases in order, criteria with must or
nice-to-have, phase, whether the user volunteers it, `user_knows` and `pass_if` or
verifier argv, background, follow-ups with their phase, effective rubrics with origin
and skipped defaults, metrics, limits, required tools, starting commit and solution-patch
presence — grader script content is never shown). A case referenced by a result (e.g. a
regrade's replacement case dropped from a portable bundle's closure) that
cannot be loaded from the store renders its section as "case not available
in this store" rather than aborting the export.

Several references produce one page with a single Summary table across every
run: a Run column, and each variant row labelled with its variant name and the
model and effort its frozen profile requested. A single-run page carries no model
labels, so its Summary matches the viewer's. A Runs section lists each run's frozen
settings (`run_setups` in `reports.py`, which loads each distinct bench once:
cases, variant profiles, simulated user, judge, done-check judge as `done_check_judge_recipe`
selects it, and the price table versions the run's charges cite). Cases, simulated user,
judge and done-check judge are compared by frozen identity (case IDs, simulated user object
ID, recipe digest), never by label: a differing one is highlighted, a setting
unavailable for any run is reported as not comparable instead of equal, and only when
every compared setting is known and equal does the page say the runs match. Variants
and price tables are listed but not compared. Settings that failed to load are listed
as issues with their reason. Each run's full report follows under its own heading.
Without `--html`, several references return `{"reports": [...], "setups": [...]}`,
each setup a versioned `run-setup`. A report takes at most 16 references, and each
run may appear only once, including through two references that resolve to it. Judge
reasoning is keyed by run and attempt, so each run's section shows its own.

Judge rationale per criterion and check is included only with
`--include-sensitive grading-evidence` — the only accepted value for
`report` — the same flag and semantics as `export`'s sensitive-artifact
selection; without it, or when no reasoning was retained, attempt detail shows
"reasoning not included" for a rubric and the judged criterion's observation for a criterion. Reasoning is built from the attempts already loaded
for the report, not a second per-attempt journal read. `--force` is rejected
without `--html`; `--include-sensitive` needs `--html` or a workspace, whose
reports/ HTML then includes the reasoning. The CLI refuses to
overwrite an existing destination unless `--force` is given; the write itself
is exclusive (create-only) so a file that appears at the destination between
the refusal check and the write is never overwritten.

# Portable bundles

```sh
uv run dryheave --store .dryheave export RUN_ID --output results.tar --json
uv run dryheave --store .dryheave export RUN_ID --output evidence.tar \
  --include-sensitive captures --include-sensitive grading-evidence --json
uv run dryheave --store .another-store import results.tar --json
uv run dryheave --store .another-store report PORTABLE_REPORT_ROOT_ID --json
```

Import returns `roots` and a `bundle` manifest. For run exports the first root is a
`portable-report` object; remaining roots include the exact bench input closure
when valid and any explicitly selected sensitive artifacts. The portable report
is inspectable/comparable without raw capture objects. Its omitted raw classes
and unavailable cheat-check/regrade evidence are explicit. Original input/result IDs
remain provenance and are not claims that omitted bytes were exported faithfully.

Default bundles contain curated inputs and structured results. `captures` opts
into final files/patches, Git metadata, terminal/native logs/screens and simulated user
artifacts from durable capture/quarantine IDs, including captures published before
grading. `grading-evidence` adds raw verifier and judge artifacts. Each
frozen case's red/green record is a structured result and always travels with
the case; `red-green-evidence` adds its raw verifier and judge output, which
otherwise stays omitted. Selected
classes enter the included inventory only when their objects exist; unavailable
artifacts retain omission labels and identify the affected attempts.
`source-sessions` explicitly adds full source transcripts named by case origins,
case evidence, criterion evidence and voice examples, including standalone
voices. Sources are deduplicated. Missing transcripts are identified in omissions
and retain the incomplete source-transcript label; corrupt available sources fail
export. Curated session-ID provenance does not automatically include transcripts.
Frozen selected input bytes retain
their original object IDs and hashes. Sensitive selection fails on an invalid
required closure; ordinary invalid-result summaries can still be exported.

Bundles are uncompressed tar archives with a strict `bundle.json` inventory,
canonical immutable manifests and exact hash-named blobs. Import rejects unsafe
paths, links, duplicates, unsupported schemas, altered bytes and incomplete or
extra closure content before publication. Existing objects are verified, never
overwritten. Optional exported aliases use `--alias NAME`; import defaults to
collision error, with explicit `--alias-policy skip` or `replace`. Export refuses
an existing destination and publishes only a complete archive.
Before the tar parser runs, import scans physical headers on the same open file.
PAX/GNU extensions are limited to 64 KiB each and 16 consecutive headers. Normal
PAX long paths remain supported. PAX size overrides, sparse metadata and physical
sparse entries are rejected so extension interpretation cannot change the checked
member boundaries.
