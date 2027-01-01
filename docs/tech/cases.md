# Logs, cases and repository contracts

For the selected-log flow, see [the user guide](../user/logs-to-cases.md).
`log_catalog.py` owns a strict version-1 bounded catalog at the initialized
workspace's logs directory (`.dryheave/logs`, catalog state only;
authored voices, cases and reports live in the visible `voices/`, `cases/` and
`reports/` folders, see [workspace setup](../user/workspaces.md)). Directory flock serializes writers; every write
checks the expected catalog revision and atomically publishes the next one.
Malformed, stale or symlinked content is preserved as an error. A set's membership
pins immutable session IDs and cannot be replaced. Suggestion requests retain their
set and policy; suggestions retain their evidence, starting commit, state
(`recorded`, `rejected`, `accepted`, `frozen`) and, once accepted, their case folder
and frozen case ID. It is case-building
metadata, not a runner database; runs and object storage retain their own contracts.

`log_sets.py` picks sets, pages their evidence and metadata and records triage;
`logs/user_events.py` classifies user messages; `voice_evidence.py` measures voice
evidence and saves, shows and deletes voices;
`suggestions.py` verifies suggestion evidence inside the set's
user-start/inclusive-end range. Explicit starting commit and historical dirty-state
rationales accompany each suggestion. New voices drawn from a set require nonempty exact
user-role excerpts, safe policies and a curator safety review. Source session
membership is curator provenance, not a new runtime dependency for portable cases
or voices.

Voice names default to `default`, which `resolve_voice_name` hands out only while
it is free; afterwards an explicit name is required. `voice_evidence.classified_user_events`
classifies every user-role event in the set with `logs.user_events.classify_user_event`,
which classifies one text by stripping the harness wrapper shapes the
curation flow already recognizes — `user_instructions`/AGENTS.md instruction
blocks, `environment_context`, `skill`, command wrappers and system reminders.
An event whose remainder is conversational is genuine; one that is entirely
wrapper is harness-injected with its reasons recorded; an empty remainder or an
unrecognized markup block is unclassified rather than guessed. The resulting
`VoiceEvidence` counts every class, lists bounded genuine candidates with lengths
and previews, breaks the same counts down per session in `sessions`, and
states sufficiency against `VOICE_EVIDENCE_THRESHOLD` genuine messages.

`classified_user_events` yields each user-role event with its classification, its
wrapper reasons and its conversational remainder; `user_message_profile` folds one
session's events into a `UserMessageProfile` of the three counts plus
`genuine_characters` and the lower-median `median_genuine_characters` of the
genuine remainders. `voice_evidence` accumulates the same profile per session and
publishes it as a `SessionEvidence` carrying its `session_id`, so the aggregate
counts are sums of the per-session measurements rather than a separate tally. The
per-session tuple stays optional on `VoiceEvidence` so version-1 voice records
written before it still parse; when present, its counts must total the aggregate
ones and name each session once. A `UserMessageProfile` cannot report characters
without a genuine message, and its median cannot exceed its total.

A voice is one frozen `voices.Voice` object (see [storage](storage.md#voices));
`voice draft` writes one with empty policies and the set's `set_id`, and
`save_voice` freezes the curated file, points `voice/NAME` at it and records
name → `voice_id` in the catalog; it refuses a name whose `voice/NAME` alias already names a different voice. `voice save PATH --no-workspace` freezes a
hand-written voice without a set and sets only the alias; the offline demo uses it.

`save_voice` recomputes the evidence from the set instead of trusting the
draft and stores it on the catalog voice record, so counts are measurements the
catalog can contradict rather than model prose. It recomputes `triage_evidence`
the same way and stores it beside the evidence, so a voice carries its sampling
frame as well as its surviving excerpts.

`delete_voice` removes one catalog voice entry, and its `voice/NAME` alias only
when the alias still names that voice, under the same revision discipline as
every other mutation. It returns the updated catalog, the removed record and
whether the alias was removed. An unknown name is an `InputError`; a stale revision is the usual
`ConflictError` from `edit_catalog`. Nothing else changes: the frozen voice object
is immutable and stays in the store, so cases holding its `voice_id` still load
and benches that froze it keep their behavior. Deletion frees the name for
reuse, which is why the response returns the retained `voice_id` — a name no
longer identifies one voice across time, an object ID still does. Voice records are catalog metadata; immutable
objects are never deleted by this command.

## Commit survey and the parent join

`commits.py` surveys a read-only repository and joins its commits back to the sessions
that produced them; `commits_cli.py` registers `logs find-commits` and `logs for-commit`
under the existing `logs` group, so no domain service registers itself. The join key
is one recorded datum, not an inference: a Codex `session_meta` carries
`git.commit_hash`, the repository state when the session started, so for a commit `C`
produced during that session, `C`'s parent equals the session's recorded starting commit.
`logs.base.recorded_cwd` and `logs.base.recorded_starting_commit` read those two values and
return `None` when the log holds neither; triage and the survey both call
`recorded_cwd`, so they read one definition. A Claude log records no
commit hash, so its starting commit is always absent rather than guessed. `logs find`
reports both values per scanned session, which is what makes a commit matchable without
a second parse.

Git access is read-only and bounded. The survey reuses `repositories.Git`, so it
inherits the hardened environment (no system/global config, no hooks, no replace refs,
`GIT_OPTIONAL_LOCKS=0`) and the `SnapshotLimits` time budget, and it issues only
`rev-parse` and `log`. One `git log --numstat` call with an `\x1e`/`\x1f` record format
yields subjects, bodies, parents and per-commit file and line counts together, so
history costs one process. `--max-commits` bounds it to 1-2,000 commits from HEAD
(default 200) and `--max-candidates` to 1-50 reported candidates (default 10); both
bounds are echoed in the response and exceeded bounds raise `LimitError`.

Tier 1 derives the vocabulary instead of assuming `feat|fix|chore`. `_prefix_token`
takes the token before a `:` delimiter, allowing a conventional-commit scope and `!`,
lowercases it and folds digit runs to `#`, so `TICKET-123:` and `TICKET-124:` are one
`ticket-#` member rather than two singletons. `_convention` then requires three things
together: at least 20 sampled non-merge commits, at least 60% of subjects carrying such
a token, and the smallest token set covering at least 90% of the prefixed subjects being
at most 12 tokens. The share threshold is deliberately not near 100%: real histories
that keep a convention still contain reverts, initial commits and imports, so demanding
near-total compliance would report "no convention" for repositories that plainly have
one, while 60% cannot be reached by accidental colons because a token may not contain
spaces. The 90%-in-12-tokens test is what separates a classifying vocabulary from free
text: a maintained prefix set is small and closed, so if a long tail is needed to cover
the prefixed subjects, the token is a subject fragment and no convention is declared.
`ConventionReport` publishes the measurements, the thresholds and a `reason` naming the
one that decided the outcome, so the inference can be contradicted rather than trusted.

`_select` applies the tiers in order and stops at the first that yields candidates:
bug-indicating members of the detected vocabulary, then bug-indicating words anywhere in
subject or body, then change shape alone. A detected convention with no bug-indicating
member therefore falls through to tier 2 rather than returning nothing. Every candidate
carries its `tier` and a `signal` naming what selected it, and the tier 3 note and
signal both state that ranking by size is no evidence of a bug fix, because that tier
exists to offer something to read, not to claim a finding.

Merge commits are excluded: a merge records no single starting state, so the parent join
has no defined key, and `logs for-commit` refuses one outright. Commits touching only
documentation or only configuration are excluded as well. That is a deliberate decision,
not an oversight: a benchmark case needs a behavior change a hidden verifier
can execute and a red/green check can show failing at the starting commit, and a commit
that only edits Markdown or a settings file leaves nothing to verify. Exclusions are
counted and listed with their reason in `excluded`, so a documentation-heavy window
reads as excluded work rather than as an empty repository. Classification is by path
suffix, filename and documentation directory, and any path outside those classes makes
the whole commit code.

The join reports rather than asserts. `_matches` returns `unique`, `ambiguous`, `none`,
`no_parent` or `not_scanned` with a note explaining it, and each match carries the
session's recorded `cwd`, its `source_id` and `parent_session_id` as the log states
them, and a lexical `repository_match` of `same`, `inside`, `different` or `unknown`.
Ambiguity is common and is reported rather than resolved: against a real Codex corpus
one commit's parent matched three rollout files that were one user session and its two
subagent threads. Those subagent files repeat the parent thread's `session_meta` last,
so the existing parser surfaces the parent identity for all three and records its
`ambiguous_session` warning; the join reports three matches and says the commit cannot
be attributed to one, instead of picking the newest. The cwd is never a filter: the same repository is routinely
checked out in several directories, and the verified splashdown case joins a `dev1`
survey to sessions recorded in `dev2`. Even `unique` is stated as partial, because a
session records only its starting commit, so the join identifies that session's first
task and not the later commits of the same session. Log scanning tolerates individual
logs that exceed the import bounds or fail to parse: they are skipped, counted in
`sessions_skipped` and reported with bounded reasons instead of failing a whole corpus
scan. `logs for-commit` accepts only an explicit lowercase hexadecimal SHA of at least
seven characters, so no branch name or `HEAD` can enter, and it hands the resolved
parent to the unchanged `logs pick` / `case suggest` pipeline. That parent is
recorded evidence, not a verified starting commit: the existing rule that a case's starting SHA
is verified against the read-only source repository, and that today's HEAD is never a
substitute, is unchanged by this path.

## Session triage as voice provenance

A voice used to record only the excerpts that survived, which made sampling bias
invisible: three bugfix sessions from one repository looked like a balanced base.
Triage records the frame. `TriageDecision` carries `session_id`, `kind`, an
optional `grade`, `chosen` and a `reason`; its `category` property collapses the
pair into one of the eight vocabulary labels (`config_change`, `feature_small`,
`feature_medium`, `feature_large`, `bugfix_easy`, `bugfix_medium`, `bugfix_hard`,
`extraneous`). Kind plus graded scale is the persisted shape rather than one flat
enum of eight, because the size/difficulty axis belongs to the kind: a validator
requires a grade exactly when the kind has a scale and rejects a grade from the
other kind's scale, so the eight valid pairs are exactly the vocabulary and no
invalid pair can be written. `category` keeps the flat label available for
distributions without parsing names back apart. `log_sets.triage_decision` raises the
same rules as an `InputError` before the model sees them, because the CLI
validation message deliberately omits model-validator text.

`LogSetTriage` holds one decision per session, keyed by session ID under the
set's name, so the catalog's existing key-matches-name and known-set
checks cover it. Triage attaches to a set because a set is the only
thing that pins an immutable examined membership; `record_triage` refuses a session
outside it and replaces one decision at a checked revision while preserving the
rest. A set's membership stays immutable: triage records a judgement about the
sessions, never a change to them.

`triage_evidence` folds the recorded decisions against the set into a
`TriageEvidence`: `entries` in set order, each with the session's
`repository` — its recorded `cwd`, the same metadata `logs read SET --kind metadata --key cwd`
pages, with no resolution to a repository root — the `untriaged` remainder, and a
`TriageVariety`. Variety is computed over the **chosen** sessions only: the `kinds`
distribution, the `repositories` spread with `unknown_repositories` for chosen
sessions whose log recorded no `cwd`, and a `varied` flag that is true only when
the chosen sessions span more than one kind *and* more than one repository, since
either axis alone still describes one slice of work. Both models check their own
arithmetic the way `VoiceEvidence` does: the counts must total the set, the
distributions must total the chosen sessions, `varied` must follow the spread, and
each session may appear once. `TriageEvidence` stays optional on `VoiceRecord`, so
version-1 records written before triage still parse.

Sampling warnings sit next to the existing below-threshold one:
`log_sets.sampling_warnings` reports untriaged sessions, a triaged set with
nothing chosen, and a chosen set that is not varied. `voice_cli` appends them to
the below-threshold evidence warning, so every response carries
one `warnings` list of plain strings in a fixed order: evidence warnings first,
then sampling ones. `logs show`, `logs triage` and `voice show`
compute no evidence warning, so their list holds sampling ones only. Neither
`voice save` nor `logs triage` refuses for thin or lopsided sampling; a
curator may proceed knowingly, and the persisted triage keeps the frame readable
afterwards.

`logs find` reports the same `UserMessageProfile` per discovered log under
`user_messages`, computed from the session it already parsed, and orders the
scanned sessions by descending genuine count and then descending genuine
characters. Classification adds regex passes over user-event text only, inside
the existing `ImportLimits` bounds, so a scan still reads each file once and
gains no new filesystem work. No composite score is published: the curator reads
the measured components and chooses. A set normally spans several sessions;
the per-session evidence exists so thin coverage is visible instead of averaged
away.

`logs read SET --kind metadata --session ID` reads bounded serialized session metadata
with set-membership checks. `--key` targets a top-level value such as `cwd` or
`git`; a missing key is an error. Character offsets, total length, next offset and
truncation are explicit, with a 4,000-character default and 8,000-character maximum.
Codex `session_meta` contributes to `Session.metadata`, separately from events.
`logs show --session ID` returns the full session unchanged.

`suggestions.accept_suggestion` refuses anything but a `recorded` suggestion, an
`unknown` dirty state, a dirty state that does not match `--initial-patch`, a
micro-bug suggestion without a scope rationale, a request already holding its
maximum of accepted suggestions, and an existing `cases/NAME`. It then captures the
starting snapshot, drafts the folder with `cases.draft_case` and writes it with
`write_case_folder`; the patch file is read with no-follow checks on every path
component. The catalog records `accepted` and the folder's workspace-relative path
only after the folder is written, and never freezes. `case freeze` calls
`mark_suggestion_frozen`, which sets the suggestion whose folder it froze to `frozen`
with the case ID. Accepted and frozen suggestions cannot be recorded again or
rejected. Snapshot capture may leave harmless immutable objects after a later
catalog publication error; the catalog never claims them before its atomic
publication succeeds.

`case check` adds the verifier and metric command preflight
(`verifiers.command_problems`) to the folder check: each command must resolve, with
the case folder standing in for the hidden grader copy, to an absolute trusted
executable or a system executable name, exactly as grading would. It changes no file
modes and runs nothing.

The shipped case commands use the same global `--store PATH` and `--json`
options as the storage commands. Development examples below use `.dryheave`,
which is ignored. A case is a folder: `case.toml` (the editable case), `source.json`
(provenance and quotes), `graders/` files, `solution.patch` and
`starting_changes.patch`. Creation refuses to overwrite an existing folder.
`check` and `freeze` take the folder or its `case.toml` and return nonzero for
unresolved inputs. In a workspace, freezing the folder `cases/NAME/` (by
`case freeze`) then sets store alias `NAME` to the new case ID
with `ObjectStore.set_alias(..., replace=True)` and reports `alias`; a failed alias
write leaves the frozen case in place and fails the command with a `ConflictError`
that names the case ID and the `advanced store alias set NAME ID --replace` retry. Other
folders set no alias.

```sh
uv run dryheave --store .dryheave logs find --agent codex --root LOG_DIRECTORY --json
uv run dryheave --store .dryheave logs find --file LOG_PATH --agent codex --json
uv run dryheave --store .dryheave logs show --session SESSION_ID --json
uv run dryheave --store .dryheave voice save .cache/voice.json --no-workspace --json
uv run dryheave --store .dryheave case draft SESSION_ID --repo SOURCE_REPO --commit FULL_SHA --voice VOICE_NAME --out .cache/case
uv run dryheave --store .dryheave case check .cache/case
uv run dryheave --store .dryheave case freeze .cache/case --json
uv run dryheave --store .dryheave case show CASE_ID --json
```

`case draft` requires `--repo` and `--commit` and accepts `--start EVENT_ID` and
`--end EVENT_ID` for an inclusive message range; start must contain user text.
`--initial-patch PATH` freezes selected uncommitted starting work, which the draft
writes as `starting_changes.patch`. Current source working-tree edits are never
inferred as the initial patch. `--voice` names a catalog voice, a voice with a
`voice/NAME` alias, or a voice ID; in a workspace with exactly one voice it may be
omitted. The draft
fills the title, `starting_commit`, opening prompt and its quote; the curator
adds phases and criteria.

## Case building and visibility

Freezing validates the folder and then checks it against its sources before
publishing anything: `starting_commit` must be a prefix of the snapshot's commit
(the message names both), `starting_changes` must be present exactly when the
snapshot has an initial patch and match its bytes, `path_hash` must equal the
session's, every quote's event must lie inside `from_event..to_event` and contain
the quoted text, `voice` must name a workspace voice, a voice with a `voice/NAME`
alias or a voice ID, `graders/capture_exclude.json` (or
any `exclude_file`) must be a bounded JSON list of relative paths, rubric files must
hold 20 to 16000 characters of UTF-8 text, and every phase needs a `must`
criterion. Folder files
are read with bounded reads and must be regular files with no symlink on the path.
A file named `.DS_Store` anywhere in the folder is never read, fingerprinted or frozen,
since Finder creates it silently and it would break the red/green gate; other dotfiles
follow the normal rules.
A voice needs instructions, disclosure and unknown-answer policies, a
`safety_review` and `reviewed_agent_safe: true`. Voice examples must be classified
`agent` after reviewing for solution text, and must quote what the user typed in a
user-role event, outside any harness-injected wrapper (`logs.service.verify_voice_examples`).

`voice save` freezes a curated voice JSON file; `voice draft` makes the editable
starting point from a set. A hand-written voice saved with `--no-workspace` has no
set and may omit examples. Any examples that are present must be verified against
imported source events at freeze time.

Source session IDs are provenance, not reference-closure dependencies. Frozen cases
reference only their repository and voice objects; voices contain reviewed
excerpts with no full transcript dependencies. Normal portable copies can replay
and validate these objects without source logs. Imported session objects remain
potentially sensitive curator evidence.

For replay, call `cases.load_frozen_case(store, reference)`,
`voices.load_frozen_voice(store, reference)` and
`repositories.load_repository(store, reference)`. These validate domain invariants,
manifest blob lists and reference closure without consulting original sessions.
Runtime code reads the frozen case's `CaseFile` directly (`FrozenCase.case`), and
`cases.load_case` adds the rubric texts read from the case's grader blobs.
Generic `ObjectStore.get` checks storage integrity; callers must still use these
domain validators for runtime inputs.

`role_calls.user_context(case)` returns only the opening prompt, each phase
criterion's id, `user_knows` and `user_volunteers`, and the `[user] background`;
`pass_if`, verifiers, `[graders]`, rubric files and metrics never leave curator,
done-check judge and judge code. `voices.agent_safe_voice(voice)` returns only
communication policies and reviewed example strings. The full case, snapshot
provenance, grader files, solution patch and store paths belong to curator/judge
code. These projections are intentional visibility boundaries; they do not prove
semantic non-leakage.

## Criteria, phases, checks and verifiers

`case.toml` declares ordered `[[phase]]` tables, each with `[[phase.criterion]]`
entries, the requirements the user knew they wanted:

```toml
[[phase]]
name = "fix"

[[phase.criterion]]
id = "empty-name"
must = true
user_knows = "An empty name should still greet with a trailing space."
pass_if = "Calling greet with an empty name returns 'Hello, ' and does not raise."

[[phase.criterion]]
id = "greeting-punctuation"
must = true
user_knows = "The greeting uses a comma after Hello."
verifier = { script = "graders/check.py", run = ["python3", "{script}"], pass_marker = "GREETING_CHECK_EXECUTED", fail_marker = "GREETING_ASSERTION_FAILED" }
```

`must = true` gates the outcome and the unaided score; a nice-to-have
(`must = false`) is graded and nudged in its phase but never gates. Background the
simulated user may share goes in `[user] background` and is never graded. A criterion
carries exactly one of `pass_if` and `verifier`. `user_knows` is what the user knows
and is the only part the simulated user sees; a must criterion needs it, and everything
checked by a must criterion's `pass_if` or verifier must be contained in its `user_knows`.
The other direction is also the curator's to check by hand: everything the opening prompt and
each `user_knows` ask for needs a criterion covering it, since a passed red/green check
shows only that each criterion behaves, not that the criteria cover the whole task. `pass_if`
is the precise pass condition for the done-check and the judge; it must be substantive
(placeholders are rejected) and is never shown to the simulated user or the agent.
`user_volunteers = true` marks a criterion the user would volunteer; it is graded but
excluded from the unaided score. Criterion IDs must be unique across the case
and cannot collide with an effective default rubric ID. `[graders] context` is
grader-only prose sent with every judge call. `[[after_the_run.criterion]]` entries
are graded once on the saved files: `pass_if` by the judge, `verifier` by its
script, `rubric_file` as a scored quality rubric.

A criterion without a verifier is judged: the judge answers `met`, `unmet` or `unclear`
with an observation of what a user would see (at most 600 characters) and evidence
(a file and lines, or command output; empty evidence counts as unclear), from the
final files and the transcript. A criterion with a verifier is decided by running the
hidden script instead; a model never overrides it.

A criterion's `verifier` names a `script` under the case folder's `graders/`;
freezing stores it as a blob at the same path (`graders/check.py`). Its `run` argv
names the script as the exact element `{script}`, which the run path sees as
`{verifier}/graders/check.py`; the grader substitutes its private verifier
directory without shell interpolation. It must execute from an independent
final-workspace copy, use the trusted script bytes, and require both a
successful exit and the `pass_marker` on stdout. Positive nonzero exits require
`fail_marker`, or the common `pass_marker` when no separate failure marker is
configured. Missing markers and signal termination are execution
errors. The red/green check is stricter than grading: only a marker-confirmed failure
counts on the red side, so a verifier that crashes during the red/green check is broken
and its red/green status is `unavailable`. On an agent's tree, done checks and final grading
share one classifier (`result_models.verifier_verdict`): a verifier that started and
exited without its success marker (a crash, an import or syntax error, a signal, a
kill at its output bound, or a timeout short of the done-check deadline) is `unmet`,
because the red/green check already showed it runs on red and green. Only a
harness-side failure gives no result (`unclear` during a done check, `grading_error` at
the end): the verifier could not be launched, its workspace copy could not be
restored, its cleanup could not be confirmed, its hidden inputs changed, or the
done-check deadline cut it short. An attempt where a must
verifier crashed while its grading's own red/green status for it is not `passed` is excluded as
`verifier_unchecked`, so a broken verifier cannot produce false fails. Emit success only after all checks pass, and catch only
expected assertion failures around the bounded checks:

```python
import runpy

greet = runpy.run_path("greet.py")["greet"]
try:
    assert greet("Niels") == "Hello, Niels"
    assert greet("") == "Hello, "
except AssertionError:
    print("GREETING_ASSERTION_FAILED", flush=True)
    raise SystemExit(1)
print("GREETING_CHECK_EXECUTED", flush=True)
```

Keep verifier imports and setup outside that assertion wrapper. A success marker
printed before the checks does not establish their execution. Without `suite`
each verifier gets an independent copy; a shared `suite` runs those verifiers in
case order on the same copy. `solution.patch` in the case folder holds the
curator-only known-good change. Case validation rejects missing or empty grader
files, blank markers and obvious placeholders; it cannot prove that a curator's program tests the intended behavior.

`[start] setup` contains ordinary `CommandSpec` values with argv, relative cwd,
timeout/output bounds and inherited environment-name references. A setup command may
run at most 3600 seconds and keep at most 16 MiB of output, and cannot pass an agent
credential through. It does not run commands while building a case.
`start.starting_changes` cannot use a name the saved files use (`workspace/`, `git/`,
`evidence/`, `final.patch`, `git-inventory.txt`). An empty `solution.patch` is refused;
write the fix as a diff or delete the file. `[limits]` separates agent seconds and setup seconds;
turn, simulated user reply and done-check budgets are run options (`bench create --max-turns`,
`--max-user-replies`, `--max-done-checks`, or `--budget-from-baseline`), not case fields.
`[saved_files]` names an exclude file and ignored-file inclusions for the runner.

An `[[after_the_run.metric]]` measures things a script can count instead of judging
them, e.g. a test run, a coverage diff or a line count. `id` must be unique among
metrics, `measures` must be substantive (not a placeholder), `script` names a file
under `graders/` and `run` must contain the exact element `{script}`. The frozen
command runs once, on its own copy of the
captured final files with a separate read-only starting copy. Paths the case's
`[saved_files] exclude_file` lists are absent from that copy, so a script that needs
them must restore them from the starting copy itself. It never runs through
`check_copy`/`execute_check`'s fixed verifier environment: it receives `HOME`,
`PATH`, `DRYHEAVE_STARTING_DIR` (the starting copy's path, for diffing) and
`DRYHEAVE_METRICS_OUTPUT` (a file path) alongside the case's own declared
environment references. The script must write exactly one JSON object to the
file at `$DRYHEAVE_METRICS_OUTPUT`:

```json
{"metrics": [
  {"metric_id": "tests_passed", "label": "Tests passed", "value": 12, "unit": "tests", "better": "higher"},
  {"metric_id": "build_succeeded", "label": "Build succeeded", "value": true}
]}
```

At most 64 entries, each with a unique `metric_id`, a `label` of at most 200
characters, a `value` that is a number, boolean or string (strings at most
500 characters), and optional `unit` and `better` (`"higher"`, `"lower"` or
omitted). Reports summarise metrics per case and `metric_id` across all of
the case's metrics commands, taking the label and unit from the first value
seen, so a `metric_id` must also be unique across those commands and keep the
same meaning, label and unit. stdout/stderr are kept as free-form evidence,
not parsed. A
non-zero exit, timeout, invalid JSON or any contract violation produces a
`MetricsResult` with `outcome: "error"` and a reason instead of raising, so a
script can deliberately report a failed build as a metric value rather than
erroring, and a crash never aborts the rest of the grading. Metrics never
affect the outcome or counting.

Three default rubrics — `code-quality`, `codebase-consistency` and
`test-quality` (`rubrics.DEFAULT_RUBRIC_SET`, currently `default-v1`) — are
applied to every case automatically, but only when the bench has a
judge; without one, no default criteria are added. A case overrides one by
declaring an after-the-run criterion whose `id` matches a default id and whose
`rubric_file` replaces the default's text. `after_the_run.skip_defaults` lists
default ids to drop entirely for this case; validation rejects any id there that is not one of
the three default ids. `Grading.rubric_set` records which default version
graded a given attempt.

`red_green.run_red_green` runs a case folder's red/green check before freeze. It
validates the folder with `cases.check_case_folder`, then grades every phase
criterion and every after-the-run criterion with `pass_if` or a verifier (rubric
files and default rubrics are not checked) on the starting snapshot (red: it must
not be met) and with `solution.patch` applied (green: it must be met), using the
neutral `VerifierContext` and shared `verifiers.check_copy`/`execute_check`
operations over the folder's bytes. Each side is an independent repository copy;
verifiers sharing a `suite` share a copy within that side, in case order. Criteria
without a verifier are judged together, one judge call per side, so `case red-green
--judge MODEL[@EFFORT]` is required when such criteria exist (a case whose checked
criteria all have verifiers needs none). Neither red/green nor grading runs
`start.setup` on verifier copies; dependencies must be available through trusted
executables and explicit inherited environment references. A criterion `failed`
(flagged `met_on_red` or `unmet_on_green`), `passed` (not met then met) or is
`unavailable` (unclear verdicts, a missing solution patch, verifier errors); the
record's status is `passed` only when every criterion is, `failed` when any is
flagged and `unavailable` otherwise. `flagged` in the command result lists each
flagged `criterion_id` with its flags. A judge verdict is not an executed check,
and the records say so in their limitations.

The `RedGreenRecord` (object kind `red-green`) stores the case
folder name, its `case_file.fingerprint` (canonical JSON of `case.toml`,
`source.json` and a digest of every grader and patch file), the repository ID,
each criterion's phase, `must`, verdicts, verifier executions or judgments, the
judge calls, the `evidence_id` of its raw evidence and cleanup. The raw evidence
(verifier output, commands and judge requests and responses) is a separate
`red-green-evidence` object. The record's only store reference is the
repository; no run, capture or Grading is synthesized. `run_red_green` points
the store alias `red-green/NAME` at it. `red_green.freeze_case` reads that alias,
refuses a missing record ("run case red-green NAME first") or a fingerprint that no
longer matches the folder ("run case red-green NAME again: the case changed since
its red/green check"), checks the record against the folder, and freezes the case
with `red_green_id` set; the frozen case references the record. `load_red_green`
checks a record on its own (manifest reference, cleanup);
`check_red_green` checks it against a frozen case: the fingerprint, each criterion
against the case and, when the evidence object is present, retained result/output
hashes, observed pass/fail markers and the executed command against its verifier. `load_case_red_green` does that for a frozen
case's own record, and bundle import runs it for every case. Explicit omissions
prevent a `passed` status. Case and run bundles include each case's record; its raw
evidence is exported only with `--include-sensitive red-green-evidence`.

`case red-green --show ID [--evidence PATH --offset N --limit N]` loads the record, lists
its `evidence_files` (null when the evidence object is not in the store) and reads
bounded output slices. The service holds the store native lock and an
operation lock. Atomic `STORE/red-green/UUID/operation.json` records the case
name, its store root, owned process identities and cleanup; interrupted working evidence stays in
that directory. Recovery signals only matching recorded PID/create-time pairs and
their observed descendants, and never for an operation recorded under another store root. Red/green, native run and grading reconcile this
ownership before execution. Failed cleanup blocks snapshot/publication. Retrying a
check starts fresh copies; it does not infer results from interrupted work.

## Follow-ups and done checks

A case belongs to one person: it captures their real work, including the
reviews, QA and documentation habits they actually followed, not an idealized task
stripped of those habits. Each `[[phase]]` may list `[[phase.follow_up]]` entries,
each with a `prompt` and an optional `if_asked` guiding how the simulated user answers any
dialog it triggers; its ID is `<phase>-follow-up-<n>`, numbered from 1 within the
phase. A follow-up sends its `prompt` once: a skill invocation such as
`/code-review --quick`, or a plain instruction such as "update the docs". Claude gets
it verbatim; a Codex variant on its live config gets a `/name args` prompt as the
skill mention `$name args`, and the run is refused unless its Codex config has
`skills/name/SKILL.md`. A prompt cannot be one of the built-in commands that produce
no model turn (`/clear`, `/compact`, `/exit`, `/quit`, `/resume`, `/rewind`,
`/login`, `/logout`), and cannot start with `$` or `!`: a skill follow-up is written
`/name` for every agent, and Codex receives it as `$name`.

The runner runs a done check at each done point (the simulated user says the work is
done, or a follow-up comes due). One judge call judges every criterion of the
case's phases on the current snapshot, with `pass_if` and `[graders] context`;
verifier criteria run their verifier instead. Criteria that come back `unclear` are
re-judged once, and unclear criteria that are the only blockers do not stop the run
advancing. An earlier done check is reused only when the digest of snapshot,
transcript and criterion set matches. Every done check is journaled with its intent
first and its result after, and only feeds feedback and nudge metrics: it never
decides pass or fail, and its snapshot is never graded.

`feedback_loop.next_feedback_action(case, steps, position, verdicts)` is the pure
transition function; `steps` is `follow_up_steps(case, options)`, empty when
follow-ups are off. The blocking phase is the earliest phase with a must criterion not met
(`blocking_phase`, which also catches regressions in earlier phases). A pending
follow-up is delivered once its phase precedes the blocking phase, that is, once
every must criterion of phases up to and including its own is met; otherwise a
blocker means `nudge`, and no blocker with no pending follow-up means `complete`. To
nudge, the simulated user is handed that phase's criteria not met (must and nice-to-have) as
`criterion_id`, `user_knows` and a fixed category (`not met` or `check crashed`),
never `pass_if` or the judge's observation, and asked to say in the user's own words
that the result does not match what the user wants yet and repeat what `user_knows` asks for as a
wish (never as a finding about the result), without inventing details
or claiming to have run, tried, tested or seen anything. The run journals a `nudge` event with the handed set and
whether the agent's terminal accepted the nudge turn (`accepted: false`
still credits the criteria as nudged); a fallback reply is journaled the same way
with cause `fallback`. After the last follow-up a closing done check always runs.
Every must criterion met with no pending follow-ups ends the attempt with
`stop_reason="done_check_passed"`.

Budgets come from `RunOptions.budget` (`RunBudget`): `max_turns` (default 60) caps
accepted agent turns, `max_user_replies` (40) caps simulated user calls and
`max_done_checks` (20, and 0 allowed) caps done checks, which do not count against turns or
agent time. Exhaustion ends the attempt with its own stop reason and grades as
`fail` with reason `budget_exhausted`. A bench file with `"budget": {"from_baseline": true}`
(`bench create --budget-from-baseline`) derives ceil(used x 1.5) + 5 for each figure from
each case's passed single-attempt baseline into `RunOptions.budgets`, keyed by frozen case
ID; a case without one keeps `RunOptions.budget`. Each attempt runs on
`RunOptions.for_case(case_id)`. `RunOptions.baseline_runs` records every case's baseline;
a baseline must be `baseline CASE`'s run for the current frozen case (`baseline_of`), and
share the bench's simulated user, done-check judge and follow-up setting (the judge may
differ).

`RunOptions.follow_ups` turns the case's follow-ups on. Bench files and `baseline`
turn them on by default and `bench create --no-follow-ups` turns them off; a plain
`dryheave advanced run` leaves them off unless `--follow-ups` is passed. Without follow-ups
done checks and nudges still run, the reached phases still come from the done
checks, and the launch check skips its slash-follow-up probe. `max_done_checks: 0`
(`--max-done-checks 0` on `bench create` or `advanced run`) runs no done check, nudge or follow-up:
the simulated user's done stops the attempt with `simulated_user_stop`, an agent
stop, and every phase counts as reached, so a must criterion not met in a later phase is
`missed`. A done-check judge is needed only when `max_done_checks` is above 0.
`bench create --done-check-judge MODEL[@EFFORT]` sets `ScoringConfig.done_check_judge`,
defaulting to the judge's model when omitted.

## Historical repository snapshots

`capture_repository(store, repo, commit, initial_patch=..., limits=...)` requires a
full lowercase commit SHA and creates a `RepositorySnapshot` with exact tree
identity, tracked `tree.tar`, exact ancestor `ancestry.pack`, optional
`initial.patch`, declared limits and curator provenance. It reconstructs and
validates the selected input before publishing the snapshot. Source repositories
and logs are read-only.

Capture creates its own Git metadata and points Git only at the selected source
object directory. Source/global Git configuration, hooks, templates, attributes,
replacement refs and working-tree contents do not drive capture. The archive is
built directly from tree/blob bytes, including `export-ignore` files and literal
`export-subst` placeholders. Source refs, reflogs, remotes and alternate stores
are never copied. Complete reachable ancestry is mandatory in v1; synthetic
roots are not offered. Shallow, partial/promisor and alternate object stores,
submodules, LFS pointers, external/cyclic/dangling symlinks, unsafe paths and
case-colliding tree entries fail visibly.

`materialize_repository(store, reference, destination)` requires a new destination
and returns the snapshot model. It creates independent Git objects and files,
verifies that the pack contains exactly the selected reachable closure and verifies
the tree/archive identity. An optional patch is applied in the index and its
resulting tree validated before working-tree files are written. Symlinks resolve
components in filesystem order, including intermediate links before `..`, and
must stay inside the workspace. Materialization writes exact bytes without
checkout filters and leaves only `refs/heads/starting` and an index matching that
starting commit. Normal `git log`, `git blame` and `git diff` remain useful. No source path,
remote, reflog or alternate is installed in operational Git metadata. Errors remove
only the new owned destination. Capture scratch directories live under the chosen
store and are removed when their owning operation ends.

Snapshot `source_path` and `source_git_path` are curator-only cheat-check provenance.
`known_disallowed_commits` inventories bounded locally present commits outside
starting-commit ancestry, including unreachable objects. `cheat_check_coverage` is
`complete_at_capture` or `partial`, with `cheat_check_limit` and warnings. This inventory
cannot cover commits created later. `FrozenCase.source.path_hash` copies SHA-256 of
the imported transcript's absolute path string (for OpenCode, the database file's
path, without the `#SESSION_ID` suffix), so later observed tool paths can
be compared without requiring the original Session. Preserve matching-path evidence
in later cheat-check results; a hash is not an access-prevention mechanism.

The default capture bounds are 20,000 files, 64 MiB tracked bytes, 128 MiB packed
history, 100,000 objects, 10,000 known disallowed commits and 120 seconds per Git
operation sequence. The object-store per-blob limit still applies. Native replay
isolates repository objects; it does not restrict host, source-log or network
access by an agent.

## Log and process APIs

`logs.service.import_session(store, path, AgentKind, limits)` freezes a `Session`.
`logs.service.parser_for(AgentKind)` selects the adapter; `logs.codex.parse`,
`logs.claude.parse`, `logs.droid.parse`, `logs.pi.parse` and `logs.opencode.parse`
return the same model without writing. `logs.service.discover_sources(AgentKind, root,
limits)` lists a root's sources for `logs find` and the commit survey: by default
`logs.base.discover`, which scans non-symlink JSONL files with depth/entry limits, and
for OpenCode `logs.opencode.discover`, which looks only directly inside the root for
`opencode.db` and channel `opencode-NAME.db` files (OpenCode's data directory also
holds large `snapshot/` trees) and lists each session in them. A database it cannot
open is listed as the bare database path, so the commit survey records it as a skipped
source with the read error instead of failing the scan.
`AGENT_CHOICES` and the `AGENT_OPTIONS` phrase in error messages derive from the
parser registry.
`ImportLimits` defaults to 16 MiB, 20,000 source records, 10,000 scan entries and
12 directory levels; CLI import/scan expose byte and event limits. A malformed
record is skipped with a source-line warning; unterminated final records, missing
metadata, conflicting identities and starting-commit ambiguity remain visible.

Events retain source-line/event IDs, timestamps, native IDs, turn IDs, useful text
and selected structured tool/lifecycle metadata. Encrypted reasoning, reasoning
blocks, base instructions, hook bodies and compaction replacement histories are
excluded. The adapter reads both Codex legacy response/event messages and 0.153.4
paginated capitalized item completions; duplicate message representations collapse
while distinct turns remain distinct. Claude text/tool blocks remain ordered.

Droid reads `session_start` for the session ID, log version, `cwd` and title, message
records for text/tool blocks, `todo_state` as metadata and `agent_turn_outcome` as a
turn lifecycle event; `compaction_state` records a `compacted` warning instead of
replaying replacement summaries. Droid writes hook and system traffic as `user`
messages, marked `visibility: user_only` for hook and interface notices and
`visibility: llm_only` for injected system text. Those events are retained, not
filtered, and their text is carried in a `<harness-event>` wrapper so the shared
`logs.user_events.classify_user_event` patterns report them as `harness_injected` rather than as
the human speaking. A Droid log carries no Git metadata, so `recorded_starting_commit` is
always `None` and every Droid session records a `starting_commit_unknown` warning. For every
agent, `logs.base.candidates` starts a task candidate only at a user event that is not
wholly a `<harness-event>`, so injected traffic stays inside the prompt it followed.

Pi writes one version-3 JSONL file per session. Its `session` header supplies the
session ID, log version, `cwd` and `parentSession` (the parent file, reported as
`parent_session_id`); `session_info` supplies the title. Message entries map `user`
text blocks to user events, `assistant` text and `toolCall` blocks to assistant and
tool-call events, `toolResult` to tool results, and a user's `bashExecution` to a
tool call and result tagged `initiator: user`. An assistant `stopReason` of
`aborted`, `error` or `length` adds a lifecycle event. `model_change` and
`thinking_level_change` become metadata events. Extension `custom_message` entries
reach the model as user text, so they are user events in a `<harness-event>`
wrapper. System prompt messages, thinking blocks, images and `custom` state are
dropped. Entries form a tree through `parentId`; events follow file order, and an
entry whose parent is not the previous entry records a `branched` warning, as
compaction records `compacted`. Pi usage reports reasoning inside `output`, keyed by
`responseId` or the entry ID. Pi records no Git metadata (`starting_commit_unknown`).

OpenCode keeps sessions in a SQLite database (`opencode.db`, or
`opencode-CHANNEL.db`), not JSONL. A source is the reference `DATABASE#SESSION_ID`
(`logs.opencode.source_path` / `split_source`). The parser opens the file with
SQLite's `mode=ro&immutable=1` URI, which creates no `-wal` or `-shm` file beside it.
Because an immutable reader ignores the write-ahead log, a database whose `-wal` file
is not empty (OpenCode is running or did not checkpoint) is refused with a request to
quit OpenCode first. Two storage layouts are read, and only their session tables are
queried, never the account or credential tables beside them. Current OpenCode keeps
sessions in `session_v2` and one `session_message` row per message, read in `seq`
order; it migrates older sessions there but leaves the legacy tables in place, so this
layout wins whenever its tables exist. Older databases have only `session`, `message`
and `part`, read in OpenCode's order (message creation time, then part ID). Each row
is one numbered source line, and `max_events` and `max_bytes` bound the rows and their
stored JSON size before anything is loaded; for the current layout the event bound
counts each message plus two events per content item. The content hash covers the
session row and those rows.

In the current layout a `user` message is a user event, a `synthetic` message is a user
event in the `<harness-event>` wrapper, and `system` and `agent-switched` messages are
metadata. An `assistant` message's text items become assistant events, its tool items
a tool call and, once completed or failed, a tool result (the error message when
failed); its reasoning items are dropped, its `error` adds a lifecycle event, and its
`tokens` become usage. An `idle` message is a lifecycle event with its outcome.

In the legacy layout, text parts become user or assistant events; a user text part marked
`synthetic` or `ignored` carries the `<harness-event>` wrapper. A tool part becomes a
tool call and, once completed or failed, a tool result. File, agent and subtask
parts are metadata, a compaction part is a lifecycle event plus a `compacted`
warning, and a message `error` adds a lifecycle event after that message's parts.
Reasoning, step and patch parts are dropped. OpenCode records `reasoning` apart from
`output`, so usage adds the two. Step snapshot hashes belong to OpenCode's own
snapshot repository, not the project, so no starting commit is recorded
(`starting_commit_unknown`); `session.parent_id` becomes `parent_session_id`.

Codex dialogue deduplication indexes ordered candidates by native ID, text and
turn. It consumes the earliest compatible event representation, including
missing-turn fallbacks, without rescanning all previous candidates per message.

Usage keeps raw category records and provenance. Codex response IDs take precedence
over legacy cumulative token counts; the latter remain marked `superseded` when
response records exist. Without response records, cumulative records remain
cumulative and must never be summed as separate calls. Claude snapshots deduplicate
by message ID. Input categories are non-overlapping: Codex uncached input subtracts
cached and cache-write input only when both categories are observed; otherwise it
remains unknown. Claude input is already uncached. Unknown categories remain null.
Claude `cost_state` metadata is preserved separately from
per-message usage. Mixed or incomplete recorded coverage does not establish a
complete session cost.

Sanitized real-format fixtures and public version/shape provenance live in
`tests/fixtures/`. They derive from installed Codex 0.153.4 and Claude 2.1.263
JSONL records. Free text, identifiers and paths are synthetic replacements; the
fixtures establish protocol-shape compatibility, not recovery of private task
intent. Private source path/line mappings remain ignored under `.cache`.

`processes.run_command(CommandSpec, root, input_bytes=..., environment=...)`
returns `CommandResult` with stdout/stderr bytes, exit code, `exited`/`timeout`/
`output_limit` outcome and cleanup-coverage text. It drains both pipes, writes
stdin without deadlock, bounds total output and wall time, and stops its owned
process group before reaping on failure. A normally reaped PID is never signaled.
Descendants retaining inherited pipes remain bounded; detached children or children
that close those pipes are unobserved. Later native runner code must retain its
own writer/session ownership and cannot infer complete quiescence from this helper.
