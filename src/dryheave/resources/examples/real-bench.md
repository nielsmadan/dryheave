# Compare one real agent change

## Start with the operator-guided path

Ordinary users can let the packaged skills write internal drafts and specs:

```sh
dryheave init ./bench
cd bench
dryheave logs pick work /explicit/session.jsonl --agent codex --json
dryheave case suggest "Find a small command bug" --set work --name command-bug --micro-bug --json
```

In Codex invoke `$dryheave-create-voice` for set `work`, then
`$dryheave-create-case` for request `command-bug`, and
`$dryheave-run-baseline` for the frozen result. Other operator agents use their
own installed-skill invocation syntax. The skills use public commands and write
the internal JSON shown later in this document; users need no preparation script.
The case skill inspects and resumes the supplied `command-bug` request with
its saved set, policy, suggestions and current revision. It creates a new
request only when none was supplied; an unknown supplied name needs correction.

Recover names/revisions with `logs show`, `case suggestion show`,
`case suggestion show command-bug`, and `voice show`. Read the set's evidence with
`logs read work --session ID --limit 20 --offset 0`; follow `next_offset`.
Long messages support `--event EVENT --text-offset N --text-limit N`.
Read recorded `cwd` and `git.commit_hash` with
`logs read work --kind metadata --session ID --key cwd` and `--key git`. Codex session
metadata is separate from the event stream. This command returns bounded
`metadata_json`; follow `text_next_offset` with `--text-offset N --text-limit N`
and join chunks before parsing. Missing metadata keys are reported explicitly.
A default suggestion request seeks up to six varied supported tasks; `--micro-bug`
seeks one and still needs explicit scope/starting-commit reasoning. Unsupported candidates
are rejected with a reason or never recorded. Never fill a quota or
substitute synthetic tasks. Changing source membership needs a new set/request.

A voice drawn from a set requires exact nonempty actual user-role excerpts,
safe policies and curator review of solution leakage and injected instruction
blocks. `case suggestion record NAME --request REQUEST` captures source/event
boundaries, the repository and starting commit and dirty-state reasoning;
`case suggestion accept NAME --expect-revision N` captures the snapshot and writes
`cases/NAME/`, unfrozen, and `case suggestion reject NAME REASON --expect-revision N`
keeps a rejection. Check the folder with `case check cases/NAME`. Before freezing, run
`dryheave case red-green cases/NAME [--judge MODEL[@EFFORT]] --json`, save `data.id`,
and inspect `dryheave case red-green --show RED_GREEN_ID --json`. The red/green check
grades every phase criterion, and every after-the-run criterion with `pass_if` or a
verifier, on the starting snapshot (red: it should not be met) and with
`solution.patch` applied (green: it should be met); rubric files are not checked. A
criterion with a `verifier` runs it, and the criteria without one are judged
together in one judge call per side, so `--judge` is required when such criteria
exist. `data.flagged` lists criteria met on red or not met on green. Only `passed`
establishes red failure and green success for every checked criterion; a flagged
criterion makes the check `failed`; unclear verdicts and a missing solution patch
are `unavailable`. Use `--evidence PATH` from its `evidence_files` list for retained
verifier output. Freezing refuses a case without a current red/green check; correct a
criterion by editing the folder and checking it again.
Verifier copies do not execute case setup; required tools/environment references
must already be available.
After freezing, run a baseline for the case with `dryheave baseline NAME --agent AGENT`,
review it with `dryheave transcript RUN_ID`, iterate, then create a bench with
`dryheave bench create BENCH --case NAME --variant NAME=MODEL --budget-from-baseline` and run
it with `dryheave bench run BENCH`; the README walkthrough lists each step.
Frozen cases/profiles are reusable across repetitions; changed inputs need a new
bench and retries retain earlier evidence.

For an existing owned skill installation, `advanced skills update --target .agents/skills`
updates intact owned bytes and installs missing bundled skills. Edited/foreign
collisions remain errors. Reload your operator's skill discovery as needed.

## Lower-level case and comparison reference

Use an installed `dryheave` executable. Section 1 assumes an initialized workspace,
whose store is implicit; later commands name `--store bench-store` explicitly and
work the same without it inside the workspace. Keep any explicit store private and
outside any source repository you are benchmarking. In a workspace authored files live at
`voices/NAME.json`, `cases/NAME/` (draft, hidden files, solution patch and metric
scripts), `reports/` and scratch `replays/`, and checkpoint commands report
`commit_paths`. JSON responses place returned IDs under `data.id`. Save those IDs
when indicated. Do not reuse the offline demo's synthetic model names, agent
executable or prices.

## 1. Curate and freeze one historical task

```sh
dryheave logs find --agent codex --root SELECTED_LOG_DIRECTORY --json
dryheave logs find --file SELECTED_LOG.jsonl --agent codex --json
dryheave logs show --session SESSION_ID --json
dryheave logs pick my-logs SELECTED_LOG.jsonl --agent codex --json
dryheave voice draft --set my-logs --name my-voice --json
dryheave voice save DRAFT_PATH --expect-revision REVISION --json
dryheave case draft SESSION_ID --repo SOURCE_REPO \
  --commit VERIFIED_FULL_START_SHA --name my-case --voice my-voice --json
```

Replace uppercase arguments with your selected paths and returned IDs. Before
`voice save`, complete the voice policies in the draft, add exact user excerpts
from the selected sessions, review them for solution text, write `safety_review`
and mark `reviewed_agent_safe: true`; `voice save` saves the voice as
`voice/my-voice`, and `--voice` takes its name. Run
the case commands from the workspace root; the case folder is then `cases/my-case/`
with `case.toml` and `source.json`, and its grader files go in
`cases/my-case/graders/`. Review the opening prompt, event range, exact source
quotes and historical SHA. Never substitute today's HEAD for missing evidence.
Declare the ordered `[[phase]]` tables and give each `[[phase.criterion]]` a
`user_knows` (what the simulated user knows) and either a precise `pass_if` (the
judge's pass condition) or a `verifier` naming a script under `graders/`; mark the
ones that can fail the run `must = true`. Every phase needs at least one. Optional
`[[phase.follow_up]]` prompts are sent after their phase. List criteria with no
source quote in `source.json`'s `written_by_hand`. A verifier must emit its
`pass_marker` after all checks pass, and its separate `fail_marker` only for known
assertion failures. Leave import/setup failures outside that wrapper. Keep any
`solution.patch` and grader files curator-only.

```sh
dryheave case check cases/my-case --json
dryheave case red-green cases/my-case --judge MODEL --json
dryheave case red-green --show RED_GREEN_ID --json
dryheave case freeze cases/my-case --json
dryheave case show my-case --json
```

Snapshots retain exact reachable Git ancestry through the selected commit. Later
objects, refs, remotes and source working-tree edits are excluded. Source logs and
repositories remain read-only. Native processes can still access the host.

## 2. Select actual installed inputs

Create `capture.json` with the exact installed binary/version and selected model.
The following shape selects specific native files and one complete skill directory.
Replace the values and paths with your selections; do not inventory all of HOME.

```json
{
  "recipe": {
    "agent": "codex",
    "executable": "/absolute/path/to/codex",
    "version": "0.153.4",
    "model": "YOUR_BASE_MODEL",
    "effort": "high",
    "home_policy": "native"
  },
  "include_roots": {"selected": "/absolute/path/to/selected/native/config-root"},
  "assets": [
    {"root": "selected", "path": "config.toml", "kind": "config", "layer": "global", "target_root": "config", "target": "config.toml"},
    {"root": "selected", "path": "AGENTS.md", "kind": "instruction", "layer": "global", "target_root": "config", "target": "AGENTS.md"},
    {"root": "selected", "path": "skills/review", "kind": "skill", "layer": "global", "target_root": "config", "target": "skills/review"}
  ]
}
```

Declare additional include roots for explicitly selected symlink dependencies;
select plugin resources and referenced scripts too. The capture freezes their
actual bytes and hashes. It does not discover the complete effective config or
translate native configuration between harnesses. Project assets use the project
layer and their real native target; choose `overlay: "replace"` explicitly to
replace historical project bytes. Existing project instructions are preserved by
default. The profile disables Dryheave's operator skills for agents by default.

```sh
dryheave --store bench-store advanced profile capture base --spec capture.json --json
dryheave --store bench-store advanced profile inspect base --json
dryheave doctor --agent codex --tui-test /absolute/path/to/tui-test --runtime-root rt --json
mkdir preview-workspace
dryheave --store bench-store advanced profile preflight base --destination preview-profile \
  --workspace preview-workspace --probe-version --json
```

Doctor invokes only the supplied tui-test executable's bounded `--version` and
locates other binaries. Explicit profile version probing invokes the selected
agent's `--version`, never a model session. Use tui-test 0.1.x (0.1.0 or later). Use a short
runtime root: the absolute root plus `/` and each 10-character attempt child must
fit 70 bytes. Preflight reports exact argv, chosen native roots and fidelity issues.

HOME is retained for normal browser, device and developer-tool state. Fresh
CODEX_HOME/CLAUDE_CONFIG_DIR roots leave ambient influences unresolved. Captured
mode records these limitations; strict mode currently refuses unresolved native
sources/auth/permissions. Native execution is repository-object isolation, not
host isolation. Trust/approval/auth dialogs can stop as `needs_input`.

Authentication stays an explicit runtime binding. Choose supported launcher or
environment-name references; never put credential values in these JSON files.
For an existing Codex file-login binding, `recipe.runtime_files` can contain:

```json
[
  {"name": "subscription-auth", "source_path_environment": {"name": "AGENT_AUTH_PATH", "source": "inherited"}, "target": "auth.json", "binding": "symlink", "acknowledge_source_writes": true}
]
```

The operator supplies that path variable privately at execution. Dryheave never
reads or copies the credential bytes. Normal token refresh may write through the
binding to its source; the acknowledgement is required and frozen. Capture and
preflight do not validate login availability. Do not silently switch subscription
authentication to API billing. Shell functions require an explicit argv launcher;
a binary of the same name does not imply the same wrapper or credentials.

## 3. Derive one change and hold the task fixed

Save `derive.json` as `{"recipe_changes":{"model":"YOUR_CHANGED_MODEL"}}`.
This changes one effective model override while retaining the same input bytes.
For a skill or instruction change instead, use `additions` with the selected new
file bytes and `replace` naming its logical frozen blob path, such as
`global/config/skills/review/SKILL.md`; inspect the base profile's asset map
first. The additions capture spec must carry the exact derived recipe and explicit
include roots. `workflow` alone is a descriptive comparison label.

```sh
dryheave --store bench-store advanced profile derive base --spec derive.json --name changed --json
dryheave --store bench-store advanced profile diff base changed --json
```

For a concrete single-skill comparison, create `edited-skill/SKILL.md` as a
private copy of your selected review skill and edit just its instructions. Keep
the original installed skill unchanged. For the `skills/review` selection above,
generate this alternative derivation from the exact saved recipe:

```sh
dryheave --store bench-store advanced profile inspect base --json > base-profile.json
python3 - <<'PY'
import json
from pathlib import Path

profile = json.loads(Path("base-profile.json").read_text())["data"]["profile"]
spec = {
    "additions": {
        "recipe": profile["recipe"],
        "include_roots": {"edited": "edited-skill"},
        "assets": [{"root": "edited", "path": "SKILL.md", "kind": "skill",
                    "layer": "global", "target_root": "config",
                    "target": "skills/review/SKILL.md"}]
    },
    "replace": ["global/config/skills/review/SKILL.md"]
}
Path("derive-skill.json").write_text(json.dumps(spec, indent=2) + "\n")
PY
dryheave --store bench-store advanced profile derive base --spec derive-skill.json --name skill-changed --json
dryheave --store bench-store advanced profile diff base skill-changed --json
```

Use that returned profile ID as the changed variant below to compare skill bytes
while holding model/effort constant. Other captured resource files stay frozen
from the parent. If the change also needs scripts or references, select their
new bytes explicitly and list every colliding logical blob in `replace`.
For Codex, replaced or removed skill-source paths remain frozen in
`superseded_skill_paths` and disabled in the generated native rules, so the old
installed copy cannot compete with the selected replacement. Inspect that list
and the profile diff; unrelated ambient skill sources remain a fidelity limit.

Save `bench-spec.json` using the real case ID and actual profile IDs returned
above. The simulated user is a separately authorized role with its own model calls:

```json
{
  "name": "One-model comparison",
  "cases": ["CASE_ID"],
  "variants": [{"name": "base", "profile": "BASE_PROFILE_ID"}, {"name": "changed", "profile": "CHANGED_PROFILE_ID"}],
  "repetitions": 2,
  "seed": 17,
  "simulated_user": {
    "kind": "codex", "isolation": "trusted-native",
    "command": {"argv": ["/absolute/path/to/codex"]},
    "version": "0.153.4", "model": "YOUR_SIMULATED_USER_MODEL", "effort": "medium",
    "budget": {"max_calls": 3, "call_seconds": 30, "total_seconds": 90, "max_input_bytes": 131072, "max_output_bytes": 65536}
  }
}
```

The simulated user receives only what each criterion's `user_knows` allows, reviewed voice strings and current
dialogue. It uses explicit native authentication independently of the agent.
A scripted simulated user is suitable only when its literal matching and divergence
behavior are intentional. Optional judge configuration belongs in `scoring.judge`;
it has separate budgets and usage. Grading always prices against a table: an
explicitly dated/versioned `scoring.prices` pins the rates used, and omitting it
falls back to dryheave's built-in table (recorded on each estimate as its
price_version).

```sh
dryheave --store bench-store advanced bench-spec validate bench-spec.json --json
dryheave --store bench-store advanced bench-spec create bench-spec.json --name comparison --json
dryheave --store bench-store advanced run comparison --mode native \
  --tui-test /absolute/path/to/tui-test --runtime-root rt --json
dryheave --store bench-store advanced run --status RUN_ID --json
dryheave --store bench-store grade RUN_ID --json
dryheave --store bench-store report RUN_ID --json
dryheave --store bench-store compare RUN_ID RUN_ID --before-variant base --after-variant changed --json
```

Run IDs appear on stderr when reserved and under `data.run_id` on successful
execution. Resume an interrupted run with `advanced run --resume RUN_ID`; a deliberate
`--retry TRIAL_ID` retains prior attempts and spending. Grading is separate
and resumes without relaunching the agent.

## 4. Interpret and share retained results

Read `paired_count`, exclusions and all group counts. Compare counted completion
and duration/token distributions alongside unstarted/failed/retried/excluded
attempts and all-attempt spending. `known_spend_by_currency` is an observed
subtotal; `unknown_cost_records` and `partial_cost_attempts` prevent treating it as
a complete total. Agent, simulated user and judge roles remain separate. Missing
telemetry is unknown, and reasoning is an output subset. Two repetitions are an
initial check, not statistical significance or an isolated causal bench:
browser/device/network/model-service state can differ even with frozen inputs.

```sh
dryheave --store bench-store export RUN_ID --output results.tar --json
dryheave --store imported-store import results.tar --json
dryheave --store imported-store report PORTABLE_ROOT_ID --json
```

Use `data.roots[0]` from import for the portable report. Default exports contain
curated inputs and structured results. Raw terminal/native logs, final files and
grading artifacts require explicit sensitive-class selection. Curated inputs may
still contain private text; review them before sharing.

A frozen case's bundle carries its red/green record without the raw verifier and
judge output. To share that output too, for a case, a run or a record on its own:

```sh
dryheave --store bench-store export RED_GREEN_ID --include-sensitive red-green-evidence --output red-green.tar --json
dryheave --store imported-store import red-green.tar --json
dryheave --store imported-store case red-green --show RED_GREEN_ID --json
```

The record and its retained verifier and judge outputs are included and validated.
