import shutil
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from threading import Event
from uuid import uuid4

from pydantic import JsonValue

from dryheave.attempt_layout import AGENT_HOME, TERMINAL, WORKSPACE
from dryheave.bench_models import (
    BenchSpec,
    FrozenBench,
    ScoringConfig,
    VariantSpec,
)
from dryheave.benches import load_bench, load_role
from dryheave.drivers.artifacts import ArtifactWriter
from dryheave.drivers.auth import RuntimeBindings
from dryheave.drivers.base import TransportError
from dryheave.drivers.dialogs import composer, delivered_prompt, submittable
from dryheave.drivers.log_source import NativeLogSource, native_log_root
from dryheave.drivers.models import DriverLimits, Observation, Screen
from dryheave.drivers.session import DriverSession, normalize_input
from dryheave.drivers.tui_test import TuiTestTerminal
from dryheave.errors import DryheaveError, InputError
from dryheave.feedback_loop import slash_steps
from dryheave.journals import RunStore
from dryheave.live_config import (
    journaled_manifests,
    live_source,
    require_servers,
    snapshot_directory,
    snapshot_live_config,
)
from dryheave.models import (
    AgentKind,
    JournalEvent,
    ObjectKind,
    TrialStage,
)
from dryheave.pricing import builtin_price_table
from dryheave.profile_launch import (
    LaunchOptions,
    LiveSnapshots,
    launch_environment,
    materialize_profile,
)
from dryheave.profile_models import (
    CaptureSpec,
    LiveConfigManifest,
)
from dryheave.profiles import capture_profile
from dryheave.report_models import AttemptReport, GroupMetrics, RunReport
from dryheave.repositories import create_empty_repository
from dryheave.result_models import Grading, report_word
from dryheave.role_choices import VariantChoice, variant_recipe
from dryheave.role_models import RoleRecipe
from dryheave.runner import (
    FollowUpPlan,
    require_snapshot_skills,
    run_status,
    selected_follow_up_plan,
)
from dryheave.runner_models import RunOptions
from dryheave.runner_state import ExecutionJournal
from dryheave.storage import ObjectStore

PROBE = "dryheave launch check"
LAUNCH_CHECK_SECONDS = 180.0


def bench_draft(  # noqa: PLR0913
    case_ids: tuple[str, ...],
    profiles: Mapping[str, str],
    *,
    simulated_user: RoleRecipe,
    judge: RoleRecipe | None,
    done_check_judge: RoleRecipe | None = None,
    repetitions: int,
    seed: int,
    name: str | None = None,
) -> BenchSpec:
    return BenchSpec(
        name=name or f"Bench {case_ids[0][:12]}: " + " vs ".join(profiles),
        cases=case_ids,
        variants=tuple(
            VariantSpec(name=name, profile=profile) for name, profile in profiles.items()
        ),
        repetitions=repetitions,
        seed=seed,
        simulated_user=simulated_user,
        scoring=ScoringConfig(
            judge=judge, done_check_judge=done_check_judge, prices=builtin_price_table()
        ),
    )


def capture_variants(
    store: ObjectStore,
    variants: tuple[VariantChoice, ...],
    executables: Mapping[AgentKind, str],
) -> dict[str, str]:
    names = [variant.name for variant in variants]
    if len(set(names)) != len(names):
        raise InputError("Variant names must be unique.")
    return {
        variant.name: capture_profile(
            store, CaptureSpec(recipe=variant_recipe(variant, executables[variant.agent]))
        )
        for variant in variants
    }


def bench_follow_ups(store: ObjectStore, bench_id: str, options: RunOptions) -> FollowUpPlan:
    return selected_follow_up_plan(store, load_bench(store, bench_id), options)


def slash_commands(plan: FollowUpPlan) -> tuple[str, ...]:
    return tuple(step.prompt for steps in plan.follow_ups.values() for step in slash_steps(steps))


def snapshot_for_check(
    agent: AgentKind, root: Path, *, environment: Mapping[str, str], home: Path
) -> LiveConfigManifest:
    return snapshot_live_config(
        live_source(agent, environment, home), root / snapshot_directory(agent)
    )


def check_snapshots(
    root: Path,
    variants: tuple[VariantChoice, ...],
    plan: FollowUpPlan,
    *,
    environment: Mapping[str, str],
    home: Path,
) -> dict[AgentKind, LiveConfigManifest]:
    try:
        manifests = {
            agent: snapshot_for_check(agent, root, environment=environment, home=home)
            for agent in sorted({variant.agent for variant in variants})
        }
        if AgentKind.CLAUDE in manifests:
            require_servers(
                manifests[AgentKind.CLAUDE].mcp_servers,
                (name for variant in variants for name in variant.removed_mcp_servers),
            )
        if AgentKind.CODEX in manifests:
            require_snapshot_skills(plan, manifests[AgentKind.CODEX])
    except BaseException:
        discard_check(root)
        raise
    return manifests


def summary_live_config(events: Sequence[JournalEvent]) -> dict[str, JsonValue]:
    return {
        agent.value: manifest.model_dump(mode="json", exclude={"agent"})
        for agent, manifest in sorted(journaled_manifests(events).items())
    }


def launch_check(  # noqa: PLR0913
    store: ObjectStore,
    profile_id: str,
    root: Path,
    *,
    runtime_root: Path,
    environment: Mapping[str, str],
    manifests: Mapping[AgentKind, LiveConfigManifest],
    follow_ups: bool,
    commands: tuple[str, ...] = (),
) -> Observation:
    workspace = root / profile_id[:12] / WORKSPACE
    create_empty_repository(workspace)
    plan = materialize_profile(
        store,
        profile_id,
        workspace.parent / AGENT_HOME,
        workspace,
        LaunchOptions(probe_version=True, live=LiveSnapshots(root, manifests)),
    )
    if not plan.launchable:
        raise InputError(
            "Variant profile is not launchable: " + ", ".join(item.code for item in plan.issues)
        )
    limits = DriverLimits.for_duration(LAUNCH_CHECK_SECONDS)
    artifacts = ArtifactWriter(workspace.parent / TERMINAL, limits.max_artifact_bytes)
    terminal = TuiTestTerminal(runtime_root / uuid4().hex[:10], limits=limits)
    source = NativeLogSource(
        native_log_root(Path(plan.config_roots["config"]), plan.agent),
        plan.agent,
        artifacts,
        limits=limits,
    )
    session = DriverSession(
        terminal, source, artifacts, agent=plan.agent, limits=limits, cancelled=Event()
    )
    with RuntimeBindings(plan, environment), session:
        observation = session.start(plan, launch_environment(plan, environment))
        if observation.state != "ready":
            return observation
        delivered = tuple(delivered_prompt(plan.agent, command) for command in commands)
        try:
            return _probe(terminal, plan.agent, observation, delivered if follow_ups else ())
        except TransportError as error:
            return Observation(
                state="unsupported",
                reason=f"The typing probe lost its terminal acknowledgement: {error}",
                text=observation.text,
            )


def _probe(
    terminal: TuiTestTerminal, agent: AgentKind, ready: Observation, commands: tuple[str, ...]
) -> Observation:
    typed = (PROBE, *dict.fromkeys(text for command in commands for text in _typings(command)))
    hint = (
        "check that Claude's command menu offers it."
        if agent == AgentKind.CLAUDE
        else "check that the input box shows it unchanged."
    )
    for text in typed:
        terminal.paste(text)
        if not _settles(terminal, partial(submittable, agent, text=text)):
            return _unsupported(
                terminal,
                "Typed text did not appear in the input box as typed."
                if text == PROBE
                else f"Follow-up command {text!r} was not ready to submit as typed; {hint}",
            )
        if not _clears(terminal, agent):
            return _unsupported(terminal, "The input box could not be cleared after typing.")
    return ready


def _typings(command: str) -> tuple[str, ...]:
    normalized = normalize_input(command)
    return normalized.split(maxsplit=1)[0], normalized


def _clears(terminal: TuiTestTerminal, agent: AgentKind) -> bool:
    for _ in range(4):
        terminal.clear_line()
        if _settles(terminal, lambda screen: composer(agent, screen) == ""):
            return True
    return False


def _settles(terminal: TuiTestTerminal, condition: Callable[[Screen], bool]) -> bool:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if condition(terminal.state()):
            return True
        time.sleep(0.2)
    return False


def _unsupported(terminal: TuiTestTerminal, reason: str) -> Observation:
    return Observation(state="unsupported", reason=reason, text=terminal.state().text)


def discard_check(root: Path) -> None:
    shutil.rmtree(root, ignore_errors=True)


@dataclass(frozen=True)
class PreviousRun:
    run_id: str
    finished: bool


def resume_key(options: RunOptions) -> tuple[object, ...]:
    return (
        options.follow_ups,
        options.budget,
        options.budgets,
        options.baseline_runs,
        options.baseline_of,
    )


def resumable_run(store: ObjectStore, bench_id: str, options: RunOptions) -> PreviousRun | None:
    runs = RunStore(store.root)
    matching = sorted(
        (
            metadata
            for metadata in map(runs.read_metadata, runs.list_runs())
            if metadata.bench_id == bench_id
        ),
        key=lambda metadata: metadata.created_at,
    )
    compatible = next(
        (
            (metadata, saved)
            for metadata in reversed(matching)
            if (saved := ExecutionJournal(runs.inspect(metadata.run_id)).options) is None
            or resume_key(saved) == resume_key(options)
        ),
        None,
    )
    if compatible is None:
        return None
    return PreviousRun(
        run_id=compatible[0].run_id,
        finished=_finished(store, compatible[0].run_id),
    )


def _finished(store: ObjectStore, run_id: str) -> bool:
    status = run_status(store, run_id)
    return not status.unstarted_trials and all(
        state.stage == TrialStage.FINISHED for state in status.attempts
    )


@dataclass(frozen=True)
class NamedRun:
    run_id: str
    bench: FrozenBench
    options: RunOptions | None


def _named_bench(store: ObjectStore, bench_id: str, name: str) -> bool:
    try:
        bench = store.read_payload(bench_id, FrozenBench, kind=ObjectKind.BENCH)
    except DryheaveError:
        return False
    return bench.bench_file and bench.name == name


def _verified_bench(store: ObjectStore, bench_id: str) -> FrozenBench | None:
    try:
        return store.load(bench_id, FrozenBench, kind=ObjectKind.BENCH)
    except DryheaveError:
        return None


def unfinished_named_run(store: ObjectStore, name: str) -> NamedRun | None:
    runs = RunStore(store.root)
    newest_first = sorted(
        map(runs.read_metadata, runs.list_runs()),
        key=lambda metadata: metadata.created_at,
        reverse=True,
    )
    named = {
        bench_id: _named_bench(store, bench_id, name)
        for bench_id in {metadata.bench_id for metadata in newest_first}
    }
    with store.verified_once():
        latest = next(
            (
                (metadata.run_id, bench)
                for metadata in newest_first
                if named[metadata.bench_id]
                and (bench := _verified_bench(store, metadata.bench_id)) is not None
            ),
            None,
        )
    if latest is None or _finished(store, latest[0]):
        return None
    run_id, bench = latest
    return NamedRun(run_id, bench, ExecutionJournal(runs.inspect(run_id)).options)


def _variant_changes(before: FrozenBench, after: FrozenBench) -> tuple[str, ...]:
    old = {variant.name: variant.profile_id for variant in before.variants}
    new = {variant.name: variant.profile_id for variant in after.variants}
    return tuple(
        f"variant {name} "
        + ("added" if name not in old else "removed" if name not in new else "changed")
        for name in sorted(old.keys() | new.keys())
        if old.get(name) != new.get(name)
    )


INPUT_CHANGES = frozenset({"price table", "per-case budgets"})


def _scoring(store: ObjectStore, bench: FrozenBench) -> ScoringConfig:
    return load_role(store, bench.scoring_id, ScoringConfig, ObjectKind.SCORING)


def bench_changes(
    store: ObjectStore, before: NamedRun, after: FrozenBench, options: RunOptions
) -> tuple[str, ...]:
    saved = before.options
    old_scoring = _scoring(store, before.bench)
    new_scoring = _scoring(store, after)
    checks = (
        ("cases", before.bench.case_ids == after.case_ids),
        ("repetitions", before.bench.repetitions == after.repetitions),
        ("seed", before.bench.seed == after.seed),
        ("simulated user", before.bench.simulated_user_id == after.simulated_user_id),
        (
            "judges",
            (old_scoring.judge, old_scoring.done_check_judge)
            == (new_scoring.judge, new_scoring.done_check_judge),
        ),
        ("price table", old_scoring.prices == new_scoring.prices),
        ("follow-ups", saved is None or saved.follow_ups == options.follow_ups),
        ("budget", saved is None or saved.budget == options.budget),
        ("per-case budgets", saved is None or saved.budgets == options.budgets),
        ("baselines", saved is None or saved.baseline_runs == options.baseline_runs),
    )
    return (
        *(name for name, same in checks if not same),
        *_variant_changes(before.bench, after),
    )


def _price_versions(attempts: Sequence[AttemptReport]) -> list[str]:
    return sorted(
        {
            record.price_version
            for attempt in attempts
            for role in (attempt.roles or (attempt.result.roles if attempt.result else ()))
            for record in role.records
            if record.price_version
        }
    )


def _group_measures(
    group: GroupMetrics | None, attempts: Sequence[AttemptReport]
) -> dict[str, JsonValue]:
    if group is None:
        return {}
    payload = group.model_dump(mode="json", exclude={"variant"})
    payload["price_versions"] = _price_versions(attempts)
    return payload


def _tally(pairs: Sequence[tuple[str, str]]) -> dict[str, JsonValue]:
    return {
        identifier: dict(Counter(value for name, value in pairs if name == identifier))
        for identifier in sorted({name for name, _ in pairs})
    }


def _attempt_summary(
    attempt: AttemptReport, stop_reasons: Mapping[str, str | None]
) -> dict[str, JsonValue]:
    result, topline = attempt.result, attempt.topline
    return {
        "attempt_id": attempt.attempt_id,
        "stop_reason": stop_reasons.get(attempt.attempt_id),
        "outcome": result.outcome if result else None,
        "outcome_reason": result.outcome_reason if result else None,
        "unaided_score": topline.unaided_score if topline else None,
        "nudge_rounds": topline.nudge_rounds if topline else None,
        "exclusions": list(result.not_counted_reasons) if result else [],
        "right_first_time": topline.right_first_time if topline else None,
        "follow_ups": topline.follow_ups if topline else None,
    }


def summarize(report: RunReport, stop_reasons: Mapping[str, str | None]) -> dict[str, JsonValue]:
    def attempts(name: str) -> list[AttemptReport]:
        return [attempt for attempt in report.attempts if (attempt.variant or "unknown") == name]

    def group(name: str) -> GroupMetrics | None:
        return next((item for item in report.groups if item.variant == name), None)

    def results(name: str) -> list[Grading]:
        return [attempt.result for attempt in attempts(name) if attempt.result is not None]

    summary: dict[str, JsonValue] = {
        name: {
            "attempts": [_attempt_summary(attempt, stop_reasons) for attempt in attempts(name)],
            "verdicts": _tally(
                [
                    (item.criterion_id, item.verdict)
                    for result in results(name)
                    for item in result.criteria
                    if item.verdict
                ]
            ),
            "criteria": _tally(
                [
                    (item.criterion_id, item.outcome)
                    for result in results(name)
                    for item in result.criteria
                ]
            ),
            "measures": _group_measures(group(name), attempts(name)),
        }
        for name in sorted({attempt.variant or "unknown" for attempt in report.attempts})
    }
    for baseline in report.baselines:
        summary[f"{baseline.label} for case {baseline.case_id[:12]}"] = {
            "baseline": True,
            "case_id": baseline.case_id,
            "run_id": baseline.run_id,
            "budget": baseline.budget.model_dump(mode="json"),
            "measures": baseline.group.model_dump(mode="json", exclude={"variant"}),
        }
    return summary


def attempt_progress_lines(
    report: RunReport, stop_reasons: Mapping[str, str | None]
) -> tuple[str, ...]:
    def line(attempt: AttemptReport) -> str:
        topline = attempt.topline
        parts = [f"attempt {attempt.attempt_id} stopped ({stop_reasons.get(attempt.attempt_id)})"]
        if topline is not None and topline.outcome is not None:
            parts.append(
                f"outcome {report_word(topline.outcome)}"
                + (
                    f" ({report_word(topline.outcome_reason)})"
                    if topline.outcome != "pass" and topline.outcome_reason
                    else ""
                )
            )
        if topline is not None and topline.follow_ups is not None:
            parts.append(f"follow-ups {topline.follow_ups}")
            parts.append(f"nudge rounds {topline.nudge_rounds}")
            parts.append(f"right first time {topline.right_first_time}")
        return "; ".join(parts)

    return tuple(line(attempt) for attempt in report.attempts)
