# Native runtime setup

Dryheave supports Python 3.13+ on macOS and Linux. Git must be on PATH. Native
Windows execution is outside v1 support. Install an explicit
Codex, Claude or Pi executable independently and retain its exact version in the
profile recipe. A shell function needs an explicit argv launcher; resolving a
same-named binary from PATH does not execute that function.

## The terminal driver

Dryheave drives agents through [tui-test](https://github.com/microsoft/tui-test). It is
a Python dependency of dryheave, installed with it (`uv sync` in a checkout, or any normal
install), so there is nothing to install or configure. Wheels exist for macOS and for
Linux with glibc or musl, on arm64 and x86_64.

Earlier versions used a separately installed `tui-test` program. A `tui_test` key in
`dryheave.toml` and the `--tui-test` option of `init`, `doctor` and `advanced run` are still
accepted, so existing workspaces and commands keep working, but the program they name is
no longer run. Commands given the option say so in one line, and so do `init`, `bench run`
and new native runs of `advanced run` in a workspace with the key, until you delete it. You can
uninstall the program if nothing else needs it. Runs recorded with it stay readable, and
resuming one uses the package for its new attempts: each attempt's launch evidence names
the version it ran with.

To check the driver without an agent or a model call, from a checkout:

```sh
uv run python -c 'import pathlib, sys
from dryheave.drivers.smoke import smoke_transport
print(smoke_transport(pathlib.Path(sys.argv[1])).model_dump_json(indent=2))' .cache/smoke
```

The folder must be new, and its absolute path at most 70 bytes.

Doctor checks the running Python/platform, locates Git and an optional agent, and
reads the version of the installed tui-test package. It does not check selected configuration. `data.agents` reports Claude, Codex and Pi:
`installed` (found on `PATH`) and `credential` (`visible` when `CLAUDE_CODE_OAUTH_TOKEN`
is set, when Codex's `auth.json` exists, or when Pi's `models.json` exists (auth.json
is not copied into isolated Pi runs); presence only, no value or file content is read;
otherwise `not-visible` with
an action saying "credential not visible to this process"). `data.ready` means the runtime availability checks passed; it does not
include `data.agents`, and agent versions remain unverified.
`data.checks` contains actions for missing/mismatched tools; for tui-test the
action is to reinstall dryheave with its dependencies. The tui-test check also
reports `supported_versions` as a version specifier (`>=0.1.0,<0.2.0`) and
`observed_version` (the package version). The diagnostic command
itself exits successfully when it can report missing tools, so automation must
check `data.ready`. Use `advanced profile preflight --probe-version` to explicitly verify
the selected agent version and retain its exact generated argv.

## Prepare a native run

Freeze selected settings/instructions/skill resources with `advanced profile capture`,
inspect the saved profile, then preflight. Pin the agent executable/version,
model, effort, native arguments, trust/permission choices and launcher explicitly.
Do the same for simulated user and optional judge recipes. See the
[packaged real bench guide](../../src/dryheave/resources/examples/real-bench.md).

```sh
mkdir preview-workspace
dryheave --store bench-store advanced profile preflight PROFILE_ID \
  --destination preview-profile --workspace preview-workspace --probe-version --json
dryheave --store bench-store advanced run BENCH_ID --mode native \
  --runtime-root rt --json
```

The absolute runtime root plus `/` and a 10-character attempt child must fit
70 bytes for Unix sockets. Select a shorter explicit root when doctor reports
`too-long`; Dryheave never silently relocates it. Every attempt creates fresh
repository/profile/runtime directories. Preserve the foreground runner until it
returns; the transport owns its terminal and known writers. Unknown
UI, permission, auth and trust dialogs can stop as `needs_input`. The simulated user
cannot approve them. Do not resend a prompt after ambiguous native delivery.

Normal HOME is preserved by default for browser/device/native tool configuration.
Captured inputs use a fresh `CODEX_HOME`, `CLAUDE_CONFIG_DIR` or
`PI_CODING_AGENT_DIR` (and `PI_CODING_AGENT_SESSION_DIR` for Pi). Additional home,
ancestor, plugin, managed and system sources may still affect a run; selected
source skill copies are disabled when frozen elsewhere, but complete discovery
is not established. Strict profile mode currently refuses unresolved native
sources/auth/permission observations. An isolated HOME is an explicit policy
with recorded tool/auth consequences, not a complete host sandbox.

Historical snapshots isolate repository objects and retain selected reachable
ancestry. They do not prevent the agent, simulated user, judge or verifier from
accessing the host, network, original sources, browser or devices. Cheat checks
retain observed suspicious access and corruption separately from task quality;
missing telemetry makes coverage partial. Do not present native cheat check as access
prevention or complete proof of clean execution.

## Authentication and spending

Credentials remain explicit runtime references. Neither capture nor preflight
reads auth files or inventories environment/config state. Choose an existing
supported launcher, named inherited environment references, or an explicitly
acknowledged opaque Codex auth-file symlink. Its source-path environment variable
is looked up only at execution; Dryheave does not read/copy credential bytes.
Only a reference with `default_source: "codex-home"` has a default; `bench run`
gives its `CODEX_AUTH_FILE` reference one. It binds `auth.json` under
`$CODEX_HOME` or `~/.codex` (your own Codex login) when its variable is unset,
and accepts a `~/` value. A relative or `~user/` value, or a file that does not
exist, is refused at launch. References from `--auth-file-env` and
`--simulated-user-auth-file-env` carry no default, whatever the variable is called:
the variable must hold an absolute path, so they never fall back to your login.
Normal token refresh can write through the link to its original source, so
`acknowledge_source_writes: true` is mandatory in the frozen recipe. Cleanup
removes only a binding whose recorded identity is still owned.

A new CODEX_HOME can change file-auth lookup and keyring identity. Do not extract
subscription tokens or silently switch to API billing to make a trial start.
`CODEX_API_KEY` is for exec/review, not ordinary TUI login; use the supported
authentication mechanism for the selected native version. Consult
[Codex authentication](https://developers.openai.com/codex/auth) and the
[profile authentication contract](../tech/profiles.md#credentials-and-sensitive-artifacts).
Explicit shell launchers preserve their declared semantics, but startup files,
wrapper definitions, permissions and auth availability remain unverified effects.

The agent, adaptive simulated user and optional judge are separate roles that may
each incur charges. Reports retain unknown usage and all-attempt spend, including
failed launches, interruptions, retries and cheat-check exclusions. A saved dated price
table gives an estimate under that version/currency; it is not a current market
quote. Known subtotals do not imply complete totals. Offline fixture/no-call roles
can establish zero model spending; absent native telemetry cannot.

## Compatibility evidence

Friendly setup also has a version-gated Claude 2.1.278 print-mode simulated user and
judge adapter. It uses `--tools ''`, `--strict-mcp-config` with an empty server
set, empty setting sources, explicit disabled hooks/plugins and
`--no-session-persistence`. It never uses `--bare` (which disables OAuth), a
permission bypass, or an API-billing fallback. Only the
`CLAUDE_CODE_OAUTH_TOKEN` environment reference is accepted for that role;
its value is neither inspected nor saved. Managed policy remains unverified.
Runtime config/tmp/work directories are separate from evidence, and owned
processes must stop before publication. Codex 0.154.0 separately uses its
`codex-clean-0.154.0` policy with optional acknowledged opaque auth binding.

The new `claude-print-2.1.278-synthetic.json` and lifecycle tests are synthetic
offline protocol fixtures, not live recordings. They validate structured-result
boundaries, provider usage on response/process failure, cancellation, version
checks, owned cleanup and conservative native turn handling. They do not prove
live composer/paste compatibility. The existing 2.1.263 source fixtures are
unchanged. Claude usage counts uncached input, cache read/write and output
separately; reasoning and effective effort stay unknown. `modelUsage` identifies
an observed model only when exactly one model has measured tokens; requested
identity is never substituted.

Sanitized source-log fixtures derive from Codex 0.153.4 and Claude 2.1.263; their
text/identifiers are synthetic and do not establish recovered private task intent.
Codex's adapter recognizes its recorded composer, fresh acceptance and root-turn
lifecycle evidence. Claude's driver is fixture-tested only. Unknown versions or
UI shapes may stop conservatively rather than report task completion.

The 2026-09-10 Terra low/high trials on Codex 0.154.0 each accepted the initial
task and scripted clarification answer, retaining model/effort and usage evidence.
Both then requested design approval after loading an automatically supplied
Superpowers plugin. The scripted user stopped there, and the unchanged task code
failed red/green-checked hidden checks. Successful live task completion remains
unverified. The [Terra QA record](../tests/qa-cli/runs/2026-09-10-terra.md) preserves
these observations and the two earlier scanner failures in that run.

Native log discovery uses only the owned `sessions` directory for Codex and Pi and
`projects` directory for Claude, including recovery.

Pi 1.12.0 runs as an agent under test with `--agent-dir`, `--session-dir`, `--offline`
(`PI_OFFLINE=1`), `--no-extensions`, `--no-skills`, `--no-prompt-templates`, `--no-themes`,
`--no-mcp`, `--no-context-files`, `--no-approve` and `--tui-mode regular`. Selected
and live Pi skills (excluding Dryheave operator skills), live prompts and live themes
are passed back explicitly via `--skill`, `--prompt-template` and `--theme`. Only the
frozen workspace root instruction file and any selected or live global instruction file
are passed via `--append-system-prompt` (global before project), so parent or user-home
`AGENTS.md`/`CLAUDE.md` files do not load; live `SYSTEM.md` and `APPEND_SYSTEM.md` are
snapshotted and screened, though `--append-system-prompt` suppresses `APPEND_SYSTEM.md`
when an instruction file is passed. What stays unverified for Pi: runs against real
hosted or local model servers, subscription/OAuth login via `auth.json` (not copied or
bound into isolated runs), custom extension dialogs, slash-command follow-ups (currently
refused for Pi), and uppercase `AGENTS.MD` / `CLAUDE.MD` filenames in live-config
snapshots (omitted so case-insensitive filesystems never collide). Plugins, caches and
bundled
skills outside those directories do not consume the bounded log-entry budget.
Fresh Codex configuration roots can still acquire plugins automatically; review
the actual skill/configuration discovery when designing controlled comparisons.

The real non-model transport smoke verifies paste bytes, terminal exit and owned
cleanup with a Python receiver. It proves no model/TUI completion behavior. See
[driver contracts](../tech/drivers.md) and the dated
[manual QA records](../tests/qa-cli/) for actual native attempts and blockers.
Never treat a transport-only smoke or synthetic offline pass as a native agent pass.

Frozen inputs, exact argv and observed/requested versions support repeatable
comparisons. Live model services, browser/device/network state, host tools and
unobserved descendants can still vary. Compare matched cases, scoring, simulated user,
repetition, seed and mode; report sample count/spread without inferring significance
from a pair of trials.
