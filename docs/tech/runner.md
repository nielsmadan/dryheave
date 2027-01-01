# Benches and captured trials

The design decisions behind follow-ups, done checks, nudges and dialog
answering are in docs/decisions/0003-case-workflows.md, amended by
docs/decisions/0004-feedback-only-inspection.md.

The runner freezes a bench, executes bounded interactive trials, stops its
known writers and captures evidence. A capture has `grading: "pending"` and
`agent_completion: "ungraded"`. It contains no cheat check, quality score or
fabricated verifier result. Grading resumes from that immutable capture.

## Public commands

Use the case and profile commands to create the `task` and `agent`
aliases before this example. The simulated user below is adaptive through literal
condition matching. Changing the observed question makes it stop on divergence.
The two fixture prompts must equal the frozen case prompt and simulated user answer.

```json
{
  "name": "Greeting comparison",
  "cases": ["task"],
  "variants": [{"name": "base", "profile": "agent"}],
  "repetitions": 1,
  "seed": 17,
  "simulated_user": {
    "kind": "scripted",
    "script": [
      {
        "assistant": "Which punctuation?",
        "decision": {
          "action": "reply",
          "text": "Use a comma after Hello.",
          "criterion_ids": ["punctuation"],
          "reason": "The punctuation criterion answers the question."
        }
      },
      {
        "assistant": "Done.",
        "decision": {"action": "stop", "reason": "The agent reported its implementation."}
      }
    ]
  },
  "fixture": [
    {"prompt": "Fix the greeting; ask me which punctuation.", "assistant": "Which punctuation?"},
    {
      "prompt": "Use a comma after Hello.",
      "assistant": "Done.",
      "files": {"greet.py": "def greet(name):\n    return \"Hello, \" + name\n"}
    }
  ]
}
```

Save it as `.cache/bench-spec.json`, with the matching reviewed case and aliases:

```sh
uv run dryheave --store .dryheave advanced bench-spec validate .cache/bench-spec.json --json
uv run dryheave --store .dryheave advanced bench-spec create .cache/bench-spec.json --name greeting --json
uv run dryheave --store .dryheave advanced bench-spec show greeting --json
uv run dryheave --store .dryheave advanced run greeting --mode offline-fixture --json
uv run dryheave --store .dryheave advanced run --status RUN_ID --json
uv run dryheave --store .dryheave advanced capture CAPTURE_ID --json
uv run dryheave --store .dryheave advanced run --resume RUN_ID --json
uv run dryheave --store .dryheave advanced run --resume RUN_ID --retry TRIAL_ID --json
```

`offline-fixture` is explicit and frozen in the run options. It exercises the
same `DriverSession`, journal and capture path, with a deterministic terminal and
native-event fixture. It never invokes the profile executable. Fixture results
remain distinguishable from native runs. Fixture writes are limited to the
owned workspace and cannot name Git metadata. Empty scripts stop when exhausted.

`validate` is read-only. `create` resolves aliases once and publishes immutable
simulated user, scoring and bench objects. Optional variant `model`, `effort`
and `workflow` fields derive a new profile from its pinned parent. No-op overrides
are errors. Cases, variant names and repetitions define at most 10,000 trials.
SHA-256 ordering of the frozen seed and trial identity is deterministic; paired
variants share a case/repetition seed. Moving an alias cannot change saved trials.
Validation, creation and frozen bench loading reject any scripted judge recipe.
Cases with judged criteria (criteria without a verifier) need a JSON-command, Codex or
Claude judge with `budget.max_calls` greater than zero before execution can begin.
Quality rubric criteria never gate: `advanced bench-spec create` and `advanced run` accept them
without a judge and grading records them `not_run`, while `bench run` and
`grade --regrade` refuse a case with rubric criteria or judged criteria and no judge.

## Native execution

```sh
uv run dryheave --store .dryheave advanced run greeting --mode native \
  --runtime-root .cache/rt --json
```

The native run honors the materialized `LaunchPlan` and uses the real
`tui-test` package that dryheave depends on
([driver](drivers.md#transport-protocol-and-cleanup)); each attempt's launch records its
version. `RunOptions.transport` holds the program path of runs started before the package
was used; new runs leave it empty. Omitted resume options never resolve new defaults.
It requires a configured or explicit short runtime root: each generated
10-character attempt child must keep the absolute `TUI_TEST_HOME` at 70 bytes or
less. The runtime root is recorded and never silently relocated. Keep the runner
process alive until it returns; its terminal owner is persistent. Every
attempt gets a fresh repository, profile directory and terminal runtime.

Profile fidelity issues remain visible. `--strict` refuses unresolved profile
observations, as described in profiles.md. HOME retains the profile's explicit
policy. Auth binding uses only the profile's opaque runtime references. This is
repository-object isolation, with partial native process/access visibility.

Codex profiles may explicitly select `workspace_trust: "trusted"` or
`"untrusted"`. The default `"prompt"` preserves native onboarding. The selected
setting creates a `projects."ABSOLUTE_OWNED_WORKSPACE".trust_level` command-line
override and appears in `LaunchPlan.workspace_trust`. It does not copy a trust
store or change permission/sandbox settings. Only Codex supports these explicit
choices; other harnesses reject them. Permission, trust and other recognized
blockers stop as `needs_input`; the runner never asks the simulated user to approve them.
Claude selection dialogs and question-tool screens the parsers cannot read are
answered as described below.

## Role protocol and budgets

A `simulated_user` can instead contain:

```json
{
  "kind": "json-command",
  "isolation": "trusted-native",
  "command": {"argv": ["/absolute/path/to/python", "/absolute/path/to/simulated-user.py"]},
  "budget": {"max_calls": 3, "call_seconds": 30, "total_seconds": 90,
             "max_input_bytes": 131072, "max_output_bytes": 65536}
}
```

The command runs in a new owned role directory and receives one `SimulatedUserInput`
JSON object on stdin. It emits one JSON object on stdout:

```json
{"decision":{"action":"stop","text":"","criterion_ids":[],"reason":"Nothing else is needed."},
 "usage":null,"observed_model":null,"observed_effort":null}
```

`usage`, when observed, follows `TokenUsage` with uncached input, cache read,
cache write, output, optional reasoning subset and a provenance string. Missing
usage and cost remain null, including interrupted/failed calls. Requested model
and effort live in the frozen recipe; observations remain separate. Unknown
fields, malformed JSON, unavailable criterion IDs, control characters and leading
native `/`, `!` or `$` commands are rejected. `reply` needs nonempty text; `stop`
cannot carry agent input. The projection includes only the opening prompt, each
phase criterion's id, `user_knows` and `user_volunteers`, the `[user] background`,
reviewed voice strings, current root dialogue and the question menus answered so far.
It excludes source
paths/evidence, `pass_if`, verifiers, `[graders]`, rubric files, metrics, grader
files and the solution patch. This structural boundary
does not establish semantic leak prevention or OS isolation.

`SimulatedUserInput.answered_menus` lists the question menus and screens the simulated
user already answered in the attempt, oldest first, so it does not claim it was never
asked. Each `AnsweredMenu` has `after_user_message` (which user message in `dialogue`
the agent was working on, counted from 1) and either the `question` with its `choices`
and `text`, or the `screen` text with the `screen_actions` sent and their
`screen_target`. An answer is listed once the runner records it as answered: when its
menu closes or moves on to a question the driver can read. While the same menu still
shows a review or a question the driver cannot read, the answer is held back, and it is
listed once that menu is sent. The entries are not
dialogue messages and count as no turn. They take only the room the rest of the request
leaves within `max_input_bytes`: long texts are shortened, then the oldest entries
dropped. Without an answered menu, the field and its instruction are absent.

For the verified Codex 0.153.4 exec role, use `kind: "codex"`, an explicit
`command.argv` launcher prefix such as `["codex"]`, `version: "0.153.4"`, `model`
and `effort`, plus `isolation: "trusted-native"`. The adapter verifies its version
and adds `exec --ephemeral --ignore-user-config --ignore-rules
--skip-git-repo-check --json --color never --output-schema PATH
--output-last-message PATH --model MODEL --config model_reasoning_effort=... -`.
The schema describes `SimulatedUserDecision`; the final JSON is read from the bounded
output file. Stdout retains native JSONL, including cumulative thread usage.
Codex's all-zero usage fallback remains unknown. This role can still have
native tools and host access. It preserves explicit launcher/auth/environment
references and adds no permission bypass flags. `CODEX_HOME` can be an explicit
role command environment reference; otherwise native HOME auth discovery
is left to the selected executable. Credentials are never inspected or logged.

Codex 0.154.0 requires `runtime.discovery: "codex-clean-0.154.0"`. Its owned
CODEX_HOME and TMPDIR are separate from evidence; plugins/startup sync and bundled
skills are disabled. Optional opaque auth.json links require the frozen
source-write acknowledgement. Setup records `default_source: "codex-home"` on a
link whose variable is `CODEX_AUTH_FILE`, which gives it the same `auth.json`
default and existence check as an agent's (drivers.md); other names must be set. The
adapter verifies the exact executable version. New calls retain cumulative
usage even on invalid output or process failure; model/effort are not inferred
from the prompt. Historical 0.153.4 serialization and launch behavior are
preserved.

Claude uses `kind: "claude"`, `version: "2.1.278"`, one executable in
`command.argv`, an explicit model and
`runtime: {"discovery":"claude-tool-free-2.1.278","home_policy":"native"}`.
Its only command environment reference is `CLAUDE_CODE_OAUTH_TOKEN`; it has no
Codex sandbox/auth-file fields. The adapter verifies `2.1.278 (Claude Code)` and
adds print/JSON/schema/model flags, `--tools ''`, empty setting sources,
strict empty MCP configuration, disabled hooks/plugins and session persistence.
Haiku 4.5 omits effort; Haiku 5.5 and later take `low` to `max`, Sonnet `low` to
`high` and Opus `low` to `max`. Native agents
remain TUI and receive none of these simulated-user-only print flags.

The Claude result envelope must be a successful `type: "result"` with a valid
`structured_output`; prose `result` is never treated as a substitute. Unknown
envelope fields, native permission denials and reported server tool use fail the
call. Provider usage is retained independently of decision validity and exit
status. Only a single measured modelUsage identity becomes observed_model;
observed_effort stays unknown. A judge uses the same transport and lifecycle but
validates judgments rather than simulated user decisions. Model output cannot
self-report usage or effective settings through the structured decision payload.
New protocol fixtures are explicitly synthetic, not live compatibility evidence.

Each modern role owns private config/tmp/work directories outside evidence.
Durable binding identities support recovery, and links are removed only after
known writers stop; replaced links/files remain preserved for review. Native HOME,
managed sources and host/network access are recorded limitations, not isolation
guarantees. Only Claude's bounded tool policy is described as tool-disabled;
Codex remains trusted-native.

`conversation_policy: "user-knows-only"` permits factual clarification;
`"design-approval"` additionally permits ordinary in-scope conversational design
approval. Voice style and dialogue never grant authority for native permissions,
authentication, trust, new scope or spending. Old recipes omit this additive field
and retain their historical projection.

Call time includes native role startup. Commands, pipes, schema/output
files, role-directory size/count/depth and known process cleanup are bounded.
A native role runtime may hold up to 4096 entries and 64 MiB beyond the call's
byte budget (its own Claude or Codex state, such as Claude's plugin directory
cache); other role directories up to 256 entries. A call stopped by one of these limits records
the limit on that call; the attempt's merged cleanup keeps only errors that leave
cleanup unresolved. How the
terminal process ended decides the terminal's
[close errors](drivers.md#transport-protocol-and-cleanup); one that has to be killed records
`terminal_close_failed`, which leaves cleanup unresolved.
The agent's overall deadline covers all simulated user time, with independent role
call/count/total budgets. A parent deadline can end a call before its own budget.
SIGINT and SIGTERM request cancellation and cleanup. No new agent input follows
a stop, cancellation, budget exhaustion or unresolved delivery.

`scoring` freezes `policy: "required-criteria-v1"`, optional `judge` role
recipe, and an optional version/date/currency price table with per-million-token
rates. A rate may carry a `long_prompt` tier that applies to a single request whose
total input (uncached input, cache reads and cache writes) exceeds
`above_total_input_tokens`, and the charge's reason says when it applied. A record
not known to cover a single request of such a model, including every simulated user,
judge and done-check judge call, stays unpriced. These are saved
grading inputs, interpreted by explicit `grade` or
`advanced run --grade`, and are not current market pricing. The convenience flag rejects
status-only requests, incomplete capture and unresolved cleanup. It preserves
the run ID and evidence on failure or cancellation; normal `advanced run` stays
capture-only. See [results.md](results.md).

## Follow-ups and done checks

Done checks and nudges run whenever `RunOptions.budget.max_done_checks` is above 0
(`feedback_loop.done_checks_enabled`). `RunOptions.follow_ups` (default false,
dropped from the frozen options when false) adds the case's follow-ups on top
(`follow_ups_enabled`, which also needs done checks). `advanced run --follow-ups` sets it for
a plain `advanced run`; bench files and `baseline` set it by default (`baseline` always) and `bench create --no-follow-ups`
turns it off, so the launch check also skips probing slash follow-ups (bench_run.py).
Without follow-ups the reached phases still come from the done checks.
`max_done_checks: 0` (`bench create --max-done-checks 0` or `advanced run --max-done-checks 0`)
turns the whole loop off: no done check, nudge or follow-up runs, no done-check
judge is loaded, every phase counts as reached and the simulated user's done ends
the attempt with `simulated_user_stop`.

`RunOptions.budget` (`RunBudget`, always recorded) holds the attempt budgets:
`max_turns` (60) caps accepted agent turns, `max_user_replies` (40) caps simulated user
calls and `max_done_checks` (20, 0 to 1000) caps done checks. `bench create --max-turns`,
`--max-user-replies` and `--max-done-checks` write them to the bench file's `budget`; a plain
`advanced run` uses the defaults except for `advanced run --max-done-checks`. A bench file
with `"budget": {"from_baseline": true}` (`bench create --budget-from-baseline`; setting a
figure as well is refused) instead derives each figure, per case, as ceil(used × 1.5) + 5
(capped at the field's maximum) from that case's baseline's single attempt, refuses unless
that attempt passed and counted (each refusal names a remedy that clears it: grade the run,
resolve its cheat-check finding, or run `dryheave baseline CASE --agent AGENT` again and
then recreate the bench with `bench create --replace`, so the bench file records the new
baseline run), prints the derivation, and records it in
`RunOptions.budgets` keyed by frozen case ID; a case whose baseline is `"skipped"` keeps
`RunOptions.budget`, and a bench where every case is skipped is refused. Each attempt runs
on `RunOptions.for_case(case_id)`. `RunOptions.baseline_runs` records each case's baseline
run, which the report shows as a baseline row (`reports.baseline_differences` decides
whether it still matches: same case, simulated user, done-check judge and follow-up
setting). A bench-file run (`FrozenBench.bench_file`) with a skipped case reports
`RunReport.skipped_baselines` with "No baseline: case untested, default budgets."
Exhausting one ends the attempt with `turn_budget`, `simulated_user_budget` or
`done_check_budget`; the simulated user recipe's own call and time limits still end it
with `role_budget`. `bench run` freezes its simulated user recipe with a fixed ceiling
of 100 calls, so the reply budget is not part of the bench ID. Neither the
follow-up setting nor the budgets and baselines are part of the bench ID: `bench run`
resumes or reports only an earlier run of the same bench whose frozen
`RunOptions.follow_ups`, `budget`, `budgets`, `baseline_runs` and `baseline_of` all match
(`bench_run.resume_key`). Before a fresh run it finds the newest run of a bench with the
same name; when that run is unfinished and the current bench or options differ, it refuses
and lists what changed (`bench_run.bench_changes`) unless `--new-run` is passed; a change only in the price table or derived per-case budgets is reported as an input change with the file unchanged.

`bench create --done-check-judge MODEL[@EFFORT]` sets `ScoringConfig.done_check_judge`; without it,
done checks fall back to the judge, and a done-check judge is needed only when
`max_done_checks` is above 0. Bench creation already refuses judged
criteria when there is no judge. A run with follow-ups on is refused before
launch when a slash follow-up targets an agent other than Claude or Codex on its
live config. A new run is also refused, before it is reserved, when a Codex variant's
slash follow-up names a skill with no `skills/<name>/SKILL.md` (or bundled
`skills/.system/<name>/SKILL.md`) in the live Codex config. Once
`_prepare_live_config` returns the run's manifests, `run_bench` repeats that
check against the Codex snapshot manifest's `skills` (`require_snapshot_skills`);
this check is authoritative and also covers resumed runs. Every one of these checks,
and `bench run`'s launch check against its check snapshot, takes each variant's
required skills from `codex_follow_up_skills(follow_up_plan(...))`. Both refusals name every blocked variant and every
missing skill. `_prepare_live_config` takes a resumed run's manifests from the
journal's first `live-config` event per agent, not from the snapshot's
`manifest.json`, and raises `SnapshotChangedError` (`snapshot_changed`, exit 1)
when the snapshot's tree or Claude `state.json` no longer matches them. A
snapshot directory left without an event is verified against its own
`manifest.json` before that manifest is journaled. The returned manifests reach
every attempt through `LaunchOptions.live` (`LiveSnapshots`), and each attempt
materializes from its agent's journaled manifest and checks again; a live
profile with no recorded manifest is refused. A missing skill raises
`MissingSkillError` (`missing_skill`, exit 2); `bench run` and `baseline` add `--new-run`
advice to either error when they were resuming a run. With done checks off the loop below never runs; with follow-ups off or a case
without follow-ups it runs without `deliver_prompt`.

A decision may carry `stop_kind` (`"done"`, the default, or `"declined"` when the
simulated user will not approve what was asked) and `choices` (dialog answers). Both
are dropped from serialization at their defaults, so existing
scripts and recorded calls keep their bytes. A simulated user `stop` with `stop_kind:
"done"` is a done point; script exhaustion and script divergence are not — they
carry `stop_kind: "declined"` and end the run with `stop_reason: "simulated_user_stop"`
as today. With `max_done_checks: 0` every stop ends the run as `simulated_user_stop`.

At a done point the runner runs a done check on the live workspace (done_checks.py): every
criterion of the case's phases gets a `CriterionJudgment` (`criterion_id`, `met`, `unmet`
or `unclear`, an observation of at most 600 characters and evidence). Criteria with a
verifier run
it on a snapshot and share final grading's classifier (`result_models.verifier_verdict`):
a pass is met; a failure, crash, import or syntax error, signal, kill at its output
bound or timeout before the done-check deadline is not met; a verifier that could not be
launched or restored is unclear, and a done check that leaves a must verifier
unclear without nudging is journaled as an `unavailable` step (the run continues, but
it never counts as a right-first-time pass); an unconfirmed cleanup, changed hidden inputs or the
done-check deadline make the done check unavailable. The other criteria go to one
done-check judge call (with `pass_if` and the case's `[graders] context`) whose output bound
grows with the criterion count (`criterion_judge_recipe`); a malformed call or a missing
criterion ID is
retried once, then the done check is unavailable. A judgment without evidence counts
as unclear, and unclear criteria are judged once more in a second call holding only
them; still unclear, they are neither nudged nor counted as met. A done check is
reused, without calls, only when its `input_digest` (snapshot digest, the
done-check judge's transcript, the criterion set and the case's `[graders] context`) equals that of an earlier completed
done check in the attempt. Then `next_feedback_action` (feedback_loop.py) decides:

- The blocking phase is the earliest declared phase with an `unmet` must criterion,
  so a regression in an earlier phase blocks again. Unclear criteria never block.
- `deliver_prompt`: the next follow-up (`[[phase.follow_up]]`, id
  `<phase>-follow-up-<n>`, numbered from 1 within its phase) fires once no phase up
  to its own phase blocks. It advances once the agent accepts it.
  Prompts starting with `/` use the `curated-native-command` submission policy; the
  rest use `conversation`. Claude gets the prompt verbatim. A Codex agent gets
  `/name args` as the skill mention `$name args` (`drivers.dialogs.delivered_prompt`); that text
  is typed, matched against the accepted `UserMessage` and kept as the prompt
  event's `delivered_text` field, which is dropped when the prompt went out verbatim.
  Every later done point runs a done check again, so the last follow-up is always
  followed by a closing done check.
- `nudge`: the simulated user is asked to nudge the agent. `SimulatedUserInput.nudges` holds the
  blocking phase's criteria not met as `NudgedCriterion`s (`criterion_id`, `user_knows`
  and a fixed `outcome`, `not met` or `check crashed`; never `pass_if`, a verifier's
  output or the judge's observation), and the instruction replaces
  "stop when the work is done" with the nudge rules (say in the user's words that the result
  does not match what the user wants yet — for both `not met` and `check crashed`, without
  claiming to have seen an error — and repeat what `user_knows` asks for as a wish, never as a
  finding about the result, without inventing details or claiming to have run, tried, tested or
  seen anything). Citations
  outside the handed set are kept, not rejected. A `stop` returned with nudged criteria
  is recorded as a failed call with error `stop_with_findings` and retried once with
  `SimulatedUserInput.correction` saying why the stop was rejected without claiming an
  observation. A second such stop
  does not end the attempt: the runner sends a fixed, neutral reply
  (`FALLBACK_NUDGE_REPLY`, which quotes nothing from the done check and claims no
  observation) and records it as a
  `simulated-user-fallback` journal event.
  Pacing belongs to the harness, not the voice: a nudge hands over one
  phase's criteria and carries no message-count or one-at-a-time rule, so a voice
  profile must not tell the simulated user how many criteria to share.
- `complete`: no phase blocks and no follow-up is pending; stop with
  `stop_reason: "done_check_passed"`.

A `declined` stop ends the run as `simulated_user_stop`. Native events are ingested before
and after each done check and terminal-owned processes are published. If events
arrived meanwhile, the done check reruns once and is then unavailable. The done-check
judge's transcript comes from the driver's native events so far, falling back to the
dialogue. An unavailable done check stops with `done_check_unavailable`, unless the
run was cancelled (`cancelled`). Done-check wall time does not count against the
agent: the agent deadline, driver deadline and terminal deadline move by it and
`agent_seconds` excludes it. Reaching the agent, driver or terminal lifetime limit
stops the attempt as `timeout`, while artifact or process limits still stop as
`error`. For Claude, background agents and shell commands Claude itself moved to
the background (`backgroundTaskId` with `timedOutAfterMs`, in the main agent or a
subagent) hold the turn until they finish (terminal notification or `TaskStop`),
until `backgroundLimitMs` expires (30 minutes when missing), or until the next
human turn; time spent in a hold counts as agent time. When the agent's time limit
is reached while nothing but moved commands hold the turn, the driver completes
the turn slightly before the deadline (`DriverSession.completed_at_limit`) so the
done check runs directly while the deadline clocks still run: if no phase blocks
and no follow-up remains, the attempt ends as `done_check_passed`; otherwise it
ends as `timeout` without nudging or delivering a follow-up. Commands started in
the background on purpose (without `timedOutAfterMs`) and Monitor tasks never
hold a turn, so as a known limit an agent that waits for a command it put in the
background on purpose is still judged too early.
During execution, `TrialExecution` pauses stall tracking around each done check so
done-check wall time does not count as standing still. When a tool call stands still
for 10 minutes with no new native log event in its own thread, the runner appends a
`stalled-call` journal event and writes a progress line to stderr naming the elapsed
time, the thread's idle time, the actor (main agent or subagent name/type/ID) and the
redacted, shortened command. A long test run that emits no new log events is
reported the same way; reporting never ends, nudges or alters an attempt. After `close()` drains remaining logs,
`CapturedAttempt.stalled_calls` records reported calls (with final duration if they
finished later). When the attempt ends at `timeout`, `DriverSession.close()` freezes
the open-call snapshot before ending the terminal or draining logs, so shutdown
`aborted` events or error tool results never hide or finish calls that were still open
at the limit (`at_timeout: true`, including calls under 10 minutes), while calls that
ended before the limit stay `finished`. When empty, `stalled_calls` is omitted from
serialized JSON so earlier captures stay byte for byte unchanged.
A done check has its own deadline of
`max(600 s, done-check judge total_seconds)`.

Simulated user budgets, elapsed time and call indexes count only `role: "simulated_user"`
calls, so scripted fixtures stay aligned. Done-check judge calls join the attempt's
calls as `role: "judge"`, with their own per-done-check index (shared by an
`events_arrived` rerun and the unclear re-judge, so one done check stays within
`max_calls`) and a deadline of `min(done-check deadline, now + call_seconds)`;
grading prices them with the done-check judge (or judge) recipe under the judge role.
Private done-check material lives
in a fresh directory under the store's `scratch/`. Recovery removes a kept
directory once dryheave's own judge and verifier cleanup records in it report every
writer stopped or every recorded writer has since exited; it never reads the copied
workspace. Retained judge and verifier artifacts (regular files and directories
only; links and special files are skipped) live under
`runs/RUN_ID/done-checks/ATTEMPT_ID/` (`done_checks.DONE_CHECKS_DIR`), outside the attempt tree, and are copied into
the capture's `evidence/done-checks/` once the agent has stopped.

Journal events: `done-check-intent` (done-check ID, turn and private paths, relative to
the store root) before
each done check and `done-check` (`DoneCheck`: ID, turn, snapshot and input
digests, `completed` or `unavailable`, the judgments) after it; `nudge` (`NudgeEvent`:
the simulated user call, phase, handed criterion IDs, the simulated user's own citations, cause
`simulated_user` or `fallback`, the turn: accepted turns before the reply was sent, the
same count its `nudged` feedback event records, and `accepted`) once the
agent accepts a nudge reply, or with `accepted: false` when the terminal never
accepted it, which still credits the criteria as nudged;
and `feedback` (one `FeedbackEvent` and the position after it). An intent with
no result is unknown (`feedback_loop.done_check_records`). None of them reuse grading
event names, so grading after a done-checked run still invokes its own judge.
`AttemptState.follow_up_position` (dropped when None) counts delivered follow-ups
and is the only feedback field in the attempt state. `done_check` `FeedbackEvent`s use the
done-check ID as `follow_up_id` and record `passed`, `failed` (a must criterion not met)
or `unavailable`, the IDs of the criteria not met, the judge call IDs and the done-check wall
time; each accepted nudge reply adds a `nudged` event whose `follow_up_id` is
the nudged phase, naming its simulated user calls. Delivered follow-ups are
`follow_up` events. The capture's `feedback`
(`FeedbackProgress`: follow-up IDs, position, events) is rebuilt from `feedback` events at capture,
including when recovery captures an interrupted attempt. Interrupted attempts are
never resumed mid-interaction.

### Selection dialogs

When a Claude turn shows a question dialog (`structured_input`), the runner asks the
simulated user to answer it whether or not done checks are on. `SimulatedUserInput.dialog`
carries the parsed question, option labels, `multi_select` and `allows_text`;
`if_asked` is the hint of the follow-up being delivered or, failing that, of the
most recent follow-up before the current position. The dialogue ends with the
turn's user prompt. For built-in model roles (`codex`, `claude`) answering a single-select
dialog that allows text, the request is sent as an ordinary turn (`SIMULATED_USER_INSTRUCTION`,
no `dialog` field, plain schema without `choices`, `if_asked` and `answered_menus` kept),
with the menu appended as the last assistant message: the question, the options as `- label`,
and `"Answer in your own words, and only with what you know."`; when over `max_input_bytes`,
older dialogue is dropped before truncating the question. Scripted and `json-command` roles
keep the structured `dialog` request, `DIALOG_INSTRUCTION` and `choices`, because a model
given the structured dialog picks an option even when it adds something the user does not
know. On the ordinary turn, the simulated user practically always types its answer, also
when an option fits exactly, and `dialog_selection` turns `text` into a pick only when it
equals a single option label after trimming outer whitespace and removing one trailing
literal `(Recommended)` from both (case, period and comma preserved; zero or multiple
matches send the text as typed without rejecting it). A
non-declined `stop` or empty text reply on that ordinary turn is rejected as
`invalid_dialog_answer` and retried once with `correction` (and the correction rule
appended only when `correction` is present); a second failure ends as `role_error`. A
deliberate `declined` stop keeps the `"it declined the question"` cause and ends as
`needs_input`.
The stored request is what was sent; the transcript still marks the call `purpose="dialog"`,
and replay re-sends that stored request unchanged. For multi-select dialogs and dialogs
that take no text, the dialog instruction uses `choices` with exact option labels and,
only when `allows_text` is true, free single-line `text`: when `allows_text` is false it
picks the closest option label(s) and invents nothing; when `allows_text` is true it
picks exact matches with empty text, types the answer with no choices when no option fits
what it knows about the question exactly (never picking an option that adds something
unknown), picks matching option(s) and types the rest on a multi-select dialog when an
option fits only part of what it knows about the question (the typed text holds only what
is not already ticked, never repeating a picked option), and types the whole answer with
no choices on a single-select dialog because only
one answer is allowed. A reply may then
carry choices without text, or choices and text together on a multi-select dialog with
`allows_text`. Text that only repeats a picked option (after trimming, ignoring case and
a final period) is dropped before checking and sending, leaving the raw decision unchanged
in evidence; text that holds more than a picked label is kept. The output schema of Claude and Codex roles offers only `reply` here. If `choices` still
arrive with `stop`, they are the answer, unless `stop_kind` is `declined`. A decision
that does not fit the dialog is recorded as a failed call with error
`invalid_dialog_answer: <cause>`, which the transcript shows, and retried once with the
cause in `correction` (for a picked option plus different text on a single-select dialog,
the cause tells it to either pick one option with empty text or leave choices empty and
type the whole answer); a second failure stops with `role_error`, except when the
simulated user declines the dialog (`action` `stop` with `stop_kind` `declined`), which
still stops with `needs_input`. Older runs hold
`invalid_dialog_answer` without a cause. A plain reply carrying `choices` is recorded as a
failed `plain_reply_with_choices` call and retried once with `correction` telling the role
to put the entire answer in `text`; a second failure stops with `role_error`. A plain reply
with empty text is likewise a failed `empty_reply` call. The driver applies a valid answer and the same turn continues;
a dialog it cannot parse or cannot verify on screen stops with `needs_input`.

Each verified answer journals a `feedback` event with kind `dialog`, outcome
`answered`, the accepted turn count and its simulated user call IDs. Its `follow_up_id` is
the hint's follow-up, or `dialog` when there is none. Recording does not move
`follow_up_position`. Without done checks the capture keeps `feedback` None unless a
dialog was answered; then it holds a `FeedbackProgress` with no follow-ups, position 0 and
the dialog events.

### Screen answers

When a turn stops on a Claude AskUserQuestion or Codex `request_user_input`
screen that the driver cannot parse (`DriverSession.screen()` is not `None`; the
allow-list is in drivers.md), the runner enters a screen loop instead of stopping.
Any other unrecognised screen, and every Droid screen, stops with `needs_input`.
Each step sends one simulated user
request with `SimulatedUserInput.screen` (the raw screen, trailing whitespace trimmed;
when the request exceeds `max_input_bytes` only the bottom lines that fit are
kept), the voice, the dialogue so far and the same `if_asked` as a selection
dialog, under `SCREEN_INSTRUCTION`, which carries the same no-invention and menu rules
(never pick an option that adds something unknown; when the screen offers a way to type,
such as a text field or a "Type something" or "Other" row, move to it and type the answer
if no option fits what it knows about the question exactly, and when an option fits only
part of that tick matching option(s) and type only what is not already ticked (never
repeating a ticked option) on a multi-select screen, or type the whole answer on a
single-select screen; pick the closest option only
when the screen offers no way to type at all). Only these requests carry the screen fields in
the Codex/Claude output schema; a selection dialog's schema keeps `choices` and is narrowed
as described above, and plain requests (ordinary replies, nudges and single-select text menus sent to
built-in model roles) omit both `choices` and the screen fields so the entire answer goes
in `text`. The
decision returns `screen_kind` (`question`, `approval` or `busy`), for a question
exactly one `screen_action` (`{"key": ...}` or `{"text": ...}`, no control
characters, no leading `/`, `!` or `$`, at most 2000 characters) and `screen_target`
(the option or answer it is working toward). A question is a `reply` with empty
text and choices; `approval` and `busy` are a `stop` without an action. Text whose
first non-space character is a digit is rejected, because Claude types text as
keystrokes and a digit there selects an option. Anything else is a failed
`invalid_screen_answer` call, retried once, then `role_error`. The three fields
are dropped from serialization when absent.

Mode and permission prompts are kept from the simulated user by the allow-list: such a
prompt does not carry the question-tool chrome, so it never enters the loop. Two
backstops sit behind it. The normalised `permission_like` wording check rejects a
qualifying screen that also shows permission or mode wording. The option guard
refuses any `Enter`, `Space` or digit whose chosen option or target names a mode
or permission choice from its fixed vocabulary, whatever the simulated user judged; it
does not recognise every such option (one-shot "Yes"/"Allow" rows or session
grants, for example). A refusal stops with `needs_input` and an `approval`
observation (`SCREEN_ACTION_REFUSED`).

The driver applies one action per call (`act`) to the screen the simulated user saw;
if the screen changed while the simulated user was deciding, nothing is sent and the
loop asks again with the new screen. `busy` waits for the screen to change or the
turn to end (`await_change`), bounded by `SCREEN_WAIT_SECONDS` (60 s) in total per
screen; on expiry the loop stops with `needs_input` (`SCREEN_WAIT_EXPIRED`).
`approval` stops with `needs_input` and an `approval` observation; no key is sent.
An agent that has exited stops as `exited` before any request or key. The loop
ends when the screen no longer qualifies (the composer never does): the turn then
continues as usual, or a parsed question takes the selection-dialog path.

Screens are told apart by `screen_identity`, the normalised lines other than
option, marker and typed-answer rows, so moving the highlight or typing keeps a
screen while a new question starts another. Each screen gets `SCREEN_ACTIONS` (8)
actions and `SCREEN_WAITS` (4) busy waits, and the whole loop at most
`SCREEN_STEPS` (32) steps; exceeding either stops with `needs_input`. Each step
journals a `screen-step` event (call ID, kind, action, target, resulting state and
reason). A screen left after at least one sent key records its own `dialog`
`answered` feedback event with that screen's simulated user call IDs, like a selection
dialog, as soon as the next screen appears, even if that one is then judged an
approval; leaving through cancellation, timeout, agent exit or a lost key
acknowledgement records none, and a lost acknowledgement stops with `needs_input`.
Screen decisions never count as simulated user exchanges for mentioned credit, answered or
not. Calls count against the simulated user budget as usual. Screens that appear before
Enter was sent, or at startup, still stop as before.

## Durable recovery and grading integration

`run_bench`, `run_status` and `load_capture` in `runner.py` are reusable
services. `benches.py` supplies validate/create/load/expand services; `bench_file.py` reads
and writes `benches/NAME.json` (`BenchFile`), which `bench_cli.py` freezes into a bench. Runner
state is in `runner_models.py`, and `ExecutionJournal` in `runner_state.py` owns
transitions through reserved → preparing → launching → interacting → stopping →
captured. It always replays durable events, including events ahead of a checkpoint.
A stable run lock is acquired before the store native lock. Both remain held
through execution, cleanup and capture. `bench run`'s launch checks hold the store
native lock too, so `clean` never prunes a launch check in progress.

Before execution, the native-lock holder reconciles recorded ownership in every
run in the store. Other run locks are acquired nonblocking; contention refuses
the operation instead of waiting with the native lock held. Status remains a
read-only journal view. Recovery uses only durable run/process identities before
loading benchmark dependencies, so corrupt frozen inputs cannot prevent recorded
writers from being stopped. Dependency failures remain journaled and block new
agent calls; stopped invalid attempts can be graded as not counted.

A launch intent saves the attempt, workspace/runtime/session, exact LaunchPlan and the
terminal process's identity before agent launch. Each submission saves its driver ID, prompt hash and
pre-submit cursor before typing. Call intents precede external role calls.
The driver reconciles ambiguous Enter delivery against native acceptance without
resending. Accepted turns and delivery attempts are distinct observations.

Resume preserves captured attempts and marks active interrupted attempts. It
stops only recorded PID/creation-time identities, drains retained native logs and
captures the remaining evidence. It does not relaunch an interrupted agent or
repeat an ambiguous role call. Recovery durations may be unknown and its
interaction coverage is explicitly partial. A terminal launch whose ownership
was never observed, or whose terminal process died while starting an agent whose identity was
never recorded, remains an unresolved cleanup failure; automatic continuation
is refused. Explicit `--retry TRIAL_ID` creates another retained attempt and never
erases the prior attempt's possible spending. Unstarted trials can continue after
reconciliation. Resume pins execution options except the runtime root, which
follows the store when it moves (see [moved stores](storage.md#moved-stores)), and
rejects a conflicting bench.

Fresh `ownership-reconciled` events determine whether later execution is safe.
They preserve historical capture cleanup failures and grading exclusions; they
do not rewrite an earlier capture into counted evidence. A newly recorded setup,
agent or role/grader process invalidates earlier cleanup success. Setup
commands publish discovered descendants in batches during polling (at most one
batch per second) and cleanup, so observed children remain recoverable after
their direct parent exits; see storage.md for the ownership event format. Unknown launch
ownership and newly unresolved writers still block continuation.

The `capture` object kind holds `CapturedAttempt` and exact blob maps:

- `workspace/` files, symlink targets and executable state; directories are explicit.
- `final.patch`, relative to the starting commit, including untracked files.
- `git/` raw Git metadata and `git-inventory.txt`, separate from reconstructed code.
- `evidence/` terminal/native events (`terminal/`, `recovery-terminal/`), transport
  recordings, setup artifacts and simulated user calls (`simulated-user/`).

Capture rejects special files before opening, never follows symlinks, bounds
files/bytes/depth and records omissions. Frozen exclusions and unselected ignored
files are intentional omissions. Escapes, unsupported content, byte limits and
capture failures make completeness false. Empty directories are retained. Relative
symlinks that resolve to the workspace root, such as `.` or `sub/..`, retain their
exact target bytes and count as complete; escaping or cyclic links remain omissions.
Independent patch generation uses a disposable repository without agent Git
configuration, hooks or filters. External alternates are retained as evidence
but never followed. A successful final turn, stopped writers, complete files and
later grading counting are separate observations.

Grading services can obtain `run_status(...).pending_grading`, load each capture and
restore its files with `saved_files.materialize_files(destination,
capture.workspace.files, blobs, directories=capture.workspace.directories)`.
Supply `store.read_blobs(capture_id)` bytes in `blobs` keyed by blob path, and use
a fresh destination. The batch verifies the complete closure once and hashes each
returned blob, avoiding repeated closure traversal per saved file. `load_capture` validates the domain
identities, hashes, sizes and exact file/reference maps. For the tampered-input cheat check,
retain validation failures as evidence rather than declaring the capture valid.

After cheat checking and grading, the grading service opens `RunStore.open(run_id)`, constructs
`ExecutionJournal(journal)` and saves the selected `AttemptState` through checked,
grading and finished. `capture_id` is immutable across these transitions;
`grading_id` names the retained result object. Its service must validate its own
grading objects before saving the result ID. `advanced run --resume` skips all those
stages, and pending grading excludes finished attempts. These transitions
require no agent or simulated user call. The journal remains the source of truth;
checkpoint/result files are derived snapshots.
