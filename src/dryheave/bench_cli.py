import argparse
import os
import sys
from pathlib import Path
from threading import Event
from uuid import uuid4

from pydantic import JsonValue

from dryheave.bench_run import (
    CLAUDE_AUTH_VARIABLE,
    JUDGE_BUDGET,
    SIMULATED_USER_BUDGET,
    VariantChoice,
    attempt_progress_lines,
    baseline_budget,
    bench_draft,
    bench_follow_ups,
    capture_variants,
    check_baseline_matches,
    check_case,
    check_snapshots,
    claude_role_recipe,
    discard_check,
    launch_check,
    parse_role,
    parse_variant,
    resumable_run,
    run_budget,
    slash_commands,
    summarize,
    summary_live_config,
)
from dryheave.benches import create_bench
from dryheave.commands import CommandRegistry
from dryheave.drivers.auth import check_codex_auth
from dryheave.drivers.base import TransportError
from dryheave.errors import DryheaveError, InputError, MissingSkillError, SnapshotChangedError
from dryheave.feedback_loop import follow_ups_enabled
from dryheave.host import HostContext
from dryheave.journals import RunStore
from dryheave.models import AgentKind
from dryheave.report_models import RunReport
from dryheave.reports import report_run
from dryheave.result_cli import write_workspace_report
from dryheave.runner import FollowUpPlan, cancellation_signals, run_bench, run_status
from dryheave.runner_cli import grade_captured_run
from dryheave.runner_models import RunBudget, RunOptions
from dryheave.storage import ObjectStore
from dryheave.workspace_git import checkpoint
from dryheave.workspaces import Workspace, resolve_transport, validate_runtime_root

RESUME_ADVICE: dict[type[DryheaveError], str] = {
    MissingSkillError: "If the skill was added to the live Codex config after run {run} "
    "started, pass --new-run instead of resuming it.",
    SnapshotChangedError: "Run {run} cannot reuse its live config snapshot; pass --new-run "
    "to take a fresh one.",
}


def _progress(message: str) -> None:
    print(f"dryheave bench: {message}", file=sys.stderr, flush=True)


def _native_paths(args: argparse.Namespace) -> tuple[Path, Path]:
    workspace: Workspace | None = args.benchmark_workspace
    runtime_root = args.runtime_root or (workspace.path("running") if workspace else None)
    transport = resolve_transport(args.tui_test, workspace)
    if runtime_root is None or transport is None:
        raise InputError(
            "Bench needs a runtime root and tui-test: run it inside a dryheave init workspace "
            "or pass --runtime-root and --tui-test."
        )
    validate_runtime_root(runtime_root)
    return Path(runtime_root).absolute(), transport


def _launch_checks(  # noqa: PLR0913
    store: ObjectStore,
    variants: tuple[VariantChoice, ...],
    profiles: dict[str, str],
    paths: tuple[Path, Path],
    *,
    follow_ups: bool,
    plan: FollowUpPlan,
    host: HostContext,
) -> None:
    root = store.root / "failed-launches" / uuid4().hex
    manifests = check_snapshots(root, variants, plan, environment=host.environment, home=host.home)
    commands = slash_commands(plan)
    for name, profile in profiles.items():
        _progress(f"launch check {name}: starting the agent without a prompt")
        try:
            observation = launch_check(
                store,
                profile,
                root,
                paths=paths,
                environment=host.environment,
                manifests=manifests,
                follow_ups=follow_ups,
                commands=commands,
            )
        except TransportError as error:
            raise InputError(
                f"Variant {name} launch check lost its terminal transport ({error}). "
                f"Nothing was sent to a model. Evidence: {root}"
            ) from error
        if observation.state != "ready":
            raise InputError(
                f"Variant {name} did not reach an empty prompt ({observation.state}: "
                f"{observation.reason}). Nothing was sent to a model. Evidence: {root}\n"
                + observation.text[-3000:]
            )
    discard_check(root)


def _execute(
    store: ObjectStore,
    bench_id: str,
    resume: str | None,
    options: RunOptions | None,
    *,
    host: HostContext,
) -> str:
    cancelled = Event()
    with cancellation_signals(cancelled):
        try:
            summary = run_bench(
                store,
                None if resume else bench_id,
                resume=resume,
                options=options,
                cancelled=cancelled,
                host=host,
            )
        except (MissingSkillError, SnapshotChangedError) as error:
            if resume is None:
                raise
            raise type(error)(f"{error} {RESUME_ADVICE[type(error)].format(run=resume)}") from error
        _progress(f"run {summary.run_id} captured; grading")
        grade_captured_run(store, summary, cancelled)
    return summary.run_id


BUDGET_FLAGS = (
    ("max_turns", "--max-turns"),
    ("max_user_replies", "--max-user-replies"),
    ("max_done_checks", "--max-done-checks"),
)


def _budget(args: argparse.Namespace, store: ObjectStore) -> RunBudget:
    given = [flag for name, flag in BUDGET_FLAGS if getattr(args, name) is not None]
    if args.budget_from_baseline is None:
        defaults = RunBudget().model_dump()
        return run_budget(
            **{
                name: defaults[name] if getattr(args, name) is None else getattr(args, name)
                for name, _ in BUDGET_FLAGS
            }
        )
    if given:
        raise InputError(f"--budget-from-baseline derives the budget; drop {', '.join(given)}.")
    derived = baseline_budget(store, args.budget_from_baseline)
    _progress(derived.describe())
    return derived.budget


def _checkpoint_report(
    store: ObjectStore, workspace: Workspace | None, report: RunReport
) -> dict[str, JsonValue]:
    message = f"bench: {report.run_id}"
    try:
        written = (
            write_workspace_report(store, workspace, [report], (None,), include_reasoning=False)
            if workspace is not None
            else ()
        )
    except (DryheaveError, OSError) as error:
        return checkpoint(workspace, message, ()) | {"report_error": str(error)}
    return checkpoint(workspace, message, written) | {"reports": [str(path) for path in written]}


def _next_hint(run_id: str, workspace: Workspace | None) -> str:
    if workspace is not None:
        return "dryheave view --open   # reports are in the workspace's reports/ folder"
    return f"dryheave view --open   # or: dryheave report {run_id} --html report.html"


def _bench(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    variants = tuple(map(parse_variant, args.variant))
    judge = parse_role(args.judge) if args.judge else None
    done_check_judge = parse_role(args.done_check_judge) if args.done_check_judge else None
    case_id = check_case(store, args.case, judged=judge is not None)
    budget = _budget(args, store)
    host = HostContext(os.environ, Path.home())
    if CLAUDE_AUTH_VARIABLE not in host.environment:
        raise InputError(
            f"{CLAUDE_AUTH_VARIABLE} is not set; agents, simulated user and judge cannot authenticate. "
            "Launch bench from a shell where your Claude credential is injected."
        )
    if any(variant.agent == AgentKind.CODEX for variant in variants):
        check_codex_auth(host.environment)
    judge_recipe = claude_role_recipe(judge, args.claude, JUDGE_BUDGET) if judge else None
    check_judge_recipe = (
        claude_role_recipe(done_check_judge, args.claude, JUDGE_BUDGET)
        if done_check_judge
        else None
    )
    paths = _native_paths(args)
    profiles = capture_variants(
        store, variants, {AgentKind.CLAUDE: args.claude, AgentKind.CODEX: args.codex}
    )
    draft = bench_draft(
        case_id,
        profiles,
        simulated_user=claude_role_recipe(
            parse_role(args.simulated_user),
            args.claude,
            SIMULATED_USER_BUDGET,
            conversation_policy="design-approval",
        ),
        judge=judge_recipe,
        done_check_judge=check_judge_recipe,
        repetitions=args.repetitions,
        seed=args.seed,
    )
    bench_id = create_bench(store, draft)
    if args.budget_from_baseline is not None:
        check_baseline_matches(
            store,
            args.budget_from_baseline,
            bench_id,
            follow_ups=args.follow_ups and budget.max_done_checks > 0,
        )
    previous = resumable_run(
        store,
        bench_id,
        follow_ups=args.follow_ups,
        budget=budget,
        baseline_run=args.budget_from_baseline,
    )
    options = RunOptions(
        mode="native",
        runtime_root=str(paths[0]),
        transport=str(paths[1]),
        follow_ups=args.follow_ups,
        budget=budget,
        baseline_run=args.budget_from_baseline,
    )
    if previous is not None and previous.finished and not (args.new_run or args.check_only):
        _progress(f"run {previous.run_id} already finished; pass --new-run to spend on another")
        run_id = previous.run_id
    else:
        if not args.skip_launch_check:
            _launch_checks(
                store,
                variants,
                profiles,
                paths,
                follow_ups=follow_ups_enabled(options),
                plan=bench_follow_ups(store, bench_id, options),
                host=host,
            )
        if args.check_only:
            return {
                "bench_id": bench_id,
                "profiles": dict(profiles),
                "launch_check": "ready",
            }
        resume = None if previous is None or args.new_run else previous.run_id
        run_id = _execute(
            store,
            bench_id,
            resume,
            None
            if resume is not None and previous is not None and previous.configured
            else options,
            host=host,
        )
    status = run_status(store, run_id)
    journal = RunStore(store.root).inspect(run_id)
    report = report_run(store, run_id)
    stop_reasons = {state.attempt_id: state.stop_reason for state in status.attempts}
    for line in attempt_progress_lines(report, stop_reasons):
        _progress(line)
    workspace: Workspace | None = args.benchmark_workspace
    return _checkpoint_report(store, workspace, report) | {
        "run_id": run_id,
        "bench_id": bench_id,
        "profiles": dict(profiles),
        "live_config": summary_live_config(journal.events),
        "results": summarize(report, stop_reasons),
        "next": _next_hint(run_id, workspace),
    }


def register_bench(registry: CommandRegistry) -> None:
    parser = registry.add(
        "bench",
        help_text="Benchmark variants of your live Claude or Codex setup on one case: launch check, run, grade and summarize.",
    )
    parser.add_argument("case", help="Frozen case name or ID.")
    parser.add_argument(
        "--variant",
        action="append",
        required=True,
        metavar="NAME=[AGENT:]MODEL[@EFFORT][,-mcp:SERVER]",
        help="Repeat per variant; AGENT is claude (default) or codex. Each starts from the same "
        "snapshot of that agent's live config; -mcp:SERVER is Claude-only.",
    )
    parser.add_argument("--judge", metavar="MODEL[@EFFORT]")
    parser.add_argument(
        "--done-check-judge",
        metavar="MODEL[@EFFORT]",
        help="Judges the criteria at each done check; defaults to the judge's model when a "
        "judge is set.",
    )
    parser.add_argument(
        "--no-follow-ups",
        dest="follow_ups",
        action="store_false",
        default=True,
        help="Skip the case's follow-up prompts; done checks and nudges still run.",
    )
    parser.add_argument(
        "--simulated-user", default="claude-sonnet-4-6@low", metavar="MODEL[@EFFORT]"
    )
    defaults = RunBudget()
    parser.add_argument(
        "--max-turns",
        type=int,
        help=f"Most turns the agent may take before the attempt ends "
        f"(default {defaults.max_turns}).",
    )
    parser.add_argument(
        "--max-user-replies",
        type=int,
        help="Most calls to the simulated user; each gets 180 seconds, "
        f"and all replies together are capped at one hour (default {defaults.max_user_replies}).",
    )
    parser.add_argument(
        "--max-done-checks",
        type=int,
        help="Most done checks of the agent's work; 0 runs no done check, so the first time "
        f"the simulated user is done ends the attempt (default {defaults.max_done_checks}).",
    )
    parser.add_argument(
        "--budget-from-baseline",
        metavar="BASELINE_RUN",
        help="Derive turns, simulated user replies and done checks from a passed baseline run: "
        "ceil(used x 1.5) + 5 each. The baseline run then joins the summary as a baseline row.",
    )
    parser.add_argument("--repetitions", type=int, default=1)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--claude", default="claude", help="Claude Code executable.")
    parser.add_argument(
        "--codex",
        default="codex",
        help="Codex CLI executable for codex: variants, resolved on PATH.",
    )
    parser.add_argument("--runtime-root", type=Path)
    parser.add_argument("--tui-test", type=Path)
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Freeze inputs and run the launch check without sending anything to a model.",
    )
    parser.add_argument("--skip-launch-check", action="store_true")
    parser.add_argument(
        "--new-run", action="store_true", help="Start another run even if one already finished."
    )
    registry.handler(parser, _bench)
