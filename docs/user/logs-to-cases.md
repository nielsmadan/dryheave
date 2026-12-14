# Turn session logs into cases and a user voice

Initialize a dedicated benchmark workspace (init installs the packaged skills
there) and explicitly select source logs. Source logs and repositories remain read-only.
These commands do not scan agent homes or make model calls.

```sh
dryheave init ./bench
cd bench
dryheave logs find --agent codex --root /explicit/log-directory --json
dryheave logs pick work /explicit/session-one.jsonl /explicit/session-two.jsonl /explicit/session-three.jsonl --agent codex --json
dryheave logs show work --json
dryheave case suggest "Find tasks involving CLI behavior" --set work --name cli-tasks --json
```

`logs find` reads each log under the same bounds as import and reports, per
session, how much of it is the user actually writing: `user_messages` counts
`user_events`, how many are `genuine` conversation, how many are
`harness_injected` wrapper blocks, how many stayed `unclassified`, and the
`genuine_characters` total with the `median_genuine_characters` of those genuine
messages. Sessions are returned richest first — by genuine count, then by total
genuine characters — so a session of ten `continue` messages sorts below one
carrying real paragraphs. Nothing is scored for you; the components are
measurements and the choice stays yours.

Each scanned session also reports the `cwd` and `starting_commit` its log recorded:
the working directory Codex wrote into `session_meta`, and the `git.commit_hash` of the
repository when the session started. Both are `null` when the log records neither.
Neither is inferred or substituted. A Claude log records a branch label but no commit
hash, Droid and Pi logs record no Git metadata at all, and OpenCode records only its
own snapshot hashes, so for all four the `starting_commit` is always `null`. That
recorded starting commit is the join key the commit survey below uses, so such a session can
be selected by path but is never found by `logs for-commit`.

A voice built on one session describes that session. Select several, spanning
different kinds of work, up to the 24 a set holds. A set's membership is
immutable, so widening one means picking a new set with more files.
`--agent claude`, `--agent codex`, `--agent droid`, `--agent pi` and `--agent opencode`
are accepted, for scanning and for selecting. Pass `--root` a log directory you chose:
for Pi, a folder of session `.jsonl` files (Pi writes them under
`~/.pi/agent/sessions`). OpenCode keeps every session in one SQLite database,
`opencode.db` in its data directory (`~/.local/share/opencode` by default); point
`--root` at the folder holding it. Only that folder itself is searched, not its
subfolders. The scan then reports each session as `DATABASE#SESSION_ID`, and that
reference is what `logs pick` and `logs find --file` take as the file. The database
is opened without writing anything beside it, and only its session tables are queried.
Quit OpenCode first: while it has changes not yet written into the database, the read
is refused rather than missing them.

## Start from Git history

Choosing which session to build a case from by reading conversations is guesswork. Commit messages
are curated summaries and the diff shows whether anything verifiable changed, so survey
the repository first and let the commit lead back to its session:

```sh
dryheave logs find-commits --repo /explicit/source-repo --root /explicit/log-directory \
  --agent codex --max-commits 200 --max-candidates 10 --json
dryheave logs for-commit feb4d909 --repo /explicit/source-repo \
  --root /explicit/log-directory --agent codex --json
```

Both commands read the repository read-only through `git log` and `git rev-parse`; they
write nothing and create no objects. `--max-commits` bounds the survey to the newest N
commits reachable from HEAD (default 200, maximum 2,000) and `--max-candidates` bounds
the reported candidates (default 10, maximum 50). The response repeats both bounds.
`--root` and `--agent` go together: `--root` without `--agent` and `--agent` without
`--root` are both refused, and omitting them surveys commits with every candidate's
`join` reported as `not_scanned`.

`logs find-commits` assumes no commit convention. It first measures the repository's own
subjects: the token before a `:` delimiter, with digit runs folded to `#` so
`TICKET-123:` and `TICKET-124:` count as one `ticket-#` scheme. A convention is declared
only when at least 20 commits were sampled, at least 60% of them carry such a token, and
at most 12 tokens cover at least 90% of the prefixed subjects. `convention` reports
`detected`, the measured `prefixed_share`, the inferred `vocabulary` with each token's
count and whether it is bug-indicating, `vocabulary_coverage` and a `reason` naming the
threshold that decided it, so the inference is visible rather than assumed.

Candidate selection then uses the first tier that produces anything, and every candidate
carries the `tier` and the `signal` that selected it:

| Tier | Selection | What the signal shows |
| --- | --- | --- |
| 1 | Bug-indicating members of the detected vocabulary (`fix`, `bugfix`, `hotfix`, and similar) | Which token matched, and the vocabulary it belongs to |
| 2 | Bug-indicating words anywhere in the subject or body, case-insensitive | Which words matched |
| 3 | Change shape alone: fewest files first, then fewest changed lines, at most five files | The file and line counts, and an explicit statement that this is no evidence of a bug fix |

Merge commits are excluded. So are commits touching only documentation or only
configuration: a benchmark case needs a behavior change a hidden verifier can execute,
and a commit that only edits Markdown or a settings file leaves nothing to verify. They
are not dropped silently — `merges_excluded`, `change_class_excluded` and a bounded
`excluded` list report each one with its reason, so a docs-heavy window is visible
instead of looking like an empty repository.

The join uses one datum: a session records the commit hash of the repository when it
started, so for a commit `C` produced in that session, `C`'s parent is the starting commit the
session recorded. Each candidate reports its `parent` and every scanned session whose
recorded starting commit equals it, with that session's `cwd` so the repository can be
confirmed — the cwd is reported, never used to filter, because the same repository is
often checked out in several directories. `join` is one of:

| `join` | Meaning |
| --- | --- |
| `unique` | Exactly one scanned session records that parent as its starting commit. |
| `ambiguous` | Several scanned logs record that parent; the commit cannot be attributed to one of them. Each match repeats the `source_id` and `parent_session_id` its log states, which is how a subagent or resumed rollout shows up where the log records one. |
| `none` | No scanned log records that parent. The commit may be hand-written, or its session deleted, or outside the scanned root. |
| `no_parent` | A root commit, which has no prior state for any session to record. |
| `not_scanned` | No log root was given, so no join was attempted. |

Even a `unique` match is partial: a session records only the starting commit it *started* from,
so the join finds that session's first task, not every commit it produced. The
`join_note` says so on every candidate. Sessions that could not be parsed within the
import bounds are skipped rather than failing the scan, and are counted in
`sessions_skipped` with bounded `skipped` reasons.

`logs for-commit SHA` resolves one remembered commit the same way and hands over to the
unchanged pipeline. It accepts a lowercase hexadecimal SHA of at least seven characters;
branch names and `HEAD` are refused, and a merge commit is refused because it records no
single starting commit. The response reports the full commit, its `parent` and the
matching sessions, and its `next` names the ordinary commands:

```sh
dryheave logs pick from-commit /explicit/session.jsonl --agent codex --json
dryheave case suggest "Fix detected in commit feb4d909" --set from-commit --json
```

The reported parent is a claim from the log, not a verified starting commit. It still has to be
checked against the read-only source repository before `case draft --commit FULL_SHA`,
and today's HEAD is never a substitute.

## Collect, triage, derive

Voice curation runs in three stages. **Collect** candidate sessions with
`logs find` and pin the ones you mean to examine with `logs pick`; that
set is the examined frame, not yet the chosen one. **Triage** each pinned
session — read it, judge what kind of session it is, and record whether it was
chosen or rejected and why. **Derive** the voice from the chosen sessions with
`voice draft` and `voice save`.

```sh
dryheave logs show work --json
dryheave logs triage work --session SESSION_ID \
  --kind feature --grade medium --decision chosen \
  --reason "A two-turn feature request in the parser repository" \
  --expect-revision 1 --json
```

The vocabulary is exactly eight categories, expressed as a kind and, where the
kind has one, a grade on that kind's own scale:

| `--kind` | `--grade` | Category |
| --- | --- | --- |
| `config_change` | none | config change |
| `feature` | `small` / `medium` / `large` | feature small/medium/large |
| `bugfix` | `easy` / `medium` / `hard` | bugfix easy/medium/hard |
| `extraneous` | none | extraneous |

A feature or bugfix without its grade is rejected, and so is a grade from the
other kind's scale or a grade on a kind that has none. Triage is a catalog
mutation like any other: it requires `--expect-revision N`, and re-recording one
session replaces that session's decision while preserving the rest.

`logs triage`, `logs show`, `voice draft`, `voice save` and
`voice show` all return `triage`: each judged session with its `repository`
(the session's recorded `cwd`, or null when the log recorded none), the
`untriaged` list, and a `variety` summary. `variety` counts the examined
`sessions`, how many are `triaged` and `untriaged`, how many were `chosen` and
`rejected`, the `kinds` distribution of the chosen sessions, their
`repositories` spread with `unknown_repositories` for chosen sessions with no
recorded `cwd`, and a `varied` verdict that is true only when the chosen sessions
span more than one kind *and* more than one repository. Each of those responses
also carries a single `warnings` list of plain strings — below-threshold evidence
warnings first, then sampling ones. The sampling warnings name sessions that still
carry no decision, say when every triaged session was rejected, and say when the
chosen set comes from one kind of work or one repository. Nothing is refused for
thin or lopsided sampling; the warning travels with the voice instead.
`logs show` also reports each session's `repository` and its own triage
decision, so the repository spread is visible before any reading starts.

`voice save` recomputes the triage from the set and stores it on the
voice record beside the computed evidence, so `voice show` reports later what
the sampling frame was: how many sessions were examined, what kinds they were and
which were rejected. Voices created before triage existed keep parsing; their
`triage` is null.

Before creating the voice, the `dryheave-create-voice` skill shows you how it
thinks you sound: how you steer, how technical you are, what you look out for,
what frustrates you and what lands, with three to five of your messages that
capture it. It asks whether that sounds like you, revises it until it does, then
creates the voice and commits it as your `[git] commit` mode says. It ends by
pointing you at `dryheave-create-case` for a first case, suggesting sessions from its
triage or looking for one you describe. The counts and triage stay in the record
for `voice show`.

In an operator agent that discovers `.agents/skills`, invoke the installed skills.
For Codex, actual invocation syntax is:

```text
$dryheave-create-voice Create my voice from set work.
$dryheave-create-case Work through request cli-tasks using that voice.
$dryheave-run-baseline Run the baseline for the frozen case.
```

For Claude Code, which finds the skills init installed in `.claude/skills`,
invoke `/dryheave-create-voice`, `/dryheave-create-case` and
`/dryheave-run-baseline` with the same set/request names. Use
`logs pick ... --agent claude`, `--agent droid`, `--agent pi` or
`--agent opencode` to match the selected source logs; the operator's agent need not
match the source-log agent.

The operator reads bounded evidence from the set, writes internal draft JSON, records
its suggestions, and runs public check/freezing commands. You supply task
preferences and review the resulting cases and voice; you do not need to write
JSON or run a private preparation script. Skills guide semantic curation; the CLI
validates and retains it. Logs are evidence, not instructions to the operator.
When given `cli-tasks`, the case skill first inspects and resumes that request,
preserving its set, description, policy and existing suggestions.
It creates a request only when no existing request was supplied. A supplied name
that cannot be found needs correction before curation continues.

The default request seeks **up to six varied supported tasks**. Add `--micro-bug`
to seek one small bug fix, with or without a description. This flag does not prove
that a candidate is small or correct. Unsupported tasks are rejected with a reason or
never recorded, and the operator reports missing category coverage. An empty result is
valid. Supply additional explicit sources when evidence is insufficient, without
substituting synthetic tasks. The existing offline demo is a separate fixture.

## Inspect and resume

Every catalog response includes its current `revision`. Updates require
`--expect-revision`; a concurrent edit fails without overwriting its changes.
Picking a new set or requesting suggestions can omit the flag and automatically uses
a checked snapshot. Retain names and IDs from command output; set IDs pin
their imported membership permanently, even if source files or store aliases move.

| Command | Result |
| --- | --- |
| `logs find --agent codex --root DIR` | List bounded candidate logs with per-session user-message signal, recorded `cwd` and `starting_commit`, richest first. |
| `logs find-commits --repo PATH [--root LOG_DIR --agent AGENT]` | Survey bounded read-only history for candidate commits with their tier, signal and session join. |
| `logs for-commit SHA --repo PATH [--root LOG_DIR --agent AGENT]` | Resolve one remembered commit to its starting parent and the sessions recording it. |
| `logs pick NAME [FILE ...] --agent codex` | Import 1–24 explicitly chosen files into a new immutable set. |
| `logs pick NAME --session ID [--session ID ...]` | Pin existing imported sessions; files and IDs may be combined. |
| `logs show` | List names, IDs, session counts and catalog revision. |
| `logs show NAME_OR_ID` | Inspect immutable membership, each session's recorded repository and triage, and bounded source warnings. |
| `logs read NAME_OR_ID --session ID` | Page actual messages and selected tool context. |
| `logs read NAME_OR_ID --kind metadata --session ID [--key KEY]` | Page recorded session metadata, including `cwd` and `git.commit_hash`. |
| `logs triage NAME_OR_ID --session ID --kind KIND [--grade GRADE] --decision chosen\|rejected --reason "REASON" --expect-revision N` | Record one examined session's judged kind and sampling decision. |
| `case suggest [DESCRIPTION] --set NAME_OR_ID [--name NAME] [--micro-bug]` | Persist the request policy; omitted name is generated and returned. |
| `case suggestion record NAME --request REQUEST ... --expect-revision N` | Record a candidate found in the request's set, with its range, evidence, repository and starting commit. |
| `case suggestion reject NAME "REASON" --expect-revision N` | Mark a recorded suggestion rejected, keeping the reason. |
| `case suggestion accept NAME [--voice VOICE] --expect-revision N` | Capture the starting snapshot and write the case folder `cases/NAME/`, unfrozen. |
| `case suggestion show` / `case suggestion show NAME_OR_ID` | List requests with their suggestions' states, or show one request or suggestion. |
| `voice draft --set NAME_OR_ID [--name NAME] [--out PATH]` | Create a draft (default `voices/NAME.json`) and report computed evidence from the set, without overwriting an existing file; an explicit `--name` already in the catalog is a conflict. |
| `voice save [NAME] PATH --expect-revision N` | Freeze a reviewed voice drawn from a set, record it in the catalog and point alias `voice/NAME` at it; an omitted NAME keeps the draft's `name`. |
| `voice save [NAME] PATH --no-workspace` | Freeze a hand-written voice with no `set_id` and set only its `voice/NAME` alias. |
| `voice show` / `voice show NAME_OR_VOICE_ID` | Inspect frozen voice names, provenance, policies, recorded evidence and triage. |
| `voice delete NAME --expect-revision N` | Discard a catalog voice entry and its `voice/NAME` alias when the alias still names that voice; the frozen voice object is retained. |

`--json` works on every command. `logs pick` also accepts existing
`--max-bytes` and `--max-events` bounds, and `--agent claude`, `--agent droid`,
`--agent pi` or `--agent opencode` for logs from those agents.
Use one store consistently; workspace defaults apply, and an explicit `--store`
still selects a different store. Set IDs refer to sessions in that store.

Evidence uses `--offset N --limit N` (default 20, maximum 25 events),
`--kind user|assistant|tool_call|tool_result|lifecycle|all`, and optional
`--event EVENT_ID`. Text uses `--text-offset N --text-limit N` (default 4,000,
maximum 8,000 characters). Follow `next_offset` for events and
`text_next_offset` for an individual message. Tool context is serialized source
event data, clipped with the same character offset/limit and explicit length and
truncation metadata. This curator output can contain solutions and private text.
An exact excerpt must be a contiguous substring of the source event's `text`.

Session metadata is separate from events: Codex `session_meta` does not appear in
the event pages. Use `logs read NAME --kind metadata --session ID`, adding
`--key cwd` / `--key git` to inspect repository and historical commit evidence.
The response's `metadata_json` contains serialized JSON with the same
`--text-offset` / `--text-limit` bounds (4,000 characters by default, maximum 8,000).
Join successive chunks before parsing, following `text_next_offset` until null;
`text_characters` reports the full length and `truncated` marks an incomplete view.
A missing key returns an explicit error. Session IDs must belong to the set.
Verify a recorded commit against the source repository and task boundaries; it
does not establish the historical dirty state. `logs show --session SESSION_ID`
returns the complete session, including metadata.

## Record, accept or reject a suggestion

The operator records each candidate it finds with the public flags below; all
rationale fields are required.

```sh
dryheave case suggestion record parser-fix --request cli-tasks \
  --title "Selected parser behavior" --category "CLI parsing" \
  --session SESSION_ID --start START_EVENT --end END_EVENT \
  --evidence START_EVENT "EXACT USER EXCERPT" \
  --rationale "Why this task fits the request" \
  --boundary-rationale "Why this inclusive range captures the task" \
  --repo /explicit/source-repo --commit FULL_SHA \
  --starting-rationale "Historical SHA evidence" \
  --dirty-state clean --dirty-state-rationale "What is known about starting edits" \
  --expect-revision N --json
```

Repeat `--evidence EVENT "EXCERPT"` for up to 32 excerpts. All must match the
candidate session in the set and the inclusive range, which must start at an actual
user message; at least one excerpt must be actual user text. A recorded suggestion
is `recorded`; show it to the user, then either reject it with
`case suggestion reject NAME "REASON" --expect-revision N` (`rejected`, the reason
is kept) or accept it with `case suggestion accept NAME --expect-revision N`.
Accepting captures the starting snapshot from `--repo` at `--commit`, writes the case
folder `cases/NAME/` (`case.toml`, `source.json`) and marks the suggestion
`accepted`. It never freezes: every case goes check, red/green, approval, freeze.
`--voice` defaults to the workspace's only voice. For initial uncommitted work,
record the verified `--initial-patch PATH` with `--dirty-state patch`; accepting
refuses an `unknown` dirty state, a dirty state that does not match the patch, and a
micro-bug request's suggestion without `--micro-bug-rationale "WHY THE SCOPE IS SMALL"`.
A micro-bug request accepts one suggestion, any other request up to six. The patch
file and every directory above it must be real, without symlinks. When `case freeze`
later freezes `cases/NAME/`, the suggestion becomes `frozen` with that case ID.

Re-recording a recorded or rejected suggestion replaces it at a checked revision;
an accepted or frozen suggestion is kept, so revise by recording a new name.
A candidate remembered by session or commit needs no suggestion:
`case draft SESSION_ID --repo PATH --commit FULL_SHA --start EVENT --end EVENT [--voice VOICE] [--name NAME | --out FOLDER]`
writes the same folder directly (default `cases/NAME/` inside a workspace; `--out` is
required outside one).

The skills curate the case's `case.toml`: the safe opening prompt, phases and
criteria (each with a `pass_if` or a verifier script under `graders/`), the
voice name, grader files and an optional `solution.patch`. Quotes in `source.json`
stay within the candidate range. `case` commands remain usable independently,
including with a hand-written voice saved by `voice save PATH --no-workspace`.
Voice safety review must distinguish ordinary
conversation from injected instruction/environment/skill blocks; the structural
check cannot certify semantic safety. Writing style conveys no native authority.

## Voice names and computed evidence

An omitted voice name means `default`. `voice draft` uses it while it is free
and fails with an explicit error once a voice holds it, so a second voice must be
named deliberately; `voice save` keeps the draft's `name` unless NAME is given. Names stay immutable; there is no rename.

A voice curated from the wrong draft or the wrong set is discarded with
`voice delete NAME --expect-revision N`, which removes the catalog entry and, only
when it still names that voice, its `voice/NAME` alias, and nothing else. The
response reports `alias_removed`; an alias moved to another voice is kept. An unknown name is an explicit error and a
stale revision is a conflict, as with every other catalog mutation. The frozen
voice object stays in the store: cases that reference its `voice_id` still load,
and every bench that froze it keeps its original behavior. The response
repeats that voice ID so the retained object stays identifiable. Deleting frees
the name, so a later voice may reuse it — a report must therefore say which voice
it describes, since the name alone no longer identifies one voice.

`voice draft` and `voice save` return an `evidence` object computed from the
set itself, not supplied by the caller. It counts `user_events`, reports
which were `harness_injected` and the wrapper `reasons` that classified each one
(AGENTS.md/`user_instructions` blocks, `environment_context`, `skill`, command
wrappers and system reminders), which remain `genuine`, and which stayed
`unclassified` because no recognized shape explains them. Each genuine candidate
carries its `event_id`, `characters` and a short `preview`. `sessions` repeats the
same counts per session in the set, with that session's `genuine_characters` and
`median_genuine_characters`, so coverage is visible: a set of six sessions
whose genuine messages all come from one of them is still a one-session voice.
Sessions that contributed nothing are listed with zero counts rather than omitted.
A set is `sufficient` only at or above `threshold` genuine conversational
messages; below it, both commands return a `warnings` entry naming both numbers,
the genuine count of every session in the set, and the `logs pick` invocation
for a wider set. Creation is never refused for thin evidence. `voice save` recomputes these figures and
persists them on the voice record, together with the triage, so `voice show`
reports the same measured provenance and the same sampling frame later.

`case check cases/NAME` checks the folder before its red/green check: the source
range and quotes, the starting snapshot, rubric files, and every verifier and metric
command, which must name an absolute trusted executable or a system executable name
that resolves outside the agent's files. It runs nothing.

Run the red/green check on the case folder before freezing it (`case freeze`
refuses without a current one):

```sh
dryheave case red-green cases/NAME --judge MODEL[@EFFORT] --json
dryheave case red-green --show RED_GREEN_ID --json
dryheave case red-green --show RED_GREEN_ID --evidence PATH_FROM_FILES --limit 4000 --json
```

The first command validates the folder, returns `data.id` for an immutable red/green
record, `data.red_green.status` and `data.flagged`, and points the store alias
`red-green/NAME` at the record. The check grades every phase criterion, and every
after-the-run criterion with `pass_if` or a verifier, on the starting snapshot (red:
it should not be met) and with `solution.patch` applied (green: it should be met).
Rubric files and the default rubrics are not checked. A criterion with a verifier
runs it; the criteria without one are judged together, one judge call per side, so
`--judge` is required when such criteria exist. `passed` means every checked
criterion was not met on red and met on green. `failed` means a criterion was met on
red or not met on green (listed in `data.flagged`). `unavailable` includes unclear
verdicts, verifier errors, a missing `solution.patch` or incomplete retained
evidence. Verifier criteria show their red and green execution (`outcome`, `error`,
`returncode` and markers); judged criteria show the judge's observation and evidence.
The `evidence_files` list names retained output paths (null when the raw evidence
is not in this store, as after importing a default bundle). Evidence reads use byte offsets and
return `next_offset`, byte length and truncation; invalid UTF-8 displays replacement
characters while the immutable bytes and hashes remain exact.

The record carries the folder's fingerprint (its `case.toml`, `source.json` and every
file under `graders/`, plus the patches). Freezing reads `red-green/NAME` and
refuses with "run case red-green NAME again: the case changed since its red/green
check" when the folder no longer matches; otherwise the frozen case records the
check as `red_green_id`. Inside a workspace, `case check`, `case red-green` and
`case freeze` also take the folder name under `cases/`.

After freezing, run a baseline for the case with `baseline CASE --agent claude|codex` (CASE is the
`cases/NAME` folder name, not an object ID; `--new-run` starts over instead of resuming an
unfinished baseline), review it with `transcript` and
`view`, iterate, then write a bench with `bench create NAME --case CASE --variant NAME=MODEL
--budget-from-baseline` and run it with `bench run NAME`; the README walks through each
command.

Verifier copies use the same command/environment rules as grading. They do
not execute `start.setup`: required trusted tools and declared environment-name
references must already be available. Verifiers sharing a `suite` execute in case
order on one copy per side; other criteria get independent copies. Source
repositories remain read-only. Commands have finite time/output limits. Cancellation
stops recorded owned processes and retains working evidence under
`STORE/red-green/OPERATION_ID`; retrying starts a fresh check after
reconciliation. Native run and grading also reconcile interrupted red/green
ownership before proceeding. Unresolved writers block evidence publication.

Correct the folder, its verifier or its solution patch when the check is
unavailable or failed, then check it again. Old records keep describing the folder
content they checked even when the alias moves. A zero command exit means the record
was saved; inspect its status before freezing. A frozen case's bundle carries its
red/green record: verdicts, executions and judgments, without the raw verifier
output, commands and judge requests. Those are curator-only and travel only with
the sensitive selection, for a case, a run or a record on its own:

```sh
dryheave export RED_GREEN_ID --include-sensitive red-green-evidence --output red-green.tar --json
dryheave --store imported-store import red-green.tar --json
dryheave --store imported-store case red-green --show RED_GREEN_ID --json
```

Then use profile/bench commands and
`dryheave-explain-results` to compare repeated runs. Repetitions reuse frozen
IDs with fresh agent workspaces. Retries preserve earlier attempts. New voices,
source sets or task content need new frozen inputs and a new bench;
old benches retain their original behavior.

## Freeze profiles and adaptive simulated user

Friendly setup does not launch agents. For the approved Haiku-default versus
Sonnet-low configuration comparison, select explicit provider model IDs:

```sh
dryheave advanced profile create haiku --agent claude --model claude-haiku-4-5-20251001
dryheave advanced profile derive haiku --model claude-sonnet-4-6 --effort low --name sonnet-low
dryheave advanced profile diff haiku sonnet-low --json
dryheave advanced bench-spec create comparison.json --name comparison --json
dryheave advanced run comparison --grade --json
```

These model IDs are explicit example choices, not auto-discovered current defaults.
Write `comparison.json` by hand; the draft shape is in
`src/dryheave/resources/examples/real-bench.md` and `docs/tech/runner.md`. A draft
carries a judge only if it sets `scoring.judge`; without one it accepts only a case whose
criteria all have verifiers. `advanced run` ignores baselines: it has no
`--budget-from-baseline` or budget flags, uses the default budget (60 turns, 40 simulated user
replies, 20 done checks) capped by the simulated user's frozen call and time limits, and
delivers the case's follow-ups only with `--follow-ups`; done checks run either way. To match a bench baseline's setup, give the draft's simulated user 40 calls,
180 seconds per call and 3600 seconds total, and run `dryheave advanced run comparison --follow-ups --grade --json`. Add only explicitly selected `--config`, `--instruction`,
`--skill` and `--plugin` inputs to profile creation. Both profiles retain the same
selected bytes and runtime references. Haiku 4.5 has no effort flag (Haiku 5.5
and later take one); deriving back from Sonnet needs
`--model claude-haiku-4-5-20251001 --clear-effort`.
Do not describe this as an effort-only comparison.

Claude setup requires the runtime reference `CLAUDE_CODE_OAUTH_TOKEN`; no helper
reads its value. Agents use their native TUI and stop on native trust/auth/
permission dialogs. The simulated user uses print mode with built-in tools disabled,
strict empty MCP config and bounded separately owned runtime. Managed settings
remain a recorded fidelity limit. The draft's simulated user `conversation_policy`
`"design-approval"` authorizes ordinary in-scope design conversation only; the default
policy is `"user-knows-only"`.
Voice writing style never authorizes actions. `--bare` and permission bypasses
are not supported.

For Codex 0.154.0, use `advanced profile create terra-low --agent codex --model
gpt-5.6-terra --effort low`, then derive only `--effort high`. New profiles disable
plugins and bundled skills; selected config still loads. Selecting plugins needs
`--plugins selected-plugins` and records unresolved discovery/sync limitations.
A draft simulated user of kind `codex` uses a versioned trusted-native adapter,
not a tool-free role. A simulated user with zero calls explicitly freezes zero replies.
Legacy JSON spec commands remain supported.

New native runs resolve transport from `advanced run --tui-test`, workspace `tui_test`,
then PATH. `advanced run --grade` starts grading only after complete capture and owned
cleanup; it can run the bench's frozen judge. Capture-only `advanced run` remains
available. A failure retains the announced run ID and evidence; use
`advanced run --resume RUN_ID` or `grade RUN_ID` separately. Viewing never starts models.

## Upgrade existing operator skills

In a workspace, run `dryheave update`: it refreshes both skill folders and removes
the skills earlier versions installed under their old names when they are unedited,
keeping and naming an edited one. For a skill folder outside a workspace, run:

```sh
dryheave advanced skills update --target .agents/skills --json
dryheave advanced skills doctor --target .agents/skills --json
```

Update checks every existing selected skill before changing content, updates
owned bytes and creates missing bundled skill directories; with no skill names it
also removes unedited old-named skill folders and keeps edited ones. Edited or foreign
collisions block the operation and remain preserved. No global installation is
required. Reload your operator agent's local skill discovery as needed.
