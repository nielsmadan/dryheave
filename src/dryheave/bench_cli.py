import argparse
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event
from uuid import uuid4

from pydantic import JsonValue, ValidationError

from dryheave.baseline import (
    baseline_budget,
    check_baseline,
    missing_role_credentials,
    newest_baselines,
)
from dryheave.bench_file import (
    DEFAULT_JUDGE,
    DEFAULT_SIMULATED_USER,
    FIGURES,
    SKIPPED,
    BenchCase,
    BenchFile,
    BenchVariant,
    bench_file,
    bench_file_path,
    read_bench_file,
    write_bench_file,
)
from dryheave.bench_models import FrozenBench
from dryheave.bench_run import (
    INPUT_CHANGES,
    PreviousRun,
    attempt_progress_lines,
    bench_changes,
    bench_draft,
    bench_follow_ups,
    capture_variants,
    check_snapshots,
    discard_check,
    launch_check,
    resumable_run,
    slash_commands,
    summarize,
    summary_live_config,
    unfinished_named_run,
)
from dryheave.benches import create_bench, load_bench
from dryheave.case_file import CASE_FILE, case_fingerprint, read_case_folder
from dryheave.cases import frozen_fingerprint
from dryheave.commands import CommandGroup, CommandRegistry
from dryheave.compaction import FAILED_LAUNCHES
from dryheave.drivers.base import TransportError
from dryheave.errors import (
    DryheaveError,
    InputError,
    MissingSkillError,
    NotFoundError,
    SnapshotChangedError,
)
from dryheave.feedback_loop import follow_ups_enabled
from dryheave.host import HostContext
from dryheave.journals import RunStore
from dryheave.models import AgentKind, ObjectKind
from dryheave.report_models import NO_BASELINE, RunReport
from dryheave.reports import report_run
from dryheave.result_cli import write_workspace_report
from dryheave.role_choices import (
    JUDGE_BUDGET,
    SIMULATED_USER_BUDGET,
    RoleChoice,
    VariantChoice,
    checked_variant,
    claude_role_recipe,
    parse_role,
    parse_variant,
)
from dryheave.runner import FollowUpPlan, cancellation_signals, run_bench, run_status
from dryheave.runner_cli import grade_captured_run
from dryheave.runner_models import RunBudget, RunOptions
from dryheave.serialization import validation_message
from dryheave.storage import ObjectStore
from dryheave.workspace_git import checkpoint
from dryheave.workspaces import Workspace, resolve_transport, validate_runtime_root

RESUME_ADVICE: dict[type[DryheaveError], str] = {
    MissingSkillError: "If the skill was added to the live Codex config after run {run} "
    "started, pass --new-run instead of resuming it.",
    SnapshotChangedError: "Run {run} cannot reuse its live config snapshot; pass --new-run "
    "to take a fresh one.",
}


type Progress = Callable[[str], None]


def require_credentials(missing: tuple[str, ...]) -> None:
    if missing:
        raise InputError(
            "Missing credentials; nothing was launched.\n"
            + "\n".join(f"- {item}" for item in missing)
        )


def progress_to(command: str) -> Progress:
    def emit(message: str) -> None:
        print(f"dryheave {command}: {message}", file=sys.stderr, flush=True)

    return emit


_progress = progress_to("bench")


EXECUTABLES = {AgentKind.CLAUDE: "claude", AgentKind.CODEX: "codex"}


@dataclass(frozen=True)
class RunSettings:
    workspace: Workspace
    progress: Progress
    new_run: bool = False
    check_only: bool = False


def _native_paths(settings: RunSettings) -> tuple[Path, Path]:
    workspace = settings.workspace
    runtime_root = workspace.path("running")
    transport = resolve_transport(None, workspace)
    if transport is None:
        raise InputError(
            "No tui-test was found for this workspace or on PATH. Install and record it with "
            "`dryheave init --install-tui-test` in the workspace (or record one with "
            "`dryheave init --tui-test PATH`); `dryheave doctor` shows what is missing."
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
    progress: Progress,
) -> None:
    with store.native_lock():
        root = store.root / FAILED_LAUNCHES / uuid4().hex
        manifests = check_snapshots(
            root, variants, plan, environment=host.environment, home=host.home
        )
        commands = slash_commands(plan)
        for name, profile in profiles.items():
            progress(f"launch check {name}: starting the agent without a prompt")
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


def _execute(  # noqa: PLR0913
    store: ObjectStore,
    bench_id: str,
    resume: str | None,
    options: RunOptions,
    *,
    host: HostContext,
    cases_dir: Path | None,
    progress: Progress,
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
                cases_dir=cases_dir,
            )
        except (MissingSkillError, SnapshotChangedError) as error:
            if resume is None:
                raise
            raise type(error)(f"{error} {RESUME_ADVICE[type(error)].format(run=resume)}") from error
        progress(f"run {summary.run_id} captured; grading")
        grade_captured_run(store, summary, cancelled)
    return summary.run_id


def _checkpoint_report(
    store: ObjectStore, workspace: Workspace | None, report: RunReport, label: str = "bench"
) -> dict[str, JsonValue]:
    message = f"{label}: {report.run_id}"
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


@dataclass(frozen=True)
class BenchRequest:
    case_ids: tuple[str, ...]
    variants: tuple[VariantChoice, ...]
    simulated_user: RoleChoice
    judge: RoleChoice | None
    done_check_judge: RoleChoice | None
    budget: RunBudget
    follow_ups: bool
    repetitions: int
    seed: int
    baseline_runs: dict[str, str] = field(default_factory=dict)
    derive_budgets: bool = False
    case_names: dict[str, str] = field(default_factory=dict)
    name: str | None = None
    baseline_of: str | None = None
    reuse_finished: bool = True
    label: str = "bench"


def _frozen_bench(store: ObjectStore, request: BenchRequest) -> tuple[str, dict[str, str]]:
    claude = EXECUTABLES[AgentKind.CLAUDE]
    judge, check_judge = (
        claude_role_recipe(choice, claude, JUDGE_BUDGET) if choice else None
        for choice in (request.judge, request.done_check_judge)
    )
    profiles = capture_variants(store, request.variants, EXECUTABLES)
    draft = bench_draft(
        request.case_ids,
        profiles,
        simulated_user=claude_role_recipe(
            request.simulated_user,
            claude,
            SIMULATED_USER_BUDGET,
            conversation_policy="design-approval",
        ),
        judge=judge,
        done_check_judge=check_judge,
        repetitions=request.repetitions,
        seed=request.seed,
        name=request.name,
    )
    return create_bench(store, draft, bench_file=request.name is not None), profiles


def _check_baselines(store: ObjectStore, bench: FrozenBench, request: BenchRequest) -> None:
    follow_ups = (
        follow_ups_enabled(RunOptions(follow_ups=request.follow_ups, budget=request.budget))
        if request.derive_budgets
        else None
    )
    for case_id, run_id in request.baseline_runs.items():
        check_baseline(
            store,
            run_id,
            bench,
            case_id,
            case_name=request.case_names.get(case_id, case_id),
            bench_name=request.name or "NAME",
            follow_ups=follow_ups,
        )


def _derived_budgets(
    store: ObjectStore, request: BenchRequest, progress: Progress
) -> dict[str, RunBudget]:
    if not request.derive_budgets:
        return {}
    budgets = {}
    for case_id, run_id in request.baseline_runs.items():
        case_name = request.case_names.get(case_id, case_id)
        derived = baseline_budget(
            store, run_id, case_name=case_name, bench_name=request.name or "NAME"
        )
        progress(f"case {case_name}: {derived.describe()}")
        budgets[case_id] = derived.budget
    return budgets


def _refuse_changed_bench(
    store: ObjectStore,
    bench: FrozenBench,
    options: RunOptions,
    request: BenchRequest,
    previous: PreviousRun | None,
) -> None:
    if request.name is None:
        return
    unfinished = unfinished_named_run(store, request.name)
    if unfinished is None or (previous is not None and previous.run_id == unfinished.run_id):
        return
    changes = bench_changes(store, unfinished, bench, options)
    listed = ", ".join(changes) or "its run options"
    new_run = "pass --new-run to start a fresh run (the unfinished run stays in the store)"
    if changes and set(changes) <= INPUT_CHANGES:
        raise InputError(
            f"Bench {request.name} has the same file but its inputs changed since its "
            f"unfinished run {unfinished.run_id}: {listed}. Resuming that run would mix them; "
            f"{new_run}."
        )
    raise InputError(
        f"Bench {request.name} changed since its unfinished run {unfinished.run_id}: {listed}. "
        f"Restore benches/{request.name}.json to resume that run, or {new_run}."
    )


def _run_options(
    store: ObjectStore,
    bench_id: str,
    request: BenchRequest,
    paths: tuple[Path, Path],
    progress: Progress,
) -> RunOptions:
    with store.verified_once():
        _check_baselines(store, load_bench(store, bench_id), request)
        return RunOptions(
            mode="native",
            runtime_root=str(paths[0]),
            transport=str(paths[1]),
            follow_ups=request.follow_ups,
            budget=request.budget,
            budgets=_derived_budgets(store, request, progress),
            baseline_runs=request.baseline_runs,
            baseline_of=request.baseline_of,
        )


def run_request(
    settings: RunSettings, store: ObjectStore, request: BenchRequest, host: HostContext
) -> dict[str, JsonValue]:
    progress = settings.progress
    paths = _native_paths(settings)
    bench_id, profiles = _frozen_bench(store, request)
    fresh = settings.new_run or settings.check_only
    with store.verified_once():
        options = _run_options(store, bench_id, request, paths, progress)
        previous = resumable_run(store, bench_id, options)
        if not fresh:
            _refuse_changed_bench(store, load_bench(store, bench_id), options, request, previous)
        next_step = (
            previous
            if previous is not None and previous.finished and request.reuse_finished and not fresh
            else bench_follow_ups(store, bench_id, options)
        )
    workspace = settings.workspace
    if isinstance(next_step, PreviousRun):
        progress(f"run {next_step.run_id} already finished; pass --new-run to spend on another")
        run_id = next_step.run_id
    else:
        _launch_checks(
            store,
            request.variants,
            profiles,
            paths,
            follow_ups=follow_ups_enabled(options),
            plan=next_step,
            host=host,
            progress=progress,
        )
        if settings.check_only:
            return {
                "bench_id": bench_id,
                "profiles": dict(profiles),
                "launch_check": "ready",
            }
        resume = (
            None if previous is None or previous.finished or settings.new_run else previous.run_id
        )
        run_id = _execute(
            store,
            bench_id,
            resume,
            options,
            host=host,
            cases_dir=workspace.cases_dir,
            progress=progress,
        )
    status = run_status(store, run_id)
    journal = RunStore(store.root).inspect(run_id)
    report = report_run(store, run_id)
    stop_reasons = {state.attempt_id: state.stop_reason for state in status.attempts}
    for line in attempt_progress_lines(report, stop_reasons):
        progress(line)
    return _checkpoint_report(store, workspace, report, request.label) | {
        "run_id": run_id,
        "bench_id": bench_id,
        "profiles": dict(profiles),
        "live_config": summary_live_config(journal.events),
        "results": summarize(report, stop_reasons),
        "next": _next_hint(run_id, workspace),
    }


def _workspace(args: argparse.Namespace) -> Workspace:
    workspace: Workspace | None = args.benchmark_workspace
    if workspace is None:
        raise InputError(
            "Run bench inside a dryheave init workspace; bench files live in its benches/ folder."
        )
    return workspace


def _frozen_case_id(store: ObjectStore, name: str) -> str:
    try:
        case_id = store.resolve(name)
    except NotFoundError as error:
        raise InputError(
            f"Case {name} is not frozen; freeze {name} first: dryheave case freeze {name}"
        ) from error
    if store.get(case_id).kind != ObjectKind.CASE:
        raise InputError(f"{name} names a {store.get(case_id).kind.value}, not a frozen case.")
    return case_id


def _named_case_id(store: ObjectStore, name: str) -> str:
    if re.fullmatch(r"[0-9a-f]{64}", name):
        raise InputError(
            f"Name the case by its cases/NAME folder, not by object ID {name}, so dryheave can "
            "check that the folder was not edited since its freeze."
        )
    return _frozen_case_id(store, name)


def current_case(store: ObjectStore, workspace: Workspace, name: str) -> str:
    case_id = _named_case_id(store, name)
    folder = workspace.cases_dir / name
    if (folder / CASE_FILE).is_file() and case_fingerprint(
        read_case_folder(folder)
    ) != frozen_fingerprint(store, case_id):
        raise InputError(
            f"cases/{name} changed since it was frozen; freeze {name} first: run "
            f"dryheave case check {name}, dryheave case red-green {name} and "
            f"dryheave case freeze {name} again."
        )
    return case_id


def _bench_variant(choice: VariantChoice) -> BenchVariant:
    return BenchVariant.model_validate(
        {
            "name": choice.name,
            "agent": choice.agent.value,
            "model": choice.role.model,
            "effort": choice.role.effort,
            "removed_mcp_servers": choice.removed_mcp_servers,
        }
    )


def _variant_choice(variant: BenchVariant) -> VariantChoice:
    return checked_variant(
        VariantChoice(
            name=variant.name,
            agent=AgentKind(variant.agent),
            role=RoleChoice(model=variant.model, effort=variant.effort),
            removed_mcp_servers=variant.removed_mcp_servers,
        )
    )


def _role(text: str) -> str:
    choice = parse_role(text)
    return choice.model if choice.effort is None else f"{choice.model}@{choice.effort}"


def _create(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    workspace = _workspace(args)
    path = bench_file_path(workspace.benches_dir, args.name)
    variants = tuple(map(parse_variant, args.variant))
    case_ids = {name: _named_case_id(store, name) for name in dict.fromkeys(args.case)}
    found = newest_baselines(store, case_ids.values())
    figures = {name: getattr(args, name) for name in FIGURES if getattr(args, name) is not None}
    try:
        variant_entries = [_bench_variant(choice) for choice in variants]
    except ValidationError as error:
        raise InputError(validation_message(error)) from error
    bench = bench_file(
        {
            "cases": tuple(
                BenchCase(case=name, baseline=found.get(case_id, SKIPPED))
                for name, case_id in case_ids.items()
            ),
            "variants": tuple(variant_entries),
            "repetitions": args.repetitions,
            "simulated_user": _role(args.simulated_user),
            "judge": _role(args.judge),
            "done_check_judge": _role(args.done_check_judge) if args.done_check_judge else None,
            "follow_ups": args.follow_ups,
            "budget": {**figures, "from_baseline": args.budget_from_baseline},
        }
    )
    _refuse_underived_budget(bench, args.name)
    write_bench_file(path, bench, replace=args.replace)
    for item in bench.cases:
        _progress(
            f"case {item.case}: "
            + (NO_BASELINE if item.baseline == SKIPPED else f"baseline run {item.baseline}")
        )
    return checkpoint(workspace, f"bench: create {args.name}", (path,)) | {
        "path": str(path),
        "bench": bench.model_dump(mode="json"),
        "next": f"dryheave bench run {args.name} --check-only",
    }


def _refuse_underived_budget(bench: BenchFile, name: str) -> None:
    skipped = bench.skipped()
    if bench.budget.from_baseline and len(skipped) == len(bench.cases):
        raise InputError(
            "The budget comes from baselines, but no case has a baseline run ("
            + ", ".join(skipped)
            + "); run `dryheave baseline CASE --agent AGENT` first, then create the bench "
            f"again with `dryheave bench create {name} ... --replace`, or drop "
            "--budget-from-baseline."
        )


def _run(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    workspace = _workspace(args)
    bench = read_bench_file(bench_file_path(workspace.benches_dir, args.name))
    _refuse_underived_budget(bench, args.name)
    case_ids = {item.case: current_case(store, workspace, item.case) for item in bench.cases}
    variants = tuple(map(_variant_choice, bench.variants))
    host = HostContext(os.environ, Path.home())
    require_credentials(
        missing_role_credentials({variant.agent for variant in variants}, host.environment)
    )
    if bench.skipped():
        _progress(f"{NO_BASELINE} Cases without a baseline: {', '.join(bench.skipped())}")
    request = BenchRequest(
        case_ids=tuple(case_ids.values()),
        variants=variants,
        simulated_user=parse_role(bench.simulated_user),
        judge=parse_role(bench.judge),
        done_check_judge=parse_role(bench.done_check_judge) if bench.done_check_judge else None,
        budget=bench.budget.run_budget(),
        follow_ups=bench.follow_ups,
        repetitions=bench.repetitions,
        seed=bench.seed,
        baseline_runs={
            case_ids[item.case]: item.baseline for item in bench.cases if item.baseline != SKIPPED
        },
        derive_budgets=bench.budget.from_baseline,
        case_names={case_id: name for name, case_id in case_ids.items()},
        name=args.name,
        label=f"bench {args.name}",
    )
    settings = RunSettings(
        workspace, progress=_progress, new_run=args.new_run, check_only=args.check_only
    )
    result = run_request(settings, store, request, host)
    return result | ({"skipped_baselines": list(bench.skipped())} if bench.skipped() else {})


def _register_create(benches: CommandGroup) -> None:
    parser = benches.add(
        "create",
        help_text="Write benches/NAME.json: the frozen cases, the variants to compare and the "
        "simulated user, judges and budget; each case's baseline is its newest passed baseline "
        'run, or "skipped".',
        audiences=("agent",),
        skills=("create-bench",),
        scenario="The user named the cases and the variants to compare; save the bench file, "
        "then check it with bench run NAME --check-only.",
    )
    parser.add_argument("name", help="Bench name; the file is benches/NAME.json.")
    parser.add_argument(
        "--case",
        action="append",
        required=True,
        metavar="CASE",
        help="Repeat per case: a frozen case's name (its cases/NAME folder and alias).",
    )
    parser.add_argument(
        "--variant",
        action="append",
        required=True,
        metavar="NAME=[AGENT:]MODEL[@EFFORT][,-mcp:SERVER]",
        help="Repeat per variant; AGENT is claude (default) or codex. Each starts from the same "
        "snapshot of that agent's live config; -mcp:SERVER is Claude-only.",
    )
    parser.add_argument(
        "--simulated-user",
        default=DEFAULT_SIMULATED_USER,
        metavar="MODEL[@EFFORT]",
        help="Default %(default)s.",
    )
    parser.add_argument(
        "--judge",
        default=DEFAULT_JUDGE,
        metavar="MODEL[@EFFORT]",
        help="Judges the criteria (default %(default)s).",
    )
    parser.add_argument(
        "--done-check-judge",
        metavar="MODEL[@EFFORT]",
        help="Judges the criteria at each done check; defaults to the judge.",
    )
    parser.add_argument("--repetitions", type=int, default=1)
    parser.add_argument(
        "--no-follow-ups",
        dest="follow_ups",
        action="store_false",
        default=True,
        help="Skip the cases' follow-up prompts; done checks and nudges still run.",
    )
    defaults = RunBudget()
    parser.add_argument(
        "--max-turns",
        type=int,
        help=f"Most turns the agent may take before an attempt ends "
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
        action="store_true",
        help="Derive each case's turns, simulated user replies and done checks from its baseline "
        "run: ceil(used x 1.5) + 5 each. A case without a baseline keeps the default budget.",
    )
    parser.add_argument(
        "--replace", action="store_true", help="Overwrite an existing benches/NAME.json."
    )
    CommandRegistry.handler(parser, _create)


def _register_run(benches: CommandGroup) -> None:
    parser = benches.add(
        "run",
        help_text="Run benches/NAME.json: check that its cases are frozen and its baselines "
        "match, then launch check, run, grade and report.",
        audiences=("user", "agent"),
        skills=("create-bench", "run-bench"),
        scenario="The user approved the bench plan; --check-only first freezes the bench and "
        "checks launches without model calls.",
    )
    parser.add_argument("name", help="Bench name; reads benches/NAME.json.")
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Freeze inputs and run the launch check without sending anything to a model.",
    )
    parser.add_argument(
        "--new-run",
        action="store_true",
        help="Start another run even if one already finished, or if an unfinished run used an "
        "earlier version of the bench.",
    )
    CommandRegistry.handler(parser, _run)


def register_bench(registry: CommandRegistry) -> None:
    benches = registry.group(
        "bench",
        help_text="Create and run benches: benches/NAME.json lists the cases, variants and "
        "settings to compare.",
        audiences=("user", "agent"),
    )
    _register_create(benches)
    _register_run(benches)
