import math
import re
import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from typing import Literal

from pydantic import JsonValue

from dryheave.bench_models import (
    FrozenBench,
    ScoringConfig,
    TrialSpec,
    done_check_judge_recipe,
)
from dryheave.benches import inspect_bench, load_bench, load_role
from dryheave.criterion_metrics import credit_summary
from dryheave.errors import DryheaveError, InputError
from dryheave.feedback_loop import follow_ups_enabled
from dryheave.grading_inputs import load_grading_inputs, role_metrics, saved_judge_calls
from dryheave.integrity import load_grading
from dryheave.journals import RunStore
from dryheave.metrics import total_input
from dryheave.models import ObjectId, ObjectKind, TokenUsage, TrialStage
from dryheave.profiles import load_profile
from dryheave.report_models import (
    AttemptReport,
    AttemptTopline,
    BaselineVariant,
    Comparison,
    Counting,
    CriterionSummary,
    Distribution,
    GroupMetrics,
    GroupTopline,
    MetricSummary,
    ModelSetup,
    PairChange,
    PriceBasis,
    RunReport,
    RunSetup,
)
from dryheave.result_models import (
    CriterionResult,
    FeedbackOutcome,
    Grading,
    MetricValue,
    RoleMetrics,
    UsageCharge,
)
from dryheave.role_models import RoleRecipe
from dryheave.runner_models import RunOptions
from dryheave.runner_state import ExecutionJournal
from dryheave.serialization import canonical_json, digest
from dryheave.storage import ObjectStore


def _finite_float(value: float) -> float | None:
    try:
        converted = float(value)
    except OverflowError:
        return None
    return converted if math.isfinite(converted) else None


def distribution(values: Iterable[float | int | None]) -> Distribution:
    numbers = list(values)
    observed = [
        converted
        for value in numbers
        if value is not None and (converted := _finite_float(value)) is not None
    ]
    try:
        stdev = statistics.stdev(observed) if len(observed) > 1 else None
    except (OverflowError, statistics.StatisticsError):
        stdev = None
    return Distribution(
        count=len(observed),
        unknown=len(numbers) - len(observed),
        minimum=min(observed) if observed else None,
        maximum=max(observed) if observed else None,
        mean=statistics.mean(observed) if observed else None,
        median=statistics.median(observed) if observed else None,
        stdev=stdev,
    )


def _reported_case_id(result: Grading) -> ObjectId | None:
    return result.graded_case_id or result.case_id


GRADED_OUTCOMES: dict[str | None, Literal["pass", "fail"]] = {
    "pass": "pass",
    "fail": "fail",
    "met": "pass",
    "unmet": "fail",
}


def _graded_outcome(item: CriterionResult) -> Literal["pass", "fail"] | None:
    return GRADED_OUTCOMES.get(item.outcome if item.source == "rubric" else item.verdict)


def _criteria_summary(counted: list[Grading]) -> tuple[CriterionSummary, ...]:
    by_case_criterion: dict[tuple[ObjectId, str], list[CriterionResult]] = defaultdict(list)
    for result in counted:
        case_id = _reported_case_id(result)
        if case_id is None:
            continue
        for item in result.criteria:
            by_case_criterion[(case_id, item.criterion_id)].append(item)
    return tuple(
        CriterionSummary(
            case_id=case_id,
            criterion_id=criterion_id,
            passes=sum(_graded_outcome(item) == "pass" for item in items),
            graded=sum(_graded_outcome(item) is not None for item in items),
            scores=distribution(item.score for item in items),
        )
        for (case_id, criterion_id), items in by_case_criterion.items()
    )


def _metrics_summary(counted: list[Grading]) -> tuple[MetricSummary, ...]:
    by_case_metric: dict[tuple[ObjectId, str], list[MetricValue]] = defaultdict(list)
    for result in counted:
        case_id = _reported_case_id(result)
        if case_id is None:
            continue
        for metrics_result in result.metrics:
            for value in metrics_result.values:
                by_case_metric[(case_id, value.metric_id)].append(value)
    return tuple(
        MetricSummary(
            case_id=case_id,
            metric_id=metric_id,
            label=items[0].label,
            unit=items[0].unit,
            values=distribution(
                item.value for item in items if isinstance(item.value, int | float)
            ),
        )
        for (case_id, metric_id), items in by_case_metric.items()
    )


def _latest_counted(attempts: list[AttemptReport]) -> list[Grading]:
    latest = {item.trial_id: item for item in attempts}
    return [
        item.result
        for item in latest.values()
        if item.result and item.result.counted and not item.current_exclusions
    ]


def _latest_finished(attempts: list[AttemptReport]) -> list[Grading]:
    latest = {item.trial_id: item for item in attempts}
    return [
        item.result for item in latest.values() if item.result and item.result.phase == "finished"
    ]


def attempt_counting(item: AttemptReport) -> Counting:
    if item.result is None:
        return "unchecked"
    if item.result.counted and not item.current_exclusions:
        return "counted"
    return "excluded" if item.current_exclusions or item.result.not_counted_reasons else "ungraded"


def price_basis(records: Iterable[UsageCharge]) -> PriceBasis:
    charges = list(records)
    return PriceBasis(
        kinds=tuple(sorted(Counter(item.cost_kind for item in charges).items())),
        bases=tuple(sorted(Counter(item.model_basis for item in charges).items())),
        currencies=tuple(sorted({item.currency for item in charges if item.currency})),
        versions=tuple(sorted({item.price_version for item in charges if item.price_version})),
        dates=tuple(sorted({item.price_date for item in charges if item.price_date})),
    )


def _attempt_roles(item: AttemptReport) -> tuple[RoleMetrics, ...]:
    return item.roles or (item.result.roles if item.result else ())


def _group_key(item: AttemptReport) -> tuple[str, str]:
    return (item.variant or "unknown", item.result.mode if item.result else item.mode or "pending")


def _mean(values: Iterable[float | int | None]) -> float | None:
    observed = [value for value in values if value is not None]
    return statistics.fmean(observed) if observed else None


def _agent_role(item: AttemptReport) -> RoleMetrics | None:
    return next((role for role in _attempt_roles(item) if role.role == "agent"), None)


def _total_tokens(tokens: TokenUsage) -> int | None:
    total = total_input(tokens)
    if total is None or tokens.output is None:
        return None
    return total + tokens.output


def attempt_topline(item: AttemptReport, *, latest: bool) -> AttemptTopline:
    agent = _agent_role(item)
    result = item.result
    feedback = result.feedback if result else None
    account = result.criterion_account if result else None
    finished = result is not None and result.phase == "finished"
    return AttemptTopline(
        latest=latest,
        turns=result.accepted_turns if result else None,
        seconds=result.agent_seconds if result else None,
        tokens=_total_tokens(agent.known_tokens) if agent else None,
        cost=agent.known_cost if agent else None,
        currency=agent.currency if agent else None,
        outcome=result.outcome if result and finished else None,
        outcome_reason=result.outcome_reason if result else None,
        unaided_score=account.unaided_score if account else None,
        nudge_rounds=account.nudge_rounds if account else None,
        right_first_time=feedback.right_first_time if feedback else None,
        follow_ups=_follow_ups_text(feedback),
        follow_ups_delivered=feedback.delivered_follow_ups if feedback else 0,
        follow_ups_declared=feedback.follow_ups if feedback else 0,
        counted=attempt_counting(item) == "counted",
    )


def _follow_ups_text(feedback: FeedbackOutcome | None) -> str | None:
    if feedback is None:
        return None
    if feedback.follow_ups == 0:
        return "off"
    return f"{feedback.delivered_follow_ups}/{feedback.follow_ups}"


def group_topline(toplines: list[AttemptTopline]) -> GroupTopline:
    currencies = {item.currency for item in toplines if item.cost is not None}
    counted = [item for item in toplines if item.counted]
    return GroupTopline(
        attempts=len(toplines),
        turns=_mean(item.turns for item in toplines),
        seconds=_mean(item.seconds for item in toplines),
        tokens=_mean(item.tokens for item in toplines),
        cost=_mean(item.cost for item in toplines) if len(currencies) <= 1 else None,
        currency=next(iter(currencies)) if len(currencies) == 1 else None,
        passes=sum(item.outcome == "pass" for item in counted),
        graded=sum(item.outcome in {"pass", "fail"} for item in counted),
        unaided_score=_mean(item.unaided_score for item in counted),
        nudge_rounds=_mean(item.nudge_rounds for item in counted),
        right_first_time_passes=sum(1 for item in toplines if item.right_first_time == "passed"),
        right_first_time_attempts=sum(
            1 for item in toplines if item.right_first_time not in (None, "none")
        ),
        follow_ups_delivered=sum(item.follow_ups_delivered for item in toplines),
        follow_ups_declared=sum(item.follow_ups_declared for item in toplines),
    )


def _derived_group(group: GroupMetrics, members: list[AttemptReport]) -> GroupMetrics:
    return group.model_copy(
        update={
            "price_basis": price_basis(
                record
                for item in members
                for role in _attempt_roles(item)
                for record in role.records
            ),
            "credit": credit_summary(_latest_finished(members), _latest_counted(members)),
            "topline": group_topline(
                [item.topline for item in members if item.topline and item.topline.latest]
            ),
        }
    )


def with_derived(report: RunReport) -> RunReport:
    latest = {item.trial_id: item.attempt_id for item in report.attempts}
    attempts = tuple(
        item.model_copy(
            update={
                "counting": attempt_counting(item),
                "topline": attempt_topline(item, latest=latest[item.trial_id] == item.attempt_id),
            }
        )
        for item in report.attempts
    )
    members: dict[tuple[str, str], list[AttemptReport]] = defaultdict(list)
    for item in attempts:
        members[_group_key(item)].append(item)
    return report.model_copy(
        update={
            "attempts": attempts,
            "groups": tuple(
                _derived_group(group, members[(group.variant, group.mode)])
                for group in report.groups
            ),
        }
    )


def _group(
    variant: str, mode: str, attempts: list[AttemptReport], scheduled: int | None
) -> GroupMetrics:
    results = [item.result for item in attempts if item.result is not None]
    counted = [
        item.result
        for item in attempts
        if item.result and item.result.counted and not item.current_exclusions
    ]
    latest_counted = _latest_counted(attempts)
    reasons = Counter(
        reason
        for item in attempts
        for reason in dict.fromkeys(
            (*item.current_exclusions, *(item.result.not_counted_reasons if item.result else ()))
        )
    )
    spend: dict[str, float] = defaultdict(float)
    unknown = partial = 0
    costs = []
    role_costs: dict[str, list[float | None]] = defaultdict(list)
    agent_tokens: list[TokenUsage | None] = []
    for attempt in attempts:
        roles = _attempt_roles(attempt)
        agent_tokens.append(roles[0].known_tokens if roles else None)
        totals = []
        currency = set()
        for role in roles:
            role_totals = []
            role_currency = set()
            for record in role.records:
                if record.cost is not None:
                    if record.cost or record.currency:
                        spend[record.currency or "UNSPECIFIED"] += record.cost
                    totals.append(record.cost)
                    role_totals.append(record.cost)
                    if record.cost or record.currency:
                        currency.add(record.currency)
                        role_currency.add(record.currency)
                else:
                    unknown += 1
            role_costs[role.role].append(
                sum(role_totals) if role_totals and len(role_currency) <= 1 else None
            )
        incomplete = not roles or any(role.coverage in {"partial", "unknown"} for role in roles)
        partial += int(incomplete)
        costs.append(sum(totals) if totals and len(currency) <= 1 and not incomplete else None)
    return GroupMetrics(
        variant=variant,
        mode=mode,
        scheduled_trials=scheduled,
        attempts=len(attempts),
        completed=sum(item.stage == TrialStage.FINISHED for item in attempts),
        scored=sum(item.outcome != "indeterminate" for item in results),
        counted=len(counted),
        cheat_check_excluded=sum(
            any(
                reason != "not_scored"
                for reason in (
                    *item.current_exclusions,
                    *(item.result.not_counted_reasons if item.result else ()),
                )
            )
            for item in attempts
        ),
        not_counted_reasons=dict(reasons),
        counted_passes=sum(item.outcome == "pass" for item in counted),
        counted_completion_rate=sum(item.outcome == "pass" for item in counted) / len(counted)
        if counted
        else None,
        agents_reporting_completion=sum(item.agent_observation == "completed" for item in results),
        durations=distribution(item.agent_seconds for item in counted),
        input_tokens=distribution(item.roles[0].known_tokens.uncached_input for item in counted),
        output_tokens=distribution(item.roles[0].known_tokens.output for item in counted),
        accepted_turns=distribution(item.accepted_turns for item in counted),
        known_spend_by_currency=dict(spend),
        unknown_cost_records=unknown,
        partial_cost_attempts=partial,
        costs=distribution(costs),
        cache_read_tokens=distribution(
            tokens.cache_read if tokens else None for tokens in agent_tokens
        ),
        cache_write_tokens=distribution(
            tokens.cache_write if tokens else None for tokens in agent_tokens
        ),
        total_input_tokens=distribution(
            total_input(tokens) if tokens else None for tokens in agent_tokens
        ),
        criteria=_criteria_summary(latest_counted),
        metrics=_metrics_summary(latest_counted),
        user_replies=distribution(
            item.criterion_account.user_replies if item.criterion_account else None
            for item in latest_counted
        ),
        cost_by_role={role: distribution(values) for role, values in role_costs.items()},
    )


def group_metrics(
    attempts: tuple[AttemptReport, ...],
    scheduled: dict[str, int] | None = None,
    mode: str = "pending",
) -> tuple[GroupMetrics, ...]:
    groups: dict[tuple[str, str], list[AttemptReport]] = defaultdict(list)
    for item in attempts:
        groups[_group_key(item)].append(item)
    for variant in scheduled or {}:
        if not any(key[0] == variant for key in groups):
            groups[(variant, mode)] = []
    return tuple(
        _group(variant, mode, items, scheduled.get(variant) if scheduled else None)
        for (variant, mode), items in sorted(groups.items())
    )


def report_run(
    store: ObjectStore,
    reference: str,
    *,
    journal_limit: int | None = None,
    execution: ExecutionJournal | None = None,
    baseline: bool = True,
) -> RunReport:
    with store.verified_once():
        return _report_run(
            store, reference, journal_limit=journal_limit, execution=execution, baseline=baseline
        )


def _report_run(
    store: ObjectStore,
    reference: str,
    *,
    journal_limit: int | None,
    execution: ExecutionJournal | None,
    baseline: bool,
) -> RunReport:
    if not re.fullmatch(r"[0-9a-f]{32}", reference):
        return with_derived(store.load(reference, RunReport, kind=ObjectKind.PORTABLE_REPORT))
    if execution is None:
        execution = ExecutionJournal(RunStore(store.root).inspect(reference, limit=journal_limit))
    journal = execution.journal
    bench, input_error = inspect_bench(store, journal.metadata.bench_id)
    trials = {item.trial_id: item for item in bench.trials} if bench else {}
    rows = []
    for state in execution.attempts.values():
        result = load_grading(store, state.grading_id) if state.grading_id else None
        raw: Literal["available", "invalid", "unavailable"] = "unavailable"
        current: tuple[str, ...] = ("current_inputs_invalid",) if input_error else ()
        capture_id = state.capture_id or state.quarantine_id
        if capture_id:
            try:
                store.verify(capture_id)
                raw = "available"
            except DryheaveError:
                raw = "invalid"
                current = (*current, "current_capture_invalid")
        if result and result.phase == "finished":
            roles = result.roles
            stalled_calls = result.stalled_calls
        else:
            inputs = load_grading_inputs(store, execution, state)
            roles = role_metrics(inputs, state, saved_judge_calls(execution, state))
            stalled_calls = (
                result.stalled_calls
                if result and result.stalled_calls
                else inputs.capture.stalled_calls
                if inputs.capture
                else ()
            )
        rows.append(
            AttemptReport(
                attempt_id=state.attempt_id,
                trial_id=state.trial_id,
                variant=trials[state.trial_id].variant
                if state.trial_id in trials
                else result.variant
                if result
                else None,
                stage=state.stage.value,
                grading_id=state.grading_id,
                capture_id=state.capture_id,
                quarantine_id=state.quarantine_id,
                pairing_id=_pair_identity(
                    trials.get(state.trial_id) or result,
                    bench.simulated_user_id
                    if bench
                    else result.simulated_user_id
                    if result
                    else None,
                    bench.scoring_id if bench else result.scoring_id if result else None,
                    execution.options.mode if execution.options else None,
                ),
                result=result,
                current_exclusions=current,
                raw_evidence=raw,
                mode=execution.options.mode if execution.options else None,
                roles=roles,
                stalled_calls=stalled_calls,
            )
        )
    attempted = {item.trial_id for item in rows}
    scheduled = dict(Counter(item.variant for item in trials.values())) if bench else None
    return with_derived(
        RunReport(
            run_id=reference,
            created_at=journal.metadata.created_at,
            bench_id=journal.metadata.bench_id,
            compatibility_id=digest(
                canonical_json(
                    {
                        "cases": ",".join(sorted(bench.case_ids)),
                        "simulated_user": bench.simulated_user_id,
                        "scoring": bench.scoring_id,
                        "seed": bench.seed,
                        "repetitions": bench.repetitions,
                        "mode": execution.options.mode if execution.options else None,
                    }
                )
            )
            if bench
            else None,
            durable_sequence=journal.sequence,
            scheduled_trials=len(trials) if bench else None,
            unstarted_trials=tuple(item for item in trials if item not in attempted),
            input_error=input_error,
            attempts=tuple(rows),
            groups=group_metrics(
                tuple(rows), scheduled, execution.options.mode if execution.options else "pending"
            ),
            bench_name=bench.name if bench is not None and bench.bench_file else None,
            budget=execution.options.budget if execution.options else None,
            budgets=execution.options.budgets if execution.options else {},
            baselines=_baselines(store, bench, execution) if baseline else (),
            skipped_baselines=_skipped_baselines(bench, execution.options),
        )
    )


def _done_check_judge(store: ObjectStore, bench: FrozenBench) -> RoleRecipe | None:
    return done_check_judge_recipe(
        load_role(store, bench.scoring_id, ScoringConfig, ObjectKind.SCORING)
    )


def baseline_differences(
    store: ObjectStore,
    baseline: ExecutionJournal,
    bench: FrozenBench,
    case_id: str,
    *,
    follow_ups: bool | None,
) -> tuple[str, ...]:
    options = baseline.options
    baseline_bench = load_bench(store, baseline.journal.metadata.bench_id)
    checks = (
        ("case", options is not None and options.baseline_of == case_id),
        ("case", baseline_bench.case_ids == (case_id,)),
        ("simulated user", baseline_bench.simulated_user_id == bench.simulated_user_id),
        (
            "done-check judge",
            _done_check_judge(store, baseline_bench) == _done_check_judge(store, bench),
        ),
        (
            "follow-up setting",
            follow_ups is None
            or (options is not None and follow_ups_enabled(options) == follow_ups),
        ),
    )
    return tuple(dict.fromkeys(name for name, same in checks if not same))


def _baseline_row(
    store: ObjectStore, bench: FrozenBench, options: RunOptions, case_id: str, run_id: str
) -> BaselineVariant | None:
    try:
        baseline = ExecutionJournal(RunStore(store.root).inspect(run_id))
        if baseline_differences(
            store,
            baseline,
            bench,
            case_id,
            follow_ups=None,
        ):
            return None
    except (DryheaveError, OSError):
        return None
    report = report_run(store, run_id, execution=baseline, baseline=False)
    group = next(iter(report.groups), None)
    if group is None or len(report.groups) != 1 or baseline.options is None:
        return None
    return BaselineVariant(
        case_id=case_id,
        run_id=report.run_id,
        label=f"{group.variant} (n={group.attempts})",
        budget=baseline.options.budget,
        group=group,
    )


def _baselines(
    store: ObjectStore, bench: FrozenBench | None, execution: ExecutionJournal
) -> tuple[BaselineVariant, ...]:
    options = execution.options
    if bench is None or options is None:
        return ()
    rows = (
        _baseline_row(store, bench, options, case_id, options.baseline_runs[case_id])
        for case_id in bench.case_ids
        if case_id in options.baseline_runs
    )
    return tuple(row for row in rows if row is not None)


def _skipped_baselines(bench: FrozenBench | None, options: RunOptions | None) -> tuple[str, ...]:
    if bench is None or options is None or not bench.bench_file:
        return ()
    return tuple(case_id for case_id in bench.case_ids if case_id not in options.baseline_runs)


def _recipe_setup(recipe: RoleRecipe | None) -> ModelSetup:
    if recipe is None:
        return ModelSetup(status="none")
    return ModelSetup(
        status="configured",
        kind=recipe.kind,
        model=recipe.model,
        effort=recipe.effort,
        identity=digest(canonical_json(recipe)),
    )


def _variant_setup(store: ObjectStore, profile_id: str) -> tuple[ModelSetup, str | None]:
    try:
        recipe = load_profile(store, profile_id).recipe
    except DryheaveError as error:
        return ModelSetup(
            status="unavailable", identity=profile_id
        ), f"Profile {profile_id}: {error}"
    return (
        ModelSetup(
            status="configured",
            kind=recipe.agent,
            model=recipe.model,
            effort=recipe.effort,
            identity=profile_id,
        ),
        None,
    )


def _bench_setup(store: ObjectStore, run_id: str, bench_id: str) -> RunSetup:
    bench, error = inspect_bench(store, bench_id)
    if bench is None:
        return RunSetup(run_id=run_id, issues=(f"Bench {bench_id}: {error}",))
    issues: list[str] = []
    try:
        simulated_user = _recipe_setup(
            load_role(store, bench.simulated_user_id, RoleRecipe, ObjectKind.SIMULATED_USER)
        ).model_copy(update={"identity": bench.simulated_user_id})
    except DryheaveError as failure:
        simulated_user = ModelSetup(status="unavailable")
        issues.append(f"Simulated user {bench.simulated_user_id}: {failure}")
    try:
        scoring = load_role(store, bench.scoring_id, ScoringConfig, ObjectKind.SCORING)
    except DryheaveError as failure:
        scoring = None
        issues.append(f"Scoring {bench.scoring_id}: {failure}")
    variants = {}
    for variant in bench.variants:
        variants[variant.name], issue = _variant_setup(store, variant.profile_id)
        if issue:
            issues.append(issue)
    return RunSetup(
        run_id=run_id,
        case_ids=bench.case_ids,
        variants=variants,
        simulated_user=simulated_user,
        judge=_recipe_setup(scoring.judge) if scoring else ModelSetup(status="unavailable"),
        done_check_judge=_recipe_setup(done_check_judge_recipe(scoring))
        if scoring
        else ModelSetup(status="unavailable"),
        issues=tuple(issues),
    )


def _price_versions(report: RunReport) -> tuple[str, ...]:
    return tuple(
        sorted(
            {
                version
                for group in report.groups
                if group.price_basis
                for version in group.price_basis.versions
            }
        )
    )


def run_setups(store: ObjectStore, reports: Sequence[RunReport]) -> tuple[RunSetup, ...]:
    shared: dict[str, RunSetup] = {}
    for report in reports:
        if report.bench_id not in shared:
            shared[report.bench_id] = _bench_setup(store, report.run_id, report.bench_id)
    return tuple(
        shared[report.bench_id].model_copy(
            update={"run_id": report.run_id, "price_versions": _price_versions(report)}
        )
        for report in reports
    )


def _pair_identity(
    identity: TrialSpec | Grading | None,
    simulated_user_id: str | None,
    scoring_id: str | None,
    mode: str | None,
) -> str | None:
    if identity is None:
        return None
    values: dict[str, JsonValue] = {
        "case": identity.case_id,
        "simulated_user": simulated_user_id,
        "scoring": scoring_id,
        "repetition": identity.repetition,
        "seed": identity.seed,
        "mode": mode,
    }
    return None if None in values.values() else digest(canonical_json(values))


def _pairs(report: RunReport, variant: str | None) -> dict[tuple[object, ...], AttemptReport]:
    latest = {item.trial_id: item for item in report.attempts}
    pairs: dict[tuple[object, ...], AttemptReport] = {}
    for item in latest.values():
        if variant and item.variant != variant:
            continue
        result = item.result
        identity = item.pairing_id or (
            _pair_identity(result, result.simulated_user_id, result.scoring_id, result.mode)
            if result
            else None
        )
        pairs[(identity or item.trial_id, None if variant else item.variant)] = item
    return pairs


def compare_runs(
    store: ObjectStore,
    before: str,
    after: str,
    *,
    before_variant: str | None = None,
    after_variant: str | None = None,
    journal_limit: int | None = None,
) -> Comparison:
    if bool(before_variant) != bool(after_variant):
        raise InputError("Select both comparison variants, or neither.")
    before_reference = before if re.fullmatch(r"[0-9a-f]{32}", before) else store.resolve(before)
    after_reference = after if re.fullmatch(r"[0-9a-f]{32}", after) else store.resolve(after)
    with store.verified_once():
        left = report_run(store, before_reference, journal_limit=journal_limit)
        right = report_run(store, after_reference, journal_limit=journal_limit)
    earlier, later = _pairs(left, before_variant), _pairs(right, after_variant)
    signatures_known = left.compatibility_id is not None and right.compatibility_id is not None
    incompatible = (
        left.compatibility_id != right.compatibility_id
        if signatures_known
        else set(earlier) != set(later)
    )
    if not earlier or not later or incompatible:
        raise InputError(
            "Comparison requires matching frozen case/criteria/simulated user/scoring, repetitions, seeds and modes; select compatible variants explicitly."
        )
    pairs = []
    for key, row in earlier.items():
        changed = later.get(key)
        if changed is None:
            continue
        first, second = row.result, changed.result
        if (
            first is None
            or second is None
            or first.criteria_id != second.criteria_id
            or _reported_case_id(first) != _reported_case_id(second)
            or not first.counted
            or not second.counted
            or row.current_exclusions
            or changed.current_exclusions
        ):
            continue
        if first.case_id is None or first.repetition is None:
            raise InputError("Pair identities are incomplete.")
        outcomes = {item.criterion_id: item.outcome for item in first.criteria}
        verdicts = {item.criterion_id: item.verdict for item in first.criteria if item.verdict}
        pairs.append(
            PairChange(
                case_id=first.case_id,
                repetition=first.repetition,
                before_attempt=first.attempt_id,
                after_attempt=second.attempt_id,
                before_outcome=first.outcome,
                after_outcome=second.outcome,
                criterion_changes={
                    item.criterion_id: (outcomes[item.criterion_id], item.outcome)
                    for item in second.criteria
                    if item.criterion_id in outcomes
                },
                verdict_changes={
                    item.criterion_id: (verdicts.get(item.criterion_id, "missing"), item.verdict)
                    for item in second.criteria
                    if item.verdict
                },
            )
        )
    return Comparison(
        before=left.run_id,
        after=right.run_id,
        before_input=before,
        after_input=after,
        before_reference=before_reference,
        after_reference=after_reference,
        before_sequence=left.durable_sequence,
        after_sequence=right.durable_sequence,
        before_variant=before_variant,
        after_variant=after_variant,
        pairs=tuple(pairs),
        paired_count=len(pairs),
        excluded_before=sum(
            not item.result or not item.result.counted or bool(item.current_exclusions)
            for item in earlier.values()
        ),
        excluded_after=sum(
            not item.result or not item.result.counted or bool(item.current_exclusions)
            for item in later.values()
        ),
        before_metrics=tuple(
            group
            for group in left.groups
            if before_variant is None or group.variant == before_variant
        ),
        after_metrics=tuple(
            group
            for group in right.groups
            if after_variant is None or group.variant == after_variant
        ),
    )
