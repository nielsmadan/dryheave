# Native terminal and event drivers

`drivers/` provides a persistent terminal owner, incremental native-event sources,
submission transactions, usage attribution and separate cleanup observations.
It does not acquire run/store locks, launch simulated users, snapshot repositories or
grade tasks. The runner must acquire its run lock followed by the store native
lock and persist attempt/launch identity before constructing a native session.

## Public seams

- `drivers.tui_test.TuiTestTerminal(runtime, limits=...)` implements
  `drivers.base.Terminal`: `start(plan, environment)`, `state()`, `paste(text)`,
  `enter()` and `close()`. Always use it in one Python process and a `with`
  context for its entire lifetime. A forked process cannot send further input.
- `drivers.log_source.NativeLogSource(log_root, agent, artifacts, limits)` must
  be constructed **before launch**. It excludes existing JSONL files and tracks
  new files by device/inode, byte offset, line and event sequence. `poll()` returns
  new native events; `cursor()` is a persisted submission boundary. Codex logs
  normally appear beneath the owned `CODEX_HOME/sessions`; Claude logs beneath
  the owned `CLAUDE_CONFIG_DIR/projects`; Pi logs directly beneath the owned
  `PI_CODING_AGENT_SESSION_DIR` (created at startup). Supply only the owned
  native log root.
  Parent history copied into a forked Codex subagent rollout (records before
  `subagent_history_start_ordinal`) is retained as raw evidence and still counts
  toward the byte limit, but it is not parsed and does not count toward the
  record or event limits.
- `drivers.artifacts.ArtifactWriter(new_directory, max_bytes)` retains bounded
  JSON observations and raw native JSONL bytes with private file modes. Use a
  separate directory from the transport runtime. Artifacts are potentially
  sensitive operator evidence and must not enter default portable exports.
- `drivers.session.DriverSession(terminal, source, artifacts, agent=..., limits=...)`
  owns the exchange in a `with` context. `start(plan, environment)` waits for the
  composer or returns a typed blocker. `prepare(text)` persists an immutable
  `Submission` containing ID, normalized text hash and pre-submit cursor;
  `deliver(submission)` attempts delivery once and waits for completion.
  `reconcile(wait=False)` observes the existing attempt without typing again.
  `close()` returns a separate `CleanupReport`, and is idempotent.
- `session.launch` keeps requested argv/profile/cwd separate from observed native
  session/version/model/effort/cwd. Effective permissions remain unknown.
  `session.events` contains bounded native tool/dialogue/lifecycle evidence.
  `session.usage_snapshot()` returns attributable and unattributed records, the
  observed session graph, missing usage nodes and explicitly partial coverage.
- `session.stalls` (`drivers.stalls.StallTracker`) tracks open native tool calls
  per thread without affecting turn completion, timeouts or grading. A tool call
  counts as standing still once it has been open for 10 minutes (`STALL_SECONDS`)
  and its own thread has had no new native log event in that time; events in other
  threads and changing terminal screens do not count as progress. A long-running
  test command that writes no new native log event is reported too, which is why
  the feature only reports and never ends, nudges or changes an attempt.
  - Matching uses explicit tool call IDs only: Claude `tool_use.id` with
    `tool_result.tool_use_id`, Codex `function_call`/`custom_tool_call`
    `call_id` with `function_call_output`/`custom_tool_call_output` `call_id`,
    and Pi `toolCall.id` with `toolResult.toolCallId`.
    Calls without an ID are ignored rather than guessed. An `aborted` event
    (closing that turn when `turn_id` is set, else the thread) or a `completed`
    event with a matching `turn_id` closes open calls.
  - Calls that only wait for the user (`AskUserQuestion`, `request_user_input`)
    are ignored. Calls that wait for a subagent (`Agent`, `wait`, `spawn_agent`)
    are not reported while an unfinished descendant below them is making progress
    or has an open call of its own (so only the subagent's own command is named,
    including at a time limit); if a descendant is quiet without an open call,
    the wait call is reported with the subagent's name (only descendants that
    had an event since that wait call opened, unless the call names explicit
    target IDs).
  - Actor attribution uses the subagent `agent_name`, `agent_type` and
    `parent_session_id` metadata recorded by the Claude and Codex adapters, falling
    back to `thread_id` when a name has not been observed. For foreground Claude
    subagents whose `Agent` `tool_result` has not returned yet, the adapter emits
    the SHA-256 digest of the sidechain's first user text message
    (`agent_prompt_sha256`), and `StallTracker` matches it against open `Agent`
    calls' `prompt` in the parent thread: exactly one match supplies
    `subagent_type` and `name` (else `description`), while zero or multiple
    matches keep the ID. Nested subagents whose logs only carry the root
    `sessionId` still keep their ID when no root `Agent` call matches.
  - A shell command Claude moved to the background (`backgroundTaskId` alongside
    numeric `timedOutAfterMs`) stays open in `StallTracker` across its
    `tool_result` and turn completion until its finish notification or `TaskStop`
    arrives, so it is still reported once if it stands still.
  - Each call is reported at most once during the run (`on_stall`). If it finishes
    later, its record switches to `status: "finished"` with its final
    `duration_seconds`.
  - `pause_stalls()` / `resume_stalls()` shift tracked timestamps forward by
    done-check wall time so done checks do not count as standing still.
  - `stall_snapshot(at_timeout=...)` returns reported calls and, when
    `at_timeout` is true, any call still open at the time limit even if it had
    not reached 10 minutes yet (`at_timeout: true`, `reported_after_seconds`
    omitted). No new stall reports fire during `close()`, though final drained
    log events still update finished durations.
  - Command previews (`drivers.stalls.sanitize_command`) collapse whitespace,
    strip control characters, reuse `profile_security.redact_text` and
    `profile_security.relative_paths` (shared with `judges.py`), and truncate
    to `COMMAND_DISPLAY_CHARS` (240) with `…`.
- `drivers.fake.FakeTerminal` and `FakeEventSource` implement the same seams with
  deterministic screens/event batches and injected partial/ambiguous delivery.
  Fake launch observations identify `transport="fake"`; they are offline evidence.

The source, terminal and driver should share the same `DriverLimits`. Defaults are
180 seconds total, five seconds per transport command (15 more for starting the terminal
process), 4000 polling operations,
16 MiB native logs, 20,000 events/observed process identities, 256 simultaneously
owned processes, 256 scanned log entries, depth 12, 32,000 input bytes, 1 MiB per
command response and 64 MiB per artifact writer/transport directory. The transport
also has a watchdog for lifetime and recording growth when the caller stops
polling. Limits are finite and validated. Kernel scheduling may delay watchdog
reaction; these bounds are not a native host security sandbox.

`launch_environment(plan, inherited)` remains the profile-owned environment
projection. Pass its result directly to `terminal.start`; the transport adds only
its explicitly owned `TUI_TEST_HOME`. It preserves the exact `LaunchPlan.argv`
and cwd, including an explicit shell launcher. It adds no permission bypass
beyond what the plan's argv already holds, and no silent HOME relocation.
Materialization and driver readiness do not establish model authentication, full
profile fidelity or successful task completion.

## Delivery and native completion

Conversation input normalizes CRLF/CR to LF and trims outer whitespace, matching
the pinned Codex composer. Control bytes and generated native command/skill
prefixes `/`, `!` and `$` are rejected. The explicit `curated-native-command`
submission policy allows selected curator commands but grants no simulated user
authority; it must be recorded by the runner. The simulated user still needs its own
bounded reply/criterion validation in the later role service.

The transport sends bracketed paste as one `type` request, then the driver polls
the composer before pressing Enter. Short multiline content must match the
visible composer projection, preserving paragraph breaks and accounting for
word/hard wrapping at the configured terminal width; large Codex pastes use the
exact character-count placeholder. Cursor rows bound the input span when known.
Neither a placeholder nor a terminal echo establishes accepted content. Unknown
composer content, failed paste verification, image-path attachment behavior or
unrecognized layouts stop without Enter. Codex's `›` and Ultra `»` prompt markers
are supported. Its exact empty placeholders are recognized only with a cursor
at the empty input position, avoiding confusion with user text containing the
same words. A delayed render is polled within the command/lifetime limits.

Each `type` command may take `command_seconds` plus 0.05 seconds per typed
character, bounded by the terminal lifetime; key presses keep `command_seconds`.
A `type` or Shift+Enter that loses its acknowledgement has submitted nothing, so
the driver reads the composer instead of failing: an exact match continues to
Enter; anything else is cleared with Ctrl+U (Pi deletes to column 0 and joins
lines on subsequent presses at column 0; Ctrl+C is avoided because two presses
within 500 ms exit Pi), pressed until the composer reads
empty (Claude 2.1.296 kills one wrapped row, then its newline, per press), and
the whole prompt is retyped once. A composer that still does not match, or does
not clear, stops as `partial_input` without Enter. Screen reads that lose their
acknowledgement while the composer is verified count as unread polls.

An Enter timeout, rejected acknowledgement or malformed response is ambiguous.
The driver reconciles native logs and never resends that submission. Accepted
turns have a separate count from attempted deliveries. A partial or unknown
delivery remains unresolved; the caller cannot turn it into a fresh attempt by
calling `deliver` again. New attempts belong to the runner's explicit retry policy.

Codex 0.153.4 can defer new rollout creation until its first turn. Startup therefore
permits a ready composer before a session ID exists. The initial submission stores
an empty cursor/root identity; later metadata must identify one fresh root session
with the requested cwd. Subsequent submissions pin that identity. Preexisting
files, assistant text, stale user echoes, child sessions and unrelated turn
completions cannot establish success. The driver requires a new accepted user
event with matching normalized text and a started/completed lifecycle pair for
the same root turn. Queued user events may precede their own `task_started`.
Cancellation is distinct from completion. A completed assistant turn ending in
`?` is surfaced as an ordinary question heuristic for the simulated user; semantic
task completion belongs to the runner. Codex has no background-task tracking:
the driver takes `task_complete` as the end of the turn and does not wait for
subagents the turn started, so a Codex `$code-review` step that spawns subagents
can be observed as done early. The 0.162.1 rollouts seen so far keep compaction
inside the turn.

Claude is fixture-tested only. Human acceptance needs a UUID and excludes
tool-result, meta and sidechain user records. Assistant events retain parent UUID
lineage; completion requires linked `end_turn`/`stop_sequence` followed by the
native `turn_duration` lifecycle marker. Tool stops, missing lineage and hook
continuation remain unresolved. Auto-compaction mid-turn writes a
`compact_boundary` system record with a null `parentUuid`; it joins the turn of
its `logicalParentUuid`, or the current turn when that UUID is not yet known
(2.1.296 points it at a record written after the boundary). The following
`isCompactSummary`/`isVisibleInTranscriptOnly` user record continues that turn
and is never human acceptance. Hook metadata is retained and invalidates a
pending completion until later native evidence establishes another terminal
response. This deliberately conservative contract can stop unsupported Claude
versions rather than claiming their turns completed.

Background agents and shell commands Claude moved to the background also hold
completion. Claude 2.1.2xx records a background launch as the tool result's
`toolUseResult`: `isAsync: true` with `agentId` for Agent, `resumedAgentId` for a
SendMessage resume, `backgroundTaskId` for Bash, and `taskId` with `timeoutMs`
for Monitor. A Bash result that also carries numeric `timedOutAfterMs` (and
optionally `backgroundLimitMs`, defaulting to 30 minutes) marks a command Claude
itself moved to the background; a Bash result with only `backgroundTaskId` was
started in the background on purpose. A TaskStop result (`task_id` with
`task_type`) ends that task. When a task finishes during a turn, Claude records a
`queued_command` attachment whose `commandMode` is `task-notification`. After a turn
end it instead writes a non-meta user record of `<task-notification>` blocks
(`origin.kind` `task-notification`) parented on the `turn_duration` record, then
continues without user input. A block names one or more `<task-id>` tags, usually
its launching `<tool-use-id>`, and a `<status>`. Only a terminal status
(`completed`, `failed`, `killed` or `stopped`) finishes the listed tasks; Monitor
events carry no status and finish nothing.

A `turn_duration` record's `pendingBackgroundAgentCount` decides whether the turn
is held for background agents: an integer holds it only while greater than zero.
Older records without the field fall back to the adapter's tracked Agent launches
that no notification or TaskStop has finished. Moved shell commands hold the turn
separately (even when `pendingBackgroundAgentCount` is 0), for both the main
agent and subagents, and a command moved inside a subagent keeps holding the main
agent's turn after the subagent ends. Each moved command's hold ends on its
terminal notification, on TaskStop, on a new human turn, or when
`backgroundLimitMs` expires (30 minutes when missing or non-positive).
`DriverSession` tracks moved commands across log files and holds a premature main
`completed` event until no moved commands remain; a continuing
(non-`queueTranscriptOnly`) root notification drops that parked completion so the
driver waits for the next `turn_duration`. If the agent's time limit is reached
while nothing but moved commands hold the turn, `DriverSession` releases the hold
slightly before the deadline (`min(1 s, 10 * poll_seconds, 0.1 * duration_seconds)`)
with `completed_at_limit` set so the runner's done check can start while the
driver, runner and terminal watchdog clocks are still running. Time spent in a
hold counts as agent time.

When a subagent's moved command finishes after the subagent has stopped, Claude
2.1.355 writes the command's terminal notification as an `isSidechain`, `isMeta`
user record in the subagent's own log (starting with a system-notification note
before `<task-notification>`), while the main log records only `queue-operation`
entries; the subagent resumes, and the main log later receives a second agent
`<task-notification>` and `turn_duration`. The adapter reads such sidechain
notifications without changing the subagent's turn or counting as human input,
so the moved command closes in `StallTracker`. If the main turn already had a
parked completion, `DriverSession` does not release it right away: it waits
for the main agent's next completion, bounded by what remains of that command's
limit and the agent's time limit. If the subagent's command finishes before the
main agent completes, nothing is parked and no extra wait starts.

Commands started in the background on purpose (`backgroundTaskId` without
`timedOutAfterMs`) and Monitor tasks never hold a turn, since Claude does not wait
for them; a dev server started in the background on purpose leaves the turn free
to complete. As a known limit, an agent that waits for a command it put in the
background on purpose is still judged too early. A new human turn clears every
tracked task. Notification records are never human acceptance: they and the
continuation they start stay in the turn they are parented on, so a turn held for
background agents completes once Claude ends a turn with no agents pending, or
reaches the driver timeout. Claude 2.1.300 hands a finished subagent's report back
as an `isMeta` peer message (`origin.kind: "peer"`) that Claude answers inside the
held turn, and then records the agent's `<task-notification>` with
`queueTranscriptOnly: true`, which Claude never answers, so no further
`turn_duration` arrives. Such a notification finishes its tasks and, once the agents
the held turn's `pendingBackgroundAgentCount` reported and every tracked agent and
moved command are finished, completes the held turn itself. A notification with no
tracked parent and no tracked task belongs to no turn.

Curated Claude slash commands are typed like other Claude input. Claude 2.1.296
shows its command menu above the composer, highlighting one `❯ /name` entry, and
closes it once arguments are typed. Claude 2.1.300 can put up to three blank or
unindented status lines (such as a plugin's `● no phase yet` widget) between the menu
and the composer's top rule; across that gap only a highlighted entry whose name looks
like a command (`/name` or `/plugin:name`) counts as the menu, so indented transcript
paths are not mistaken for one. Enter is sent only when the highlighted entry is
exactly the typed name, or when the menu is closed and the command has arguments; an
unmatched or differently highlighted menu stops as `partial_input`. Escape is never
sent. Claude records the command as a user record of `<command-message>`,
`<command-name>` and optional `<command-args>` tags, accepted as `/name args`; the
expanded skill text follows as an `isMeta` user record in the same turn. A curated
local command that produces no model turn is instead followed by a non-meta
`<local-command-stdout>` (or `<local-command-stderr>`) user record parented on the
command; that record completes the command's own turn with its text as the
assistant text, rather than starting a new human turn. The bench launch check
probes slash follow-ups only when the caller says follow-ups are enabled, and types each
offered follow-up command name and full text, then clears it unsent.

Codex receives a slash follow-up as the skill mention `$name args`
(`dialogs.delivered_prompt` rewrites it), under the same `curated-native-command` policy (the conversation policy still rejects `$`).
Codex has no command-menu check: Enter is sent only once the composer shows exactly
the typed text, and acceptance expects a `UserMessage` whose text is the typed text.
No recorded 0.162.1 `$` turn confirms that yet, and a skill-mention popup that takes
Enter without changing the composer text would not be detected.
The launch check types the `$name` form for Codex variants and clears it unsent,
since submitting would start a paid review turn. It therefore cannot show that
Enter submits the mention; the first real trial's review step is the first
evidence.

Native Codex logs omit approval, request-user-input and MCP elicitation dialogs.
Pinned terminal anchors therefore distinguish `approval`, `structured_input` and
`unsupported` observations; auth/trust/hooks/permission dialogs never become
ordinary simulated user questions. Approval and unsupported states stop for caller
policy; Codex `structured_input` and unrecognized dialogs can instead be answered
through the screen seam below. Unknown UI or missing completion
reaches a bounded visible blocker/timeout. Terminal exit code `0` means exited,
never still running. Terminal readiness/silence is not model completion.

Codex's startup trust screen is pinned to both its older anchor ("Do you trust
the contents of this directory?") and 0.162.1's ("Trust this folder?", with
"Trust and continue" / "Open restricted" options); both are `approval`
observations the simulated user never answers.

Claude 2.1.296 startup prompts ("Accessing workspace:" folder trust and "Allow
external CLAUDE.md file imports?") render unnumbered `❯` option lists with an
"Enter to confirm · Esc to cancel" footer. They are `approval` observations, so a
run stops with `needs_input` before any simulated user call. So is 2.1.355's
"Trust this repository?" prompt. That version asks it for the repository around a
folder that is not one itself, even when the folder is trusted, so the bench launch
check runs in an empty repository of its own. Any other unnumbered
Claude list with that footer is `unsupported`, never a composer.

## Claude question dialogs

Claude's AskUserQuestion dialog is the one `structured_input` the driver answers.
`dialogs.question_dialog(screen)` parses it into a `QuestionDialog`: question
text, rows (`option`, the free-text `text` row, and the multi-select `submit`
row), the focused row, checkbox state and the multi-select flag. The layout is
taken from the 2.1.296 bundled UI source, read statically and never observed
live: a rule, a tab bar of `☐`/`☒` headers (`← … ✔ Submit →` for several
questions or multi-select), the question, rows `❯ N. Label` with an indented
description line (multi-select rows read `N. [✔] Label`), a final
`Type something.` row, a `Next`/`Submit` row for multi-select, then a rule,
`N. Chat about this` and the footer `Enter to select · … · Esc to cancel` as the
last line. Options are located by column relative to the chat row, so unnumbered
lists also parse. A trailing committed `✔` is not part of a label. A
single-select question whose options carry previews renders side by side: a
30-column option list, a 4-column gap, then a boxed preview and a `Notes:` line,
an unnumbered `Chat about this` row and `n to add notes` in the footer. Options
are read from the left column only, wrapped labels are joined, and the preview
pane is ignored. Anything that does not fit stays unrecognized.
The final "Review your answers" screen parses as a `review` dialog with
`Submit answers`/`Cancel` rows.

The 2.1.355 question menu, recorded live, is matched separately and exactly: a rule
at the left edge, a title, a blank line, the question, numbered options with indented
descriptions, a last row `Type something else` that shows typed text in its place, a
blank line and a footer as the last line.

- Title: `Ask · <header>` for one question, or a row of tabs for several, such as
  `Ask  Colour ✔   Days   Submit`. The ticks change while questions are answered and
  are not part of the question's identity.
- Question: lines with a `│` gutter, or a single line indented by two spaces.
- Checkbox rows (`2. [✔] Tuesday`) make it a multi-select question. Below tabs they need
  an unnumbered `Next` or `Submit` row at the end, under an `Ask · <header>` title a
  `Submit` row. Only there, a last row reading just `4. [✔]` is a ticked text row
  without text.
- Footer: it must agree with the focused row.

| Focus | Footer between `↑/↓ to navigate` and `esc to cancel` |
|---|---|
| option, one question | `enter to select` |
| option, below tabs | `←/→ to switch · enter to select` |
| checkbox option, one question | `space to toggle` |
| checkbox option, below tabs | `←/→ to switch · space to toggle` |
| text row | `enter to submit`, with checkboxes `enter to confirm`; both with or without `ctrl+g to edit in <editor>` |
| `Next` or `Submit` | `enter to confirm` |

The review after several questions parses as a `review` dialog when it has the row of
tabs, one `<header>:  <answer>` line per tab in the same order, the rows
`❯ 1. Submit answers` and `2. Cancel`, and the footer of an option below tabs. It counts
as complete only with a tick on every tab.

Not seen live: the text row focused below tabs without checkboxes, whether typing ticks
the text row's checkbox, what follows `Submit` on a single checkbox question, and a
review with an unanswered question. Scroll
arrows, mixed checkboxes or permission wording outside the typed text make the menu
unparsed.

`DriverSession.question()` returns the visible question for Claude, or `None`.
`answer(asked, DialogSelection)` works on the same submission and only
on the question it was given:

- Single select: Up/Down until the screen shows the highlight on the chosen
  row, then Enter.
- Free text: move to the `Type something` (or `Type something else`) row, type the
  single line and wait for the row to show it, then Enter.
- Multi-select: Space on each row whose checkbox differs from the choices,
  waiting for each toggle, then move to the `Submit`/`Next` row and press Enter.
  Typed text whose checkbox stays empty is ticked with one Enter; a ticked row is left
  alone. Before the last Enter the screen must show exactly the chosen ticks and the
  typed text, so a ticked text row that is blank or holds other text is not submitted.

Every key waits up to `command_seconds` for the expected screen. If the screen
does not show it, nothing more is sent and the call returns `unsupported`
(`cancelled` when cancellation was requested). After Enter the driver waits for
the question to change. A following question returns `structured_input`, so
several questions are answered one at a time. A review screen is submitted only
when it reports every question answered. Closure must be seen on two
consecutive screens, and a 2.1.355 menu that still asks the same question counts as
open even when it no longer parses. When the first closed screen arrives after
`command_seconds`, the driver still waits for the confirming one, within the session's
own deadline and poll limit. An answer given below tabs or to a checkbox question is not counted while a menu
that does not parse is still open: the screen goes to the screen answers below, or the
turn stops. Screen answers follow the same rule, so such an answer is recorded only
once a later key closes the menu or leads to a question that parses; a review is still unsent. The turn is then observed as usual through
`reconcile(wait=True)`. `session.answered` counts verified answers. Keys go
through `Terminal.press`, which accepts only `Up`, `Down`, `Space`, `Enter` and
the digits `1`-`9`, and sends them as tui-test key presses (verified against
0.1.2: a digit name sends that one byte); Escape is never sent.

Pi 1.12.0 is verified live against a localhost OpenAI-compatible SSE stub server
with an owned agent directory, session directory and minimal environment.
`drivers.pi.PiAdapter` parses `session`, `model_change`, `thinking_level_change`,
`message` (`user`, `assistant`, `toolResult`, `bashExecution`), `usage`,
`compaction` and `branch_summary` records. `session` emits `session_version`
rather than `cli_version` because Pi's JSONL header stores the session format
version. `stopReason: "stop"` completes the turn, `"aborted"` and `"length"`
emit `aborted`, and `"error"` emits `turn_error` metadata. With Pi's default
auto-retry enabled, an error turn retries before returning to an idle composer;
`DriverSession` waits for `CLOSED_POLLS` consecutive idle empty-composer
non-busy polls after `turn_error` before reporting `error` (so a retry clears
it). Pi renders the composer between two horizontal rules (`─`), wraps at
`screen.cols - 1`, collapses bracketed pastes over 10 lines or 1,000 characters
to `[paste #N +L lines]` / `[paste #N C chars]` (with tabs expanded to four
spaces), scrolls shorter multi-line pastes under a `── ↑ N more ──` top rule,
renders `?/<window>` after compaction until the next response, and shows a
folder-trust prompt (`Trust project folder?` with a trailing rule line) that
stops as `approval`. The no-models warning banner is reported as `unsupported`
only when no model is available (`no-model` in the status line or no active
editor); pre-turn auth/config error banners (`Error: No API key found for `,
`Error: Authentication failed`, `Error: No model selected.`,
`Error: Failed to resolve `) stop as `error` when waiting for acceptance;
unknown dialogs stop as `unsupported` (`needs_input`). Slash-command follow-ups
are not yet enabled for Pi (requires non-bracketed typing, `/skill:name`
mapping and expanded `<skill>` acceptance matching). Pricing matches Pi
observations by `provider/model` when metadata includes `provider`, so a custom
or proxy provider sharing a bare listed model name stays unpriced (`unknown`
cost). Unverified live: real hosted/local model servers, subscription/OAuth
`auth.json` binding and custom extension dialogs.

Usage keeps response/session/thread/root-turn identity, raw categories and source
provenance. Responses deduplicate by identity; cumulative records are marked
superseded only when response records exist for that same thread. Cumulative
series are never summed. Invalid categories and absent usage remain unknown;
unattributed/orphan records are retained separately. The graph and usage coverage
remain partial because native logs do not enumerate every detached agent.

## Screen answers

Some question layouts the parsers do not know reach a model-driven fallback
instead of stopping. The fallback is an allow-list: `dialogs.answerable_screen(agent,
screen)` is true only when all of these hold:

- `dialog()` reports `structured_input` or the `UNRECOGNIZED` unsupported reason,
  and the screen is not a Claude question `question_dialog` parses, nor a parsed review
  with an unanswered question.
- `question_chrome(agent, text)` finds the agent's own question-tool chrome:
  - Claude (AskUserQuestion): a row reading "Type something.", "Type something" (the
    multi-select placeholder), "Type something else" (2.1.355) or "Chat about this" among the last six visible
    lines, compared after normalisation and with any highlight marker, number,
    checkbox and indentation removed, with no other numbered option row below the
    last such row (so agent text printed above a short permission prompt never
    qualifies); its "Submit answers" row there under a "Review your answers" title; or the
    2.1.355 question menu described below.
  - Codex (`request_user_input`, wording from the 0.162.1 binary): a
    `Question N/M` header line, and in the last two visible lines a footer with a
    `<key> to submit answer` or `<key> to submit all` hint.
  - Pi and Droid: no question tool is known, so their screens never qualify.
- `permission_like(text)` finds no permission or mode wording.

Any other unrecognised screen, including every permission, mode, approval, trust
and tool-call prompt that lacks that chrome, keeps its `unsupported` observation
and stops the turn with `needs_input`. `permission_like` first normalises the text
(`normalized`: NFKC, zero-width characters removed, curly quotes and apostrophes
mapped to ASCII) and matches each line, minus any row marker and number, against
wording pinned from the shipped binaries: "don't ask (me) again", "do not ask again", "what to do
differently", "allow all edits", "grant permissions", trust prompts, "Do you want
to proceed/make/allow/approve/use/download…", "Allow …?", "Allow and …" / "Allow
for this session", "Approve …?", Claude's plan-mode exit ("Ready to code?", "Would
you like to proceed?", "Yes, … auto mode / auto-accept edits / bypass permissions",
"Enter/Exit plan mode?"), `Use skill "…"?`, "Use this skill?",
"Run a dynamic workflow?", and login phrases. It is a second layer behind the allow-list, not a
complete list of permission wording. Anchored approval, trust, startup, auth and
disabled-input screens never qualify. The live Claude 2.1.296 question in
`tests/fixtures/claude-2.1.296-fix-scope.txt` qualifies: its `☐` tab line sits
one column right of the question body, which `question_dialog` rejects, and it
shows the "Type something." and "Chat about this" rows. A 2.1.355 question menu
that `question_dialog` does not parse also qualifies. Typed text replaces its
"Type something else" row, so a menu title (`Ask · …` or tabs) directly under the last
rule counts as chrome too, together with a footer reading "↑/↓ to navigate · … esc to
cancel", or a `│` question line and a footer reading "enter to … esc to cancel". Such a
title with any other footer makes `dialog()` report `UNRECOGNIZED`, whatever row has the
focus, so the turn stops instead of waiting for its deadline. The same version's
"Do you want to proceed?" prompt, with the footer `tab to amend · esc to cancel`, is `approval`.

`DriverSession.screen()` returns the current screen when it qualifies, else `None`.
A screen that `composer_ready()` classifies as the composer (a Claude `❯` row
directly under a rule, or a Codex composer row followed by `? for shortcuts` or a
context-left line) never qualifies, and `prepare()` clears the footer remembered
from the previous turn's screen.

`act(ScreenAction, shown, target)` applies one action: a key (`Up`, `Down`, `Space`,
`Enter`, `1`-`9`) or one bounded line of text typed with `paste`. It re-reads the
screen and sends nothing when the screen no longer qualifies, when the agent has
exited (an `exited` observation, or the completed turn), or when the normalised
screen differs from `shown`, the text the simulated user judged; the stale case records
a `screen-stale` artifact and returns the new screen's classification so the
caller can ask again. Before `Enter`, `Space` or a digit, `escalation()` reads the
option the key would choose (the highlighted row and its continuation lines, the
row numbered by the digit, and for `Enter` any checked row) and the action's
`target`; if either names a mode or permission choice ("auto mode", "auto-accept",
"accept edits", "bypass", "don't ask again", "always allow", "allow all", "allow
and", "and allow", "trust", "dangerously", "skip permissions", "yolo", and the bare
words "allow", "deny" and "approve", matched
case-insensitively after normalisation) no key is sent, a `screen-refused`
artifact is recorded and the result is an `approval` observation with
`SCREEN_ACTION_REFUSED`. This guard is independent of `permission_like` and is a
backstop: its vocabulary does not cover every mode or permission option (one-shot
"Yes" rows, for example), so the
allow-list is what keeps those prompts away from the simulated user. After a
sent action it waits up to `command_seconds` for the screen to change and then
read the same on two polls, records `screen-intent` (screen before, action) and
`screen-result` (changed flag, screen after; both the last 8000 characters)
artifacts, counts the action in `screen_actions`, and returns the classification
of the new screen: `exited` when the agent has exited, the dialog observation
while one is shown, an `unsupported` `UNRECOGNIZED` observation while the screen
keeps the footer it had when it qualified (Codex's free-text question stops parsing
once text is typed), otherwise `reconcile()` without waiting, so the caller can
account for the closed screen before observing the rest of the turn with
`reconcile(wait=True)`. `await_change(text, until)` waits within the driver deadline
and the monotonic `until` for the screen to differ or the turn to end, with the same
classification; reaching `until` on an unchanged screen returns `unsupported` with
`SCREEN_WAIT_EXPIRED`. A lost key acknowledgement returns `unsupported` with the
screen state unknown. `exit_observation(screen)` gives the completed turn or an
`exited` observation for an exited agent.

## Transport protocol and cleanup

The terminal is held by the pinned `tui-test` Python package, inside a child process
that `TuiTestTerminal` starts for each terminal
([decision 0007](../decisions/0007-tui-test-package.md)):

- `drivers.terminal_child` is that process. It imports `tui_test`, runs the agent and
  answers requests. It starts with a default `PATH` and dryheave's own import path
  (`PYTHONPATH`, with `python -P` so the runtime folder is never searched), loads the
  native library, then replaces its environment with the plan's (plus `TUI_TEST_HOME`)
  before launching the agent, because the library passes its own environment on.
- `drivers.terminal_protocol` has one model per request, which names its operation and
  arguments; both ends use it. The child refuses a request that does not fit.
- `drivers.terminal_link.TerminalLink` is dryheave's end. It writes one JSON line per
  request (`{id,operation,arguments}`) and reads one per reply (`{id,ok,data}` or
  `{id,ok:false,error:{kind,message}}`). Operations are `prepare`, `run`, `state`, `type`,
  `press` and `close`. A request has a time limit for writing and reading; a reply that
  comes too late is dropped by its `id`. A request ends as `answered`, `refused` (the
  terminal reported an error), `timeout`, `ended` (the child is gone), `output_limit` (a
  reply over `max_command_bytes`), `malformed` or `unsent` (it could not be written, so the
  agent got nothing). After any of the last four the link is unusable and later requests are
  `unsent` with the first reason. Typed text and screen reads then fail as a plain
  `TransportError`; Enter, dialog keys and Ctrl+U always count as uncertain delivery.

`TuiTestTerminal` records `launch-intent` with the child's identity before it asks for
anything, and `launch-observed` once the agent runs. The attempt's `launch` is the intent
until then, so a stored `launch` alone does not prove that an agent ran. `prepare` loads the library and must report a 0.1.x release from 0.1.0 (`tui_test_release.supported_tui_test`),
which is recorded as `transport_version`; a minor release before 1.0 may change the API.
`runtime` must be a new owned directory with an absolute path of at most 70 bytes, which
keeps room for Unix sockets of a tui-test that an agent starts itself. Every session keeps
its asciicast under `recordings/` and a trace bundle under `traces/`, and the child's
stderr goes to `terminal-stderr.log`. Each request except cleanup is kept as a `command`
artifact with its operation, outcome and reply; the arguments of `run` hold the agent's
environment and are never recorded. Screens contain nullable integer `exited`; `null` is
running. Use a different runtime for every attempt and profile.

The child ends the agent's process tree by itself when its request pipe closes, which
happens however dryheave ends, SIGKILL included, and on SIGTERM. It closes the terminal,
which finishes the recording and trace, then terminates and kills what is left, within
`cleanup_seconds`. It rescans the tree once a second and learns the
processes dryheave has seen with each `state` request. A process that detached from the tree
before either scan saw it is not covered. It leaves two files in the runtime for a
later recovery: `terminal-launching` just before it starts the agent, and `terminal-ended`
(`closed` or `unfinished`) once the whole tree is gone.

`close()` asks the child to close the terminal, closes the pipe, waits for the child to end
the tree and exit, and then stops whatever is left. The report's errors say how the child
ended:

- none: it closed the terminal and stopped the tree.
- `terminal_close_unfinished`: the recording or trace may be incomplete, or a process
  survived the child; `terminal-stderr.log` has the reason for a failed close.
- `terminal_process_died`: it crashed or was killed. The watchdog notices this without a
  request and ends the agent's tree.
- `terminal_close_failed`: it did not exit and was killed with the tree; `terminal_closed` is
  false.

The second and third leave nothing running, so the run continues and is graded; the attempt
itself is not counted, because its capture is incomplete. Recovery after a crash of dryheave
reports them from the two files. If the child died before dryheave saw the agent it was
starting, `launch_ownership_unobserved` is added, `terminal_closed` is false and cleanup
stays unresolved, because that agent may still run.

At a lifetime or artifact limit, or when process tracking fails, dryheave asks the child to
end with SIGTERM, so the recording and trace are still finished, and then stops whatever is
left. `DriverSession.extend_deadline(seconds)` moves both the driver and terminal deadlines so
excluded wall time does not shorten the terminal's lifetime; lifetime expiry raises
`TerminalTimeoutError` so the runner reports `timeout`, distinct from artifact or process
`LimitError` failures.
The child's identity is `LaunchObservation.daemon`, the field that held the tui-test
daemon in earlier runs.

`process_ownership.ProcessOwner` uses pinned **psutil 7.2.2** for portable process
identity and descendant tracking. It is a runtime dependency because
standard-library subprocess groups alone cannot retain detached children after
reparenting. The [versioned psutil documentation](https://psutil.io/7.2/) documents
PID-plus-creation-time identity, safe `is_running`/signal checks, and the way
`children()` loses descendants after intermediate parents disappear. Observed
children are retained independently before this happens. Only owned identities
are signaled. Reused/reaped PIDs are never signaled as old processes.

The owning process closes its owned terminal, then terminates/escalates retained
writers and checks survivors. The bounded command helper owns and reaps its
direct subprocesses and drains their pipes; process tracking deliberately does
not compete with `Popen.wait()` to reap those children. The driver drains remaining
native logs only after cleanup. A successful tui-test close by itself does not
prove a detached child stopped. Tests include a real bounded Python writer that
survives parent exit, plus deterministic PID mismatch and limit failures.

`CleanupReport` separates terminal closure, known-writer stop confirmation, log
drain, survivors and errors from turn completion. Any cleanup failure must make
comparison/grading not counted. Native coverage is always `partial-native`:
descendants that detach between scans can remain unobserved. SIGINT/exception
unwinding and cancellation must exit the session context; the runner owns SIGTERM
handling and recovery journals. After an uncatchable crash of dryheave the terminal
process cleans up on its own, as described above, without a `CleanupReport`; the runner
still reconciles the recorded identities as interrupted on the next run.

## Opaque runtime auth binding

`drivers.auth.RuntimeBindings(plan, inherited)` is an optional explicit context
around the driver context. It binds only frozen runtime-file references, looks up
only their named path variables, and creates the acknowledged `auth.json` symlink
inside the owned config root. It never reads, copies, inventories or logs credential
bytes. Login validity is intentionally unverified. A missing variable is refused
with its name. The binding does not add the source path variable to the
agent's environment, though a live profile's inherited environment still
carries it when the operator set it. A reference with `default_source: "codex-home"`, whatever its variable is
named, resolves through `runtime_file_source(reference, inherited)`: the
variable's value, or `auth.json` under the Codex home when it is unset. The
Codex home comes from `filesystem.configured_directory`, the same rule
`live_config.live_source` uses (`$CODEX_HOME`, else `~/.codex`). A leading `~/`
expands against `HOME` from `inherited`, as Codex itself does; without `HOME`, a
path that needs it is refused. A relative or `~user/` value and a path that does
not exist are refused. `profile_models.codex_auth_reference()` builds bench's
`CODEX_AUTH_FILE` (`codex_policy.CODEX_AUTH_VARIABLE`) reference with this
default; setup's `--auth-file-env` references have none. `check_codex_auth`
runs the same resolution as a pre-run check. Neither writes the default into
`inherited` or `os.environ`.

Exit removes only the symlink with the recorded filesystem identity. A replaced
binding is preserved and reported as `runtime_binding_replaced`; do not delete
unknown replacement content as cleanup. `dryheave clean` later removes every
`auth.json` and `.credentials.json` left in the profile, replaced or not. Codex
may write through a binding during token refresh, as acknowledged in the frozen
profile. Tests use only nonexistent or synthetic fixture paths. This task never
bound the user's actual credentials.

## Non-model transport smoke

This API runs only a bounded Python raw-terminal receiver. It verifies exact
bracketed paste bytes for a leading hyphen, newline and Unicode, then terminal
exit and owned cleanup. It does not launch an agent or consume model usage.
Use a new short ignored directory on every invocation:

```sh
UV_CACHE_DIR=.cache/uv TMPDIR=.cache/tmp uv run python - <<'PY'
from pathlib import Path
from dryheave.drivers.smoke import smoke_transport

result = smoke_transport(Path('.cache/transport-smoke'))
print(result.model_dump_json(indent=2))
PY
```

The implementation is `src/dryheave/drivers/smoke.py`; its receiver script and
recordings stay under the supplied runtime. `logs_drained` is false in this
transport-only smoke because no native agent-log adapter ran. The integration suite
runs the same smoke without a tui-test on PATH.
