# Docs overview

The [README](../README.md) covers the shipped CLI end to end. Builder docs live in
`tech/`, operator how-tos in `user/`, manual verification in `tests/` and design
rationale in `decisions/`.

## When you need to…

| When you need to… | Read |
| --- | --- |
| Understand why runs are built around facts, phases and the user stand-in | [tech/facts.md](tech/facts.md) |
| Change log collection, problem mining, voices, cases, workflows or repository snapshots | [tech/authoring.md](tech/authoring.md) |
| Change profile capture, derivation or native launch preparation | [tech/profiles.md](tech/profiles.md) |
| Change experiments, trial execution, the controller protocol or recovery | [tech/runner.md](tech/runner.md) |
| Change the terminal driver, native-event sources or cleanup observations | [tech/drivers.md](tech/drivers.md) |
| Change assessment, grading, regrade, metrics or HTML reports | [tech/results.md](tech/results.md) |
| Change immutable objects, journals, locks or the store format | [tech/storage.md](tech/storage.md) |
| Change the read-only `dryheave view` website | [tech/viewer.md](tech/viewer.md) |
| Change the packaged skills, `skills install`/`doctor` or the bundled example | [tech/skills.md](tech/skills.md) |
| Set up a benchmark workspace, update it, or understand its layout | [user/workspaces.md](user/workspaces.md) |
| Install tui-test and prepare a native Codex or Claude run | [user/native-setup.md](user/native-setup.md) |
| Mine problems and a user voice from selected session logs | [user/selected-log-authoring.md](user/selected-log-authoring.md) |
| Verify an installed package, the offline workflow or native terminal runs by hand | [tests/qa-cli/README.md](tests/qa-cli/README.md) and its [runs](tests/qa-cli/runs/) |
| See the last browser check of the viewer | [tests/qa-viewer/runs/2026-09-20-task6-browser.md](tests/qa-viewer/runs/2026-09-20-task6-browser.md) |

## Decision records

- [0001](decisions/0001-validation.md) — strict Pydantic boundaries
- [0002](decisions/0002-benchmark-results.md) — generic, case-declared benchmark measures
- [0003](decisions/0003-case-workflows.md) — case workflows (partly superseded by 0004)
- [0004](decisions/0004-feedback-only-inspection.md) — feedback-only inspection and requirement facts
- [0005](decisions/0005-tui-test-range-and-install.md) — a supported tui-test range, installed by init

## Open work

Tracked in the `dryheave` cadet project (`cadet --project dryheave ls`).
