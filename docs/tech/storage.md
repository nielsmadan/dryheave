# Artifact and run storage

The dependency graph is `errors/constants → models/filesystem → serialization →
storage/journals → cli`. Internal modules never import the package root.
`filesystem.py` imports only standard-library modules and the shared errors.

## Immutable objects

```python
from pathlib import Path

from dryheave.models import ObjectKind, StrictModel
from dryheave.storage import ObjectStore


class Note(StrictModel):
    text: str


store = ObjectStore(Path(".dryheave"))
identifier = store.put(
    ObjectKind.CAPTURE,
    Note(text="Ask for missing requirements."),
    files={"examples.txt": b"Can you clarify the input format?"},
)
restored = store.load(identifier, Note, kind=ObjectKind.CAPTURE)
store.set_alias("capture/everyday", identifier)
```

`put(kind, payload, files=..., references=...)` accepts a StrictModel payload and
bytes for logical file paths. Domain services own concrete payload schemas and
use `load(reference, Model, kind=...)` to validate them again when loading.
`get(reference, kind=...)` returns the strict generic envelope. `read_blob` returns
verified bytes by logical filename. `read_blobs(reference, names=None)` verifies
the closure once per scoped batch, then hashes the actual returned bytes. It does
not cache verification across agent execution. `read_evidence` verifies an
object’s own manifest/blob map and returns an explicit `dependency_error` if its
closure cannot validate; only cheat-check/report code consumes this evidence boundary.
It does not authorize normal loading or grading of invalid dependencies. `verify(id)` checks the entire object closure.
It streams blob content and retains only hashes, so a closure check never
allocates blob bytes. `resolve` only resolves a name; it does not itself prove
integrity or existence.

`read_envelope(reference)` and `read_payload(reference, Model, kind=...)` read,
hash-check and canonicality-check only that object's own manifest, then validate
its payload. They deliberately do **not** verify the closure, so they prove
nothing about referenced inputs; a caller that needs those inputs proven still
calls `verify`, `get`, `load` or `read_blobs`. They exist for bounded catalogue
scans and read-only views where pulling an entire closure would be
disproportionate, and never for loading or grading decisions.
`read_blob_bounded(reference, name, limit=...)` returns one hash-checked blob
under an explicit caller limit without reading the object's other blobs or its
closure; a blob over that limit is a limit error, and a missing or unreadable
blob is an integrity error rather than an I/O failure.

Every object is `objects/<id>/manifest.json` plus `blobs/<content-sha256>`. The ID
is SHA-256 of canonical manifest bytes: UTF-8 JSON, sorted keys, no whitespace,
finite numeric values and no ASCII escaping. The manifest includes `kind`, integer
`schema_version: 1`, `payload`, a logical filename-to-hash `files` map, and sorted
unique `references`. Blob names and contents affect identity. Equal blobs within
an object share a file. References must be explicit immutable IDs and must already
exist; domain services include every referenced immutable input in this closure.
The generic store does not infer references from arbitrary payload strings.

Unknown envelope fields/versions, duplicate JSON keys, noncanonical encodings,
unexpected object files, malformed hashes and altered/missing blobs are errors.
Logical file paths are normalized relative POSIX names without traversal, control
characters, backslashes, colons or file/ancestor collisions. Object and blob reads
reject symlinks and special files. The current per-manifest bound is 16 MiB and
per-blob bound 256 MiB. These bounds are shared constants and should be considered
when freezing saved-files limits in domain services.

Publication builds a private sibling directory, fsyncs content and directories,
then atomically renames it while holding the objects lock. An ordinary failure
removes its owned staging directory. A process killed before cleanup can leave
`.pending-*` directories; readers never treat them as published objects. Repeating
an identical put verifies the existing object instead of overwriting it.

`aliases.json` is separately mutable, versioned and atomically replaced under a
stable lock. Updating a different target requires `replace=True` or CLI `--replace`.
Deleting an alias preserves its old objects. Aliases cannot resemble object IDs.
Store reads do not create a missing store. New files/directories use 0600/0700.

## Store format marker

`<store>/format.json` holds `{"format": 3}` and is written by `ensure_store_format`
when a store is created: on the first object put, workspace init, run-store
creation and bundle-import staging. Opening a store that has objects or runs but no
format 3 marker fails with one `InputError` saying it was made by an older Dryheave,
naming the paths to remove to start fresh, and naming the commit whose CLI still
reads it: `LAST_FORMAT_2_COMMIT` for a format 2 store, `626c1b1` for an unmarked or
older one. `dryheave.toml`, `.dryheave-workspace.json` (both schema 3) and result
bundles (schema 2) check their version before validating anything else and refuse an
older one with the same message. There are no readers or migrations for earlier
schemas, and every persisted model keeps unknown fields and versions as errors.

## Frozen cases

A `CASE` object's payload is `FrozenCase` schema 3: the parsed `case.toml`
(`CaseFile`), `source.json` (`CaseSource`), the resolved `voice_id`, an optional
`red_green_id` and `files`, the sorted case-folder paths stored as blobs at the
same paths (`graders/...`, `solution.patch`, the starting-changes patch). Every path
the case file names must be in `files`. The manifest references the repository and
the voice (plus `red_green_id` when set), sorted; `load_frozen_case` refuses any
other reference closure or blob list. The source session is recorded in
`source.session` but is not a reference, so exporting a case does not carry the full
source transcript (see [results](results.md)). Consumers read the frozen `CaseFile`
directly; `cases.load_case` adds rubric text and saved-file exclusions from its
blobs, and `cases.follow_ups` derives follow-up ids (`<phase>-follow-up-N`).

## Voices

A `VOICE` object's payload is `voices.Voice` schema 1: `name`, `instructions`,
`disclosure_policy`, `unknown_answer_policy`, exact user `examples`,
`reviewed_agent_safe`, the `set_id` of the log set it was drawn from (absent for a
hand-written voice) and the curator's `safety_review`. It has no blobs and no
references. `freeze_voice` stores it and points the alias `voice/NAME` at it; a
different voice under a taken name is refused unless the caller replaces the
alias. The workspace catalog keeps only name → `voice_id` with the computed
evidence and triage. A case's `voice` resolves through the catalog name, then the
`voice/NAME` alias, or a voice ID, so freezing works without the workspace.

## Runs and recovery

```python
from dryheave.journals import RunStore

runs = RunStore(store.root)
run_id = runs.create(bench_id)
with runs.open(run_id, bench_id=bench_id) as journal:
    with store.native_lock():
        journal.append(
            "launch-intent",
            {"session": "unique-owned-terminal-session"},
            trial_id="trial-1",
            attempt_id="attempt-1",
        )
        journal.checkpoint({"stage": "launching"})
```

The run service verifies/freezes the bench before `RunStore.create`. The
journal layer validates and pins the bench ID without depending on a domain
service. `runs/<run-id>/metadata.json` contains this ID, an aware creation time and
the absolute store root the run was created under (`store_root`).
`RunStore.inspect` returns a read-only, hash-validated complete event prefix without
locking, repairing a tail or trusting a racing checkpoint. Its handle refuses
writes. Status/report may inspect a run while its writer is active.
`RunStore.list_runs` returns the sorted published run IDs under `runs/`, ignoring
`.pending-*` staging directories and any other name, and an absent directory is an
empty listing rather than an error. `RunStore.read_metadata` reads and validates
only `runs/<run-id>/metadata.json`. `RunStore.summarize(run_id, limit=...)` adds a
bounded, hash-chained prefix of `events.jsonl` without copying events: it stops at
the last complete line inside the limit and reports `bytes_read` and `truncated`,
so a truncated summary's event count is a lower bound and not the durable
sequence. It reads the journal prefix against the full limit first and only reads
`checkpoint.json` — charged against the same limit — when that prefix is truncated,
so a journal that fits is never charged for a checkpoint it will not return. That
checkpoint is identity-checked against the metadata and hash-checked when its
sequence falls inside the prefix; past the prefix its hash cannot be checked, so it
serves only bounded displays. Cheap bounded listings use it; anything needing the complete durable
prefix uses `inspect`, whose optional `limit=` lowers the read ceiling below
`MAX_JOURNAL_BYTES` so a caller refuses an oversized journal with `limit_exceeded`
before parsing it; `report_run(..., journal_limit=...)` passes the same ceiling
down.

### Moved stores

A store can be moved or copied with its workspace. Persisted attempt paths are
relative: `AttemptState.workspace` is `attempts/<attempt-id>/workspace` (anything else
is refused on replay), `ExecutionJournal.workspace_path(state)` is the one accessor that
resolves it under the current run directory, `AttemptState.runtime` names the terminal
runtime folder inside the run's runtime root, a `done-check-intent` lists its private
folders as `scratch/done-check-<hex>` under the store root, and a role runtime's
`runtime-bindings.json` names its config folder as `config`, relative to itself.
`LaunchPlan` paths stay absolute (they are the launch contract and part of the
capture); recovery rebases a recorded config root that lies inside the attempt's
folder under any recorded store root onto the current attempt folder, and treats any
other as unavailable (`recovery_log_root_outside_store`).

`run_bench`, `grade` and regrade append a `run-location` event (`RunLocation`: the
current `store_root`, the absolute `cases/NAME` folders of the bench's cases, and a
runtime root when a resume supplies a different one or the old one was chosen under
another store) whenever any of these changes; a bench run records its
case folders when it starts. An event's host paths override
`RunOptions.runtime_root`/`transport` in memory; the frozen `run-options` event is
never rewritten, and resume compares options without those two host paths. A native
run resumed without host paths is refused while its host paths were chosen under
another store root.
`ExecutionJournal.store_roots()` and `case_folders()` give every recorded location,
which the cheat check matches as forbidden reads alongside the current store, and
`original_workspaces(state)` the attempt's workspace under each, which grading uses
for path stripping and the cheat check as the agent's own workspace.

Recovery acts only on paths derived from the current store: a recorded scratch path of
any other shape is reported as `done_check_scratch_outside_store` and left alone. A
process identity journaled while the run was recorded under a different store root
(`ExecutionJournal.foreign`) is never signalled; if it is still alive with its
creation time, cleanup reports `recorded_process_outside_store` and stays unresolved.
Copying a run therefore never stops, deletes or reconciles anything of the original.
Red/green recovery (`red_green_recovery.py`) follows the same rule as native recovery.

### Attempt layout and compaction

Each attempt lives in `runs/<run-id>/attempts/<attempt-id>/`, with folder names
defined once in `attempt_layout.py`: `workspace` (the agent's repository), `setup`
(setup command artifacts), `agent-home` (the agent's materialized config and home),
`terminal` and `recovery-terminal` (terminal driver artifacts), `simulated-user`
(simulated user call artifacts), `roles` (owned role runtimes, reconciled on
recovery), `grading` (verifier, rubric and judge files; a regrade uses
`regrades/<regrade_id>/grading`) and `scratch`. A capture keeps `setup`, `terminal`,
`simulated-user` and `recovery-terminal` under `evidence/<name>/`.

`compaction.compact_run` holds the run lock and skips, naming the reason, a run whose
lock is busy, one with an open regrade, an unfinished run (an unstarted trial or an
attempt not finished and graded) and one with unresolved cleanup (processes recorded
since the last cleanup, or a launched attempt whose writers were not confirmed
stopped). Otherwise it requires the capture (or quarantine) and grading of each
attempt to verify, re-hashing them for each run, refuses before deleting anything when
`attempts/` or an attempt directory is a symlink, then deletes each attempt's
`workspace`, `grading` and `regrades` directories plus every `plugins`, `skills` and `cache` directory found at
any depth inside `agent-home` (never following symlinks) and every `auth.json` and
`.credentials.json` there, whether a regular file or a link (a link is unlinked and its
target left alone). It appends `compaction-intent` listing the paths before deleting
and `compacted` with the paths and bytes freed afterwards; a run with nothing left to
remove gets no event. The rest of `agent-home` — session logs, file history and
backups — is kept. Nothing it deletes is read after grading: reports and the viewer
use the journal and stored objects, and a regrade rematerializes its grading workspace
from the stored capture.
`compaction.prune_failed_launches` deletes every `failed-launches/<id>` directory (the
evidence a failed `bench run` launch check leaves) under the store native lock, taken
without blocking; launch checks hold that lock, so one in progress is never touched
and a busy lock is reported as skipped. `dryheave clean [RUN]` runs both.
`compact_run` takes only the run lock, never the store native lock: a finished run has
no live writer once its cleanup is resolved, and holding the native lock would make
`clean` skip every run for as long as any bench, grade or launch check runs. Each run is
verified separately, with no verification result shared between runs. `clean` replaced
the earlier `advanced store compact` and `prune-checks` commands and has no age cutoff;
the busy locks are the only reason to skip.

`RunStore.open` holds an exclusive stable run lock for its entire context and
rejects a conflicting supplied bench. All writes use the yielded journal.
`ObjectStore.native_lock` additionally serializes native agent execution across
all runs in that store. Acquire the run lock first, then the native lock. Locks
are non-reentrant and fail immediately with `lock_busy`; no stale lockfile deletion
is needed, since OS locks release when the owner exits.

`append(event, data, trial_id=..., attempt_id=...)` writes a canonical JSON line,
with monotonic sequence number, timestamp and the previous event's SHA-256, and
fsyncs before returning. The first event's previous hash is null. Events are bounded
to 1 MiB and journals to 128 MiB. An append I/O failure invalidates the handle;
release and reopen it to reconcile the durable journal before taking more actions.

`checkpoint(state)` and `write_result(state)` atomically replace their respective
JSON files with the run/bench identity, durable sequence and event hash. Both
can be read back through `read_checkpoint` / `read_result`. Checkpoints may lag the
journal after interruption; the caller replays later events. A checkpoint ahead
of the journal, pointing to another run, or carrying a mismatched hash is corrupt.
The journal does not decide trial-stage transitions or launch/retry policies;
the deterministic runner owns that state machine using the shared TrialStage enum.

Recovery validates every complete line and only tolerates bytes after the final
newline. Those bytes are preserved as `torn-<id>.bin`, exposed as
`journal.recovered_tail`, and removed from the active journal under its run lock
before another append. A complete malformed line is never silently discarded.
Event snapshots returned to callers are copied so mutation cannot alter the
in-memory sequence used for later hash chaining.
`sequence` exposes the durable event count without copying events.
`events_since(sequence)` returns defensive copies of the subsequent events and
rejects cursors outside the current prefix. Grading indexes use that suffix
to observe appends while preserving the read-only report's original prefix.

Process ownership is journaled as `owned-processes` attempt events whose data is
`{"identities": [ProcessIdentity, ...]}`: one to 1,024 identities that the attempt
has not recorded before, so the event count grows with publications rather than
with observed processes. `ProcessOwner.publish` hands every unpublished identity
to its callback as one batch. A forced publication, used when a command's direct
child is claimed, when the terminal process starts and when it reports its launch, before every simulated user
call, and before and after cleanup, is written before the caller continues.
Polling publications are throttled to one
batch per second, so an attempt's ownership events stay bounded by its duration
and its forced publications. A descendant observed between throttled polls stays
in its owner and reaches the journal at the next due or forced publication. If
the runner dies in that window, reconciliation reaches it only through a recorded
ancestor that is still running, so a descendant orphaned within the last second
before a crash can be missed. Reconciliation stops every recorded identity whose creation time still
matches. Older journals hold one `owned-process` event per identity, with the
`ProcessIdentity` itself as data; both forms replay into `AttemptState.owned` in
journal order, and either marks the attempt unreconciled until its next cleanup
event. Existing journals are not rewritten.

`ExecutionJournal.save` checkpoints `{"attempts": {attempt_id: stage}}` after each
attempt-state event. Run-list rows whose journal exceeds the row budget take their
attempt counts from that checkpoint, overlaid with later `attempt-state` events in
the prefix, and report the sequence the counts are exact through.

Grading events (`criterion-intent`, `criterion-result`, `criterion-judge-intent`,
`criterion-grade`, `rubric-intent`, `metrics-intent`, `metrics-result`, `judge-intent`,
`judge-result`) written by a
regrade add a `regrade_id` key to their data. `ExecutionJournal` indexes them by
attempt, regrade scope and name; an unscoped journal never returns regrade events,
and a scoped one returns only its own regrade's events with that key removed.
Cleanup and ownership events are never scoped. Run-level `regrade-start`
(`regrade_id`, optional replacement `case_id`) and `regrade-finished` events
bracket a pass; an attempt-level `regrade-graded` event records each new
`grading_id` so a resumed pass skips attempts it already finished. Each
grading a regrade produces also records that pass's `regrade_id` on itself, so
a resumed pass still recognizes an attempt as done from the attempt's current
grading alone when the process died after saving it but before the
`regrade-graded` event was appended, instead of chaining a second grading
onto the first.

These checks detect corruption and serialize cooperating processes. They are not
a security sandbox: a native process with filesystem access can still alter data,
reach source repositories or access other host resources. Journal hashes are not
signatures. Immutable input checks and native cheat check remain separate concerns.

### Live config snapshots

A run with a live-config profile keeps one snapshot per agent beside its journal:
`runs/<run-id>/live-config/` for Claude, `runs/<run-id>/live-config-codex/` for
Codex and `runs/<run-id>/live-config-pi/` for Pi. A `bench run` launch check writes the same layout under `failed-launches/<id>/`. Each
snapshot holds the copied entries, a `manifest.json` (`LiveConfigManifest`) and,
for Claude only, `state.json` with the shareable part of `.claude.json`. The
snapshot is staged as a `.partial` sibling and renamed into place once complete;
nothing rewrites it afterwards, including `manifest.json`.

When a run first takes a snapshot, it appends a run-level `live-config` event
whose data is the manifest's own serialization, the same form as `manifest.json`:
a Codex manifest carries `"agent": "codex"`, a Pi manifest carries `"agent": "pi"`,
a Claude manifest omits `agent`, and all omit `state_sha256` when it is unset. A manifest without `agent` parses as
Claude.
The fields are `schema_version: 1`, `source`, `entries`, `files`, `bytes`,
`tree_sha256`, `settings_sha256`, `instructions_sha256`, `skills`,
`enabled_plugins`, `mcp_servers`, `hook_events` and the optional `state_sha256`
(the hash of Claude's `state.json`). The first `live-config` event per agent is
the authoritative manifest: resume, every attempt's materialization and the
`bench run` summary read it, never `manifest.json`. A snapshot directory found with
no event (a crash after the copy) is verified against its own `manifest.json`
before that manifest is journaled. Verification recomputes `tree_sha256` over the
entries, where each file contributes its content hash and each link its link
text, never its target's bytes (only Claude snapshots keep links). It also
checks `state.json` against `state_sha256`; a manifest written before
`state_sha256` existed is checked by its MCP server names only. Any mismatch,
missing file or swapped link is `snapshot_changed`.

Codex keys hook trust by the absolute path of the hooks file, so after copying a
Codex snapshot into an attempt, materialization moves each
`[hooks.state."<source>/…"]` table in the copied `config.toml` to the copy's path
with its `trusted_hash` unchanged. Hooks trusted live stay trusted and the rest stay
untrusted. Trust written as anything other than one table per entry is refused,
since the agent would otherwise stop at Codex's "Hooks need review" dialog.

## CLI registration and errors

Domain CLI modules import `CommandRegistry` from the low-level `commands.py`
module; `cli.py` preserves its existing public imports. Built-in registration
composes storage and case modules without domain services importing the CLI.
Add a parser with
`registry.add(name, help_text=..., audiences=..., skills=..., scenario=...)`,
configure argparse options, and associate a handler with
`registry.handler(parser, handler)`. Audiences are `user`, `agent` and `advanced`.
A user-run command appears in `dryheave --help`. An agent-run command names the
skills that call it (`create-voice`, `create-case`, `run-baseline`, `create-bench`,
`run-bench`, `explain-results`) and a one-line scenario; `dryheave help agents`
lists these by skill. A command may be both user-run and agent-run. An advanced
command has no other audience and registers under `dryheave advanced`. Skills
must be distinct and the scenario one non-blank line.
`registry.group(name, help_text=..., audiences=...)` registers a command with
subcommands and returns a handle whose `add(...)` takes the same metadata per
subcommand and lists it as `NAME SUB` (`case red-green`); a subcommand's
audiences stay within its group's. A group lists itself in `help agents` only
when it is given skills and a scenario. `help agents` is static: it reads no
workspace or store. Handlers take `(args, store)` and
return a JSON-compatible dictionary. `main(..., registrars=(register,))` composes
them. Domain services do not import cli.py.

Global `--store PATH` and `--json` options can appear anywhere before `--`. The
separator preserves following literal arguments. A successful response is
`{"ok": true, "data": ...}` on stdout. Failure is `{"ok": false, "error":
{"code": ..., "message": ...}}` on stderr; an error that carries a partial result adds
it as `error.data` (`clean` lists what it cleaned and what failed). Input/argparse failures exit 2; integrity,
not-found, conflict and I/O errors exit 1. Subclasses keep their parent's exit
code with their own `code`: `snapshot_changed` (a live config snapshot no longer
matches its journaled manifest) is an integrity error and exits 1, while
`missing_skill` (a Codex follow-up skill absent from the config), `unsafe_path`
and `limit_exceeded` are input errors and exit 2. Pydantic diagnostics expose field
locations and validation codes, excluding supplied values. Help and version use
argparse's text output.

CLI store selection uses an explicit `--store`, then the nearest workspace's
`dryheave.toml` store path, then the XDG fallback. Configuration is a strict
versioned TOML boundary; relative paths resolve from that file's directory.
Workspace setup and directory ownership are separate from immutable object
storage. `.dryheave/` holds only store, runtime and catalog state; authored
files live in git-tracked `voices/`, `cases/` and `reports/` (`workspace_git.py`
owns repository setup and the explicit-path checkpoint commits). See [workspace setup](../user/workspaces.md).

## Filesystem portability

Directory traversal uses descriptor-relative operations with `O_NOFOLLOW` and
`O_DIRECTORY`. Ancestors use `O_SEARCH` on macOS or `O_PATH` on Linux. This permits
traversal without requesting ancestor directory contents. Only selected directories
are opened readably for enumeration or fsync. Missing directories are created only
after an actual not-found result. POSIX flock provides process ownership.

The macOS verification used CPython 3.13.6 and its exposed `os.O_SEARCH`. Linux
coverage runs in CI using the same tests and `os.O_PATH` fallback. Windows is not
a supported platform for this persistence implementation.

## Red/green records

`ObjectKind.RED_GREEN` holds a strict version-1 `RedGreenRecord` payload: the case
folder name and fingerprint it checked, the repository ID, one `CriterionRedGreen`
per checked criterion in case order (phase criteria, then after-the-run criteria
with `pass_if` or a verifier) and the judge calls. Its only manifest reference is
the repository and its only blob is `cleanup.json`. Raw evidence lives in a
separate `ObjectKind.RED_GREEN_EVIDENCE` object (a strict version-1
`RedGreenEvidence` payload with the same case name and fingerprint and a `files`
map matching its blobs: verifier executions per criterion and side, and judge call
evidence under `judge/<side>/`). The record names it in its payload `evidence_id`,
not as a store reference, so the record's closure does not carry it. The store alias `red-green/NAME` points at the
latest record for a case folder; aliases may carry one lowercase `KIND/` prefix. A
frozen case names its record in `red_green_id` and references it, so the case's
closure carries it. `check_red_green` checks a record against a frozen case: the
fingerprint, each criterion's id, phase, `must` and source (`verifier` or `judge`),
one judge call per checked side when the case has judged criteria, judgments
against their calls, resolved cleanup and, when the evidence object is in the
store, red/green results against retained output; without it the check reports
the evidence as omitted. These records do not create run journals or agent
captures. Case and run bundles include each case's record; the evidence objects
travel only with `--include-sensitive red-green-evidence`, which is also
required to export one on its own. Import verifies the declared sensitive class,
each case's record and the full exact input/evidence closure before publishing
objects.
