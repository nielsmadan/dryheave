# Docs overview

The [README](../README.md) covers the shipped CLI end to end. Builder docs live in
`tech/`, operator how-tos in `user/`, manual verification in `tests/` and design
rationale in `decisions/`.

## When you need to…

| When you need to… | Read |
| --- | --- |
| Understand why runs are built around criteria, phases and the simulated user | [tech/criteria.md](tech/criteria.md) |
| Change log sets, case suggestions, voices, cases, follow-ups or repository snapshots | [tech/cases.md](tech/cases.md) |
| Change profile capture, derivation or native launch preparation | [tech/profiles.md](tech/profiles.md) |
| Change benches, trial execution, the role protocol or recovery | [tech/runner.md](tech/runner.md) |
| Change the terminal driver, native-event sources or cleanup observations | [tech/drivers.md](tech/drivers.md) |
| Change grading, cheat checks, regrade, metrics or HTML reports | [tech/results.md](tech/results.md) |
| Change immutable objects, journals, locks or the store format | [tech/storage.md](tech/storage.md) |
| Change the read-only `dryheave view` website | [tech/viewer.md](tech/viewer.md) |
| Change the packaged skills, `advanced skills install`/`doctor` or the bundled example | [tech/skills.md](tech/skills.md) |
| Set up a benchmark workspace, update it, or understand its layout | [user/workspaces.md](user/workspaces.md) |
| Prepare a native Codex, Claude or Pi run | [user/native-setup.md](user/native-setup.md) |
| Turn session logs into case suggestions, cases and a user voice | [user/logs-to-cases.md](user/logs-to-cases.md) |
| Verify an installed package, the offline demo or native terminal runs by hand | [tests/qa-cli/README.md](tests/qa-cli/README.md) and its [runs](tests/qa-cli/runs/) (a record written before the v1 naming: its commands use the old names) |
| See the last browser check of the viewer | [tests/qa-viewer/runs/2026-09-20-task6-browser.md](tests/qa-viewer/runs/2026-09-20-task6-browser.md) |

## Decision records

- [0001](decisions/0001-validation.md) — strict Pydantic boundaries
- [0002](decisions/0002-benchmark-results.md) — generic, case-declared benchmark measures
- [0003](decisions/0003-case-workflows.md) — case follow-ups and answering (partly superseded by 0004; written before the v1 naming)
- [0004](decisions/0004-feedback-only-inspection.md) — feedback-only done checks and must criteria (written before the v1 naming)
- [0005](decisions/0005-tui-test-range-and-install.md) — a supported tui-test range, installed by init (superseded by 0007)
- [0006](decisions/0006-v1-naming.md) — the v1 naming: every old term, its replacement, and the pass/fail principle
- [0007](decisions/0007-tui-test-package.md) — tui-test as a Python dependency, held by a child process

## Open work

Tracked in the `dryheave` cadet project (`cadet --project dryheave ls`).
