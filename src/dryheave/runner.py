import os
import signal
import sys
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

from dryheave.bench_models import FrozenBench
from dryheave.benches import inspect_bench, load_bench
from dryheave.cases import FollowUpStep, load_frozen_case
from dryheave.cases import follow_ups as case_follow_ups
from dryheave.constants import MAX_RUNTIME_PATH_BYTES
from dryheave.errors import DryheaveError, InputError
from dryheave.feedback_loop import follow_ups_enabled, require_follow_up_skills, slash_steps
from dryheave.host import HostContext
from dryheave.journals import RunStore
from dryheave.live_config import (
    codex_skills,
    journaled_manifests,
    live_source,
    load_snapshot_manifest,
    require_servers,
    snapshot_directory,
    snapshot_live_config,
    verify_snapshot,
)
from dryheave.models import AgentKind, ObjectKind, TrialStage
from dryheave.native_recovery import reconcile_store_ownership
from dryheave.profile_models import LiveConfigManifest, NativeRecipe
from dryheave.profiles import load_profile
from dryheave.red_green_models import RedGreenRecord
from dryheave.runner_attempt import TrialExecution
from dryheave.runner_models import CapturedAttempt, RunBudget, RunOptions, RunSummary
from dryheave.runner_recovery import recover_attempt
from dryheave.runner_state import ExecutionJournal
from dryheave.storage import ObjectStore


def load_capture(store: ObjectStore, reference: str) -> CapturedAttempt:
    with store.verified_once():
        return _load_capture(store, store.resolve(reference))


def _load_capture(store: ObjectStore, identifier: str) -> CapturedAttempt:
    captured, manifest = store.load_with_manifest(
        identifier, CapturedAttempt, kind=ObjectKind.CAPTURE
    )
    if manifest.references != (captured.bench_id,):
        raise InputError("Captured attempt must reference its exact frozen bench.")
    bench = load_bench(store, captured.bench_id)
    trial = next((item for item in bench.trials if item.trial_id == captured.trial_id), None)
    if trial is None or (
        trial.case_id,
        trial.profile_id,
        bench.simulated_user_id,
        bench.scoring_id,
    ) != (captured.case_id, captured.profile_id, captured.simulated_user_id, captured.scoring_id):
        raise InputError("Captured attempt input identities differ from the bench.")
    if load_frozen_case(store, captured.case_id).voice_id != captured.voice_id:
        raise InputError("Captured voice differs from the frozen case.")
    if captured.launch_plan is not None and captured.launch_plan.profile_id != captured.profile_id:
        raise InputError("Captured launch plan differs from the trial profile.")
    blobs = store.read_blobs(identifier)
    expected = dict(captured.evidence_files)
    for entry in (*captured.workspace.files, *captured.workspace.git_files):
        if entry.blob in expected:
            raise InputError("Capture evidence overlaps task or Git files.")
        expected[entry.blob] = entry.sha256
        if entry.blob not in blobs:
            raise InputError("Capture blob map omits a declared file.")
        if len(blobs[entry.blob]) != entry.size:
            raise InputError("Saved file size differs from its declared size.")
    if any(not name.startswith("evidence/") for name in captured.evidence_files):
        raise InputError("Captured evidence requires its dedicated blob namespace.")
    for name in (captured.workspace.patch_file, captured.workspace.git_inventory_file):
        if name is not None:
            if name not in {"final.patch", "git-inventory.txt"} or name in expected:
                raise InputError("Invalid reserved capture evidence path.")
            expected[name] = manifest.files.get(name, "")
    if manifest.files != expected:
        raise InputError("Capture blob map differs from its declared evidence.")
    return captured


def _summary(
    execution: ExecutionJournal, bench: FrozenBench | None, input_error: str | None = None
) -> RunSummary:
    attempted = {state.trial_id for state in execution.attempts.values()}
    return RunSummary(
        run_id=execution.journal.metadata.run_id,
        bench_id=execution.journal.metadata.bench_id,
        options=execution.options,
        scheduled_trials=len(bench.trials) if bench is not None else None,
        input_error=input_error,
        attempts=tuple(execution.attempts.values()),
        unstarted_trials=tuple(
            trial.trial_id
            for trial in (bench.trials if bench else ())
            if trial.trial_id not in attempted
        ),
        pending_grading=tuple(
            state.capture_id
            for state in execution.attempts.values()
            if state.capture_id is not None and state.stage != TrialStage.FINISHED
        ),
    )


def run_status(store: ObjectStore, run_id: str) -> RunSummary:
    journal = RunStore(store.root).inspect(run_id)
    execution = ExecutionJournal(journal)
    bench, error = inspect_bench(store, journal.metadata.bench_id)
    return _summary(execution, bench, error)


def _options(options: RunOptions) -> RunOptions:
    if options.mode == "native":
        if options.runtime_root is None or options.transport is None:
            raise InputError("Native run requires --runtime-root PATH and --tui-test PATH.")
        root = Path(options.runtime_root).absolute()
        if len(os.fsencode(root / ("x" * 10))) > MAX_RUNTIME_PATH_BYTES:
            raise InputError(
                "Runtime root must leave room for a unique 10-byte child within the 70-byte TUI_TEST_HOME limit."
            )
        return options.model_copy(
            update={"runtime_root": str(root), "transport": str(Path(options.transport).absolute())}
        )
    if options.runtime_root is not None or options.transport is not None:
        raise InputError("Offline fixture mode has no native terminal runtime.")
    return options


class SlashTrial(NamedTuple):
    variant: str
    recipe: NativeRecipe
    skill_names: tuple[str, ...]


class FollowUpPlan(NamedTuple):
    follow_ups: dict[str, tuple[FollowUpStep, ...]]
    slash_trials: tuple[SlashTrial, ...]


def follow_up_plan(store: ObjectStore, bench: FrozenBench) -> FollowUpPlan:
    cases = {
        case_id: load_frozen_case(store, case_id)
        for case_id in sorted({trial.case_id for trial in bench.trials})
    }
    steps = {case_id: case_follow_ups(case.case) for case_id, case in cases.items()}
    skill_names = {
        case_id: tuple(step.skill_name for step in slash_steps(case_steps) if step.skill_name)
        for case_id, case_steps in steps.items()
    }
    trials = [trial for trial in bench.trials if skill_names[trial.case_id]]
    recipes = {
        profile: load_profile(store, profile).recipe
        for profile in {trial.profile_id for trial in trials}
    }
    return FollowUpPlan(
        steps,
        tuple(
            SlashTrial(trial.variant, recipes[trial.profile_id], skill_names[trial.case_id])
            for trial in trials
        ),
    )


def require_follow_up_support(plan: FollowUpPlan) -> None:
    if not all(
        trial.recipe.agent == AgentKind.CLAUDE or trial.recipe.live_codex
        for trial in plan.slash_trials
    ):
        raise InputError(
            "Slash-command follow-ups are only delivered to Claude and to Codex on its live config."
        )


def codex_follow_up_skills(plan: FollowUpPlan) -> dict[str, tuple[str, ...]]:
    skills: dict[str, tuple[str, ...]] = {}
    for trial in plan.slash_trials:
        if trial.recipe.agent == AgentKind.CODEX:
            skills[trial.variant] = tuple(
                dict.fromkeys((*skills.get(trial.variant, ()), *trial.skill_names))
            )
    return skills


def require_snapshot_skills(plan: FollowUpPlan, manifest: LiveConfigManifest) -> None:
    require_follow_up_skills("Codex", codex_follow_up_skills(plan), manifest.skills)


@contextmanager
def cancellation_signals(cancelled: threading.Event) -> Iterator[None]:
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = {kind: signal.getsignal(kind) for kind in (signal.SIGTERM, signal.SIGINT)}

    def cancel(_signal: int, _frame: object) -> None:
        cancelled.set()

    try:
        for kind in previous:
            signal.signal(kind, cancel)
        yield
    finally:
        for kind, handler in previous.items():
            signal.signal(kind, handler)


def _host_paths(options: RunOptions) -> RunOptions:
    return options.model_copy(update={"runtime_root": None, "transport": None})


def case_folders(store: ObjectStore, bench: FrozenBench, cases_dir: Path | None) -> tuple[str, ...]:
    if cases_dir is None:
        return ()
    names = {
        name: identifier
        for name, identifier in store.aliases().items()
        if identifier in bench.case_ids and "/" not in name
    }
    for identifier in bench.case_ids:
        red_green = load_frozen_case(store, identifier).red_green_id
        if red_green is not None:
            names[store.load(red_green, RedGreenRecord, kind=ObjectKind.RED_GREEN).case_name] = (
                identifier
            )
    return tuple(str(cases_dir.absolute() / name) for name in sorted(names))


def _advanced_expressible(options: RunOptions) -> bool:
    plain = RunOptions(
        mode=options.mode,
        strict=options.strict,
        follow_ups=options.follow_ups,
        budget=RunBudget(max_done_checks=options.budget.max_done_checks),
    )
    return _host_paths(options) == _host_paths(plain)


def _resume_advice(options: RunOptions) -> str:
    if _advanced_expressible(options):
        return (
            "resume it here with `dryheave advanced run --resume RUN --runtime-root PATH "
            "--tui-test PATH`, repeating the options it started with"
        )
    return (
        "resume it with `dryheave bench run NAME` for the bench that started it, which passes "
        "the runtime root and tui-test itself; `advanced run --resume` cannot express its "
        "budget and baseline options"
    )


def _resume_differs_advice() -> str:
    return (
        "Resume it with the command and options that started it, or pass --new-run to "
        "`dryheave bench run` to start a fresh run."
    )


def _resume_options(execution: ExecutionJournal, options: RunOptions | None) -> RunOptions | None:
    if execution.options is None:
        execution.configure(_options(options or RunOptions()))
        return None
    if options is None:
        if execution.options.mode == "native" and execution.host_paths_moved():
            raise InputError(
                f"Run {execution.journal.metadata.run_id} was started under another store; "
                f"{_resume_advice(execution.options)}."
            )
        return None
    supplied = _options(options)
    if _host_paths(execution.options) != _host_paths(supplied):
        raise InputError(
            f"Resume cannot change frozen run execution options of run "
            f"{execution.journal.metadata.run_id}. {_resume_differs_advice()}"
        )
    return supplied


def run_bench(  # noqa: PLR0913
    store: ObjectStore,
    reference: str | None = None,
    *,
    resume: str | None = None,
    retry: tuple[str, ...] = (),
    options: RunOptions | None = None,
    cancelled: threading.Event | None = None,
    host: HostContext,
    cases_dir: Path | None = None,
) -> RunSummary:
    identifier = store.resolve(reference) if reference is not None else None
    if resume is None:
        if identifier is None:
            raise InputError("A new run requires a frozen bench reference.")
        bench = load_bench(store, identifier)
        selected = _options(options or RunOptions())
        if selected.mode == "offline-fixture" and not bench.fixture:
            raise InputError("Offline fixture mode requires a frozen agent fixture.")
        if retry:
            raise InputError("Explicit retry requires --resume RUN_ID.")
        _require_follow_up_inputs(selected_follow_up_plan(store, bench, selected), host)
        resume = RunStore(store.root).create(identifier)
        print(f"dryheave run reserved: {resume}", file=sys.stderr, flush=True)
    cancelled = cancelled or threading.Event()
    with RunStore(store.root).open(resume, bench_id=identifier) as journal:
        execution = ExecutionJournal(journal)
        supplied = _resume_options(execution, options)
        with store.native_lock(), cancellation_signals(cancelled):
            execution.locate(
                runtime_root=supplied.runtime_root if supplied else None,
                transport=supplied.transport if supplied else None,
            )
            reconcile_store_ownership(store, execution)
            try:
                bench = load_bench(store, journal.metadata.bench_id)
            except DryheaveError as error:
                journal.append(
                    "input-integrity-failed", {"code": error.code, "message": str(error)}
                )
                for state in tuple(execution.attempts.values()):
                    if state.stage == TrialStage.STOPPING and state.capture_id is None:
                        execution.save(
                            state.model_copy(
                                update={
                                    "stop_reason": "invalid_inputs",
                                    "capture_error": str(error),
                                }
                            )
                        )
                raise
            execution.locate(case_folders=case_folders(store, bench, cases_dir) or None)
            manifests = _prepare_live_config(store, execution, bench, host)
            if AgentKind.CODEX in manifests and execution.options is not None:
                require_snapshot_skills(
                    selected_follow_up_plan(store, bench, execution.options),
                    manifests[AgentKind.CODEX],
                )
            _run_trials(
                store,
                execution,
                bench,
                retry,
                cancelled,
                host.environment,
                manifests=manifests,
            )
        result = _summary(execution, bench)
        journal.write_result(result.model_dump(mode="json"))
        return result


def selected_follow_up_plan(
    store: ObjectStore, bench: FrozenBench, options: RunOptions
) -> FollowUpPlan:
    return follow_up_plan(store, bench) if follow_ups_enabled(options) else FollowUpPlan({}, ())


def _require_follow_up_inputs(plan: FollowUpPlan, host: HostContext) -> None:
    require_follow_up_support(plan)
    skills = codex_follow_up_skills(plan)
    if skills:
        require_follow_up_skills(
            "Codex",
            skills,
            codex_skills(live_source(AgentKind.CODEX, host.environment, host.home).root),
        )


def _prepare_live_config(
    store: ObjectStore,
    execution: ExecutionJournal,
    bench: FrozenBench,
    host: HostContext,
) -> dict[AgentKind, LiveConfigManifest]:
    profiles = [
        load_profile(store, identifier)
        for identifier in sorted({trial.profile_id for trial in bench.trials})
    ]
    live = [profile for profile in profiles if profile.recipe.config_source == "live"]
    recorded = journaled_manifests(execution.journal.events)
    manifests: dict[AgentKind, LiveConfigManifest] = {}
    for agent in sorted({profile.recipe.agent for profile in live}):
        snapshot = execution.journal.path / snapshot_directory(agent)
        manifest = recorded.get(agent)
        if manifest is None:
            if snapshot.exists():
                manifest = load_snapshot_manifest(snapshot)
                verify_snapshot(snapshot, manifest)
            else:
                manifest = snapshot_live_config(
                    live_source(agent, host.environment, host.home), snapshot
                )
            execution.journal.append("live-config", manifest.model_dump(mode="json"))
        else:
            verify_snapshot(snapshot, manifest)
        manifests[agent] = manifest
        require_servers(
            manifest.mcp_servers,
            (
                name
                for profile in live
                if profile.recipe.agent == agent
                for name in profile.recipe.removed_mcp_servers
            ),
        )
    return manifests


def _run_trials(  # noqa: PLR0913
    store: ObjectStore,
    execution: ExecutionJournal,
    bench: FrozenBench,
    retry: tuple[str, ...],
    cancelled: threading.Event,
    inherited: Mapping[str, str],
    *,
    manifests: Mapping[AgentKind, LiveConfigManifest],
) -> None:
    trials = {trial.trial_id: trial for trial in bench.trials}
    attempted = {state.trial_id for state in execution.attempts.values()}
    if len(set(retry)) != len(retry) or any(identifier not in attempted for identifier in retry):
        raise InputError("Retry must name distinct previously attempted trials in this run.")
    if any(state.capture_error for state in execution.attempts.values()):
        raise InputError("Frozen input integrity failed; further agent launches are blocked.")
    for state in tuple(execution.attempts.values()):
        if state.trial_id not in trials:
            raise InputError("Journal names a trial outside its bench.")
        if state.stage in {
            TrialStage.RESERVED,
            TrialStage.PREPARING,
            TrialStage.LAUNCHING,
            TrialStage.INTERACTING,
            TrialStage.STOPPING,
        }:
            recover_attempt(
                TrialExecution(store, execution, bench, trials[state.trial_id], state, cancelled)
            )
    if any(state.capture_error for state in execution.attempts.values()):
        raise InputError("Frozen input integrity failed; further agent launches are blocked.")
    for trial in bench.trials:
        if cancelled.is_set():
            break
        if trial.trial_id in attempted and trial.trial_id not in retry:
            continue
        state = execution.reserve(trial.trial_id)
        runner = TrialExecution(store, execution, bench, trial, state, cancelled)
        runner.execute(inherited, manifests)
        if (
            runner.state.capture_error
            or not runner.cleanup.terminal_closed
            or not runner.cleanup.known_writers_stopped
        ):
            break
