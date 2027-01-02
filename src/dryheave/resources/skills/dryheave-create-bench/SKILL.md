---
name: dryheave-create-bench
description: Set up a Dryheave bench - ask what the user wants to compare (models, effort, agents, MCP servers), choose the frozen cases and the variants, sanity-check the plan, save benches/NAME.json with dryheave bench create and commit it. Use when the user wants to compare models, effort levels or agents on their cases, or to change an existing bench.
---

# Create a bench

A bench is a saved comparison: `benches/NAME.json` lists the frozen cases, the variants to compare
(agent, model, effort, removed MCP servers), the simulated user, the judges, the repetitions,
whether follow-ups run and the budget. Each case carries its baseline: the newest passed baseline
run, or `"skipped"`. Creating a bench makes no model calls; running it is the
`dryheave-run-bench` skill, or the user's own `dryheave bench run NAME`.

Work in an initialized workspace. Add `--json` for structured output.

## Instructions

1. Ask what the user wants to learn, in one question: which model is good enough, whether higher
   effort pays off, Claude Code against Codex, or whether an MCP server helps. Turn the answer into
   variants. A good comparison changes one thing between variants and holds the rest fixed.
2. Write each variant as `NAME=[AGENT:]MODEL[@EFFORT][,-mcp:SERVER]`:
   - `AGENT` is `claude` (the default), `codex` or `pi`; `MODEL` is a full model ID; `@EFFORT` is the
     effort level the model takes (Claude Haiku before 5.5 takes none).
   - `,-mcp:SERVER` removes one MCP server from that variant's config (Claude only).
   - Every variant starts from the same snapshot of that agent's live config, so instructions,
     skills and plugins are the user's own. Comparing other config or tooling changes is not
     supported yet: say so rather than approximating it.
   - Names are short and say what differs: `sonnet-low`, `sonnet-high`, `codex-terra`.
3. Choose the cases. `dryheave case show --json` lists the workspace's case folders with their
   frozen IDs; `dryheave case show NAME --json` reads one. Only frozen cases can be used, and a
   folder edited since its freeze is refused at run time: finish it with the
   `dryheave-create-case` skill first.
4. Check the baselines. `bench create` records for each case its newest passed baseline run (one
   made by the `baseline` command), or `"skipped"`. For a skipped case, tell the user what is lost: the
   case is untested, it runs on the default budgets (60 turns, 40 simulated user replies, 20 done
   checks), it gets no baseline row, and every report says "No baseline: case untested, default
   budgets." Offer the `dryheave-run-baseline` skill first; the user may go ahead without one.
5. Settle the roles. The simulated user (`--simulated-user`, default `claude-sonnet-4-6@low`) and
   the done-check judge (`--done-check-judge`, defaults to the judge) must match each case's
   baseline, or `bench run` refuses it; the final judge (`--judge`, default
   `claude-sonnet-4-6@medium`) may differ. Use the settings the baselines used.
6. Settle the budget, one of:
   - `--budget-from-baseline`: each case with a baseline gets ceil(used x 1.5) + 5 turns,
     simulated user replies and done checks from it; a case without one keeps the defaults. It
     cannot be combined with explicit figures or with `--no-follow-ups`.
   - Explicit `--max-turns`, `--max-user-replies` and `--max-done-checks`, or the defaults.
     `--max-done-checks 0` is a first-shot run: no done check, so the first time the simulated user
     is done ends the attempt.
   `--no-follow-ups` skips the cases' follow-up prompts; done checks and nudges still run.
7. Sanity-check the plan before writing it, and show it to the user:
   - attempts = cases x variants x repetitions; each spends on the agent, the simulated user and
     the judges;
   - one repetition is an anecdote: small samples establish no difference, so suggest at least
     three repetitions for a claim, and say what a smaller bench can and cannot show;
   - the variants differ only in what the user wants to compare;
   - every agent the variants use is installed with a visible credential (`dryheave doctor --json`).
8. Write it:

   ```sh
   dryheave bench create NAME --case CASE --case CASE \
     --variant base=claude-sonnet-5-5@low --variant changed=claude-sonnet-5-5@high \
     --repetitions 3 --budget-from-baseline --json
   ```

   It refuses an existing `benches/NAME.json`; pass `--replace` only after the user agrees to
   overwrite it. `data.bench` echoes the file; show the user the cases with their baselines and the
   variants. The file may also be edited by hand; unknown keys are refused when it is run.
9. Commit it. `bench create` reports `git_commit`, `commit_paths` and the commit `message`. In
   `ask`, offer to commit exactly those paths with that message (`git add -- PATH` then
   `git commit -m "MESSAGE" -- PATH`); in `auto`, report `commit.state`; in `off`, say nothing.
10. Check that it can launch without spending: `dryheave bench run NAME --check-only --json` freezes
    the bench and runs the launch check for every variant without any model call. Fix what it
    refuses (see Troubleshooting).
11. Next: the `dryheave-run-bench` skill (`/dryheave-run-bench` in Claude Code, `$dryheave-run-bench`
    in Codex), or the user runs `dryheave bench run NAME` in their own terminal.

## Examples

"Is Sonnet low effort good enough on my two cases?": variants `low=claude-sonnet-5-5@low` and
`high=claude-sonnet-5-5@high`, both cases with passed baselines, `--budget-from-baseline`, three
repetitions: twelve attempts. Save, commit, `--check-only`.

"Claude Code or Codex?": `claude=claude:claude-sonnet-5-5@low` and
`codex=codex:gpt-5.6-terra@low` (or `local=pi:provider/model@low` for Pi). Say that this compares agent, model and config together, not one
of them alone.

"Does my docs MCP server help?": `with=claude-sonnet-5-5@low` and
`without=claude-sonnet-5-5@low,-mcp:docs`.

## Troubleshooting

- `benches/NAME.json` exists: pick another name, or `--replace` after the user agrees.
- A case is not frozen, or its folder changed since its freeze: freeze it again with the
  create-case skill, then run its baseline again before relying on `--budget-from-baseline`.
- `--budget-from-baseline` with explicit figures or `--no-follow-ups` is refused: choose one.
- The launch check names a missing tool or credential: `dryheave doctor --json` shows
  what each agent needs; ask the user to fix it, never look for credentials yourself.
- A Haiku model before 5.5 with an effort is refused: drop the `@EFFORT`.
