---
name: dryheave-agent-profile
description: Prepare named Dryheave Codex or Claude agent profiles and controlled model or effort comparisons from explicitly selected native configuration. Use when asked to create an agent profile or prepare native benchmark inputs. Do not inspect credentials or run agents implicitly.
---

# Prepare agent profiles

## Instructions

1. Inspect `dryheave profile --help` and the workspace's selected problem/case.
   Agree on executable/version, model/effort, selected configuration/instructions/
   skills/plugins and explicit runtime references. Read only selected paths;
   never scan environment inventories, shell startup or authentication contents.
2. Use `profile create NAME --agent codex|claude --model FULL_MODEL_ID`, adding
   only selected `--config FILE`, `--instruction FILE`, `--skill DIRECTORY`
   and `--plugin DIRECTORY` inputs. Friendly setup pins Codex 0.154.0 (the
   default) or 0.162.1, or Claude 2.1.278. Claude maps config/instructions to settings.json/CLAUDE.md; Codex
   uses config.toml/AGENTS.md. Legacy `profile capture --spec` and `profile derive --spec` remain
   supported for other recipes; write any internal JSON yourself.
   Claude uses only the named `CLAUDE_CODE_OAUTH_TOKEN` runtime credential
   reference. Never read its value or use `--bare`, API-key fallback, or a
   permission-bypass flag. Codex opaque auth binding requires both
   `--auth-file-env NAME` and `--acknowledge-auth-source-writes`.
3. New capture recipes disable all six operator names: `dryheave-collect`,
   `dryheave-case`, `dryheave-results`, `dryheave-voice-profile`,
   `dryheave-generate-problem`, `dryheave-agent-profile`. `profile capture` fills
   that list when omitted. Explicit lists are honored, and old frozen recipes
   retain their historical three-name default. Do not accidentally capture or
   enable these operator instructions for benchmark agents.
4. Derive with `profile derive BASE --model MODEL --effort LEVEL --name NAME`.
   For Haiku, omit effort; when deriving from an effort-enabled profile, supply
   `--clear-effort`. Never describe Haiku as high-effort. Haiku versus Sonnet
   low is a model-and-configuration comparison, not effort-only. For a Terra
   low/high comparison, keep the same model and derive only `--effort high`.
   Run `profile diff BASE VARIANT --json` to verify the intended differences.
5. Inspect `profile preflight --help`; preflight records exact argv, unresolved
   ambient influences and authentication/permission requirements. Native HOME
   and fresh config roots do not prove host or discovery isolation. Preserve
   these limitations. Neither voice style nor benchmark authoring authorizes
   trust/authentication/permission dialogs.
6. Freeze the comparison from a JSON draft with `advanced bench-spec create DRAFT.json
   --name NAME` (`advanced bench-spec validate` first): the case, a `base` and a `changed`
   variant naming the profiles, and a claude simulated user with its full model ID.
   The draft shape is in `src/dryheave/resources/examples/real-workflow.md` and
   `docs/tech/runner.md`. Omit simulated user effort for Haiku; otherwise select a
   supported effort explicitly. Write the simulated user `budget` in the draft (the
   example uses three replies, 30 seconds per call and 90 seconds total), separately
   from the agent. Freeze one simulated user for both agents. Its `conversation_policy`
   `"design-approval"` grants only ordinary in-scope conversational approval;
   `"user-knows-only"` is the default, and voice style grants no authority.
   Claude simulated user uses tool-disabled print mode; native agents remain TUI.
   Codex simulated user is trusted-native, not tool-free.
7. Use cases frozen after a passing red/green check (`dryheave-case`). a bench draft carries a
   judge only if it sets `scoring.judge`, so without one it
   accepts only cases whose facts all have verifiers; compare live configurations on a case with judged facts through `bench` variants
   instead (`dryheave-case`). `run` does not use a baseline: it has no `--budget-from-baseline`,
   no budget flags and no baseline, runs the default budget (60 turns, 40 simulated user
   replies, 20 done checks) capped by the simulated user's frozen `--simulated-user-max-calls`
   (default 3) and `--simulated-user-total-seconds` (default 90), and skips the case's
   follow-up prompts unless `--follow-ups` is passed; done checks run either way. To come close to what a bench baseline ran, set the draft's simulated user
   to 40 calls, 180 seconds per call and 3600 seconds total,
   then report
   `dryheave run NAME --follow-ups --grade --json`; say that its budget is not derived
   from a baseline. Execution remains a separate explicit user action; setup makes no
   model calls.
   If `doctor` reports tui-test missing or unsupported, give the user its action
   command to run; `init` on a terminal also offers the install. Record a tui-test
   that is not on PATH with `init --tui-test PATH`.
   `run --grade` requires captured evidence and resolved owned cleanup before
   grading. Retain the announced run ID for separate `grade RUN_ID` or
   `run --resume RUN_ID`; retries preserve earlier evidence, never force success.

## Examples

For “compare this task with Terra low and high”, capture the selected native
configuration once, derive only the effort change, inspect the diff, and pin the
two profiles with the same red/green-checked case and simulated user into a bench.
Return its name and IDs, fidelity limits and the supported run command.

## Troubleshooting

- Unsupported native version or flag: retain the preflight error and consult
  installed public help; do not claim launch compatibility or invent an adapter.
- Edited/foreign config or skills: preserve source bytes and choose explicit
  intended inputs. Installing operator skills never authorizes global changes.
- Missing authentication or trust: retain the runtime-reference requirement for
  user action. Never read auth contents or automate permission dialogs.
