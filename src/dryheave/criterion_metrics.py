import math
import statistics
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise
from types import MappingProxyType

from annotated_types import Le

from dryheave.case_file import CaseFile
from dryheave.cases import GradedCriterion, must_criteria, phase_criteria, phase_names
from dryheave.feedback_loop import blocking_phase
from dryheave.judges import CriterionVerdict, DoneCheck, NudgeEvent
from dryheave.models import Name
from dryheave.report_models import CreditRow, CreditSummary, Distribution
from dryheave.result_models import (
    AttemptOutcome,
    CriterionAccount,
    CriterionCredit,
    CriterionProgress,
    CriterionResult,
    Grading,
    OutcomeReason,
    PhaseNudgeRounds,
)
from dryheave.runner_models import RunBudget

UNAIDED_CREDIT: Mapping[CriterionCredit, float] = MappingProxyType(
    {"unprompted": 1.0, "mentioned": 0.75, "nudged": 0.25, "missed": 0.0}
)
BUDGET_STOPS = frozenset(
    {"turn_budget", "simulated_user_budget", "role_budget", "done_check_budget"}
)
AGENT_STOPS = BUDGET_STOPS | {"timeout", "simulated_user_stop", "done_check_passed"}
BUDGET_FACTOR = 1.5
BUDGET_MARGIN = 5


@dataclass(frozen=True)
class Exchange:
    nudged: bool
    criterion_ids: tuple[str, ...]


@dataclass(frozen=True)
class AttemptCriteria:
    case: CaseFile
    results: Mapping[str, CriterionResult]
    done_checks: Sequence[DoneCheck]
    nudges: Sequence[NudgeEvent]
    exchanges: Sequence[Exchange]
    with_done_checks: bool


def reached_phases(
    case: CaseFile,
    verdict_sets: Iterable[Mapping[str, CriterionVerdict]],
    *,
    with_done_checks: bool,
) -> tuple[Name, ...]:
    phases = phase_names(case)
    if not with_done_checks:
        return phases
    last = len(phases) - 1
    reached = max(
        (
            last if (blocker := blocking_phase(case, verdicts)) is None else phases.index(blocker)
            for verdicts in verdict_sets
        ),
        default=0,
    )
    return phases[: reached + 1]


def done_check_verdicts(checks: Iterable[DoneCheck]) -> tuple[dict[str, CriterionVerdict], ...]:
    return tuple(
        {item.criterion_id: item.verdict for item in check.judgments}
        for check in checks
        if check.status == "completed"
    )


def scored_criteria(case: CaseFile) -> tuple[GradedCriterion, ...]:
    return tuple(item for item in must_criteria(case) if not item.criterion.user_volunteers)


def mentioned_criteria(case: CaseFile, exchanges: Iterable[Exchange]) -> frozenset[str]:
    scored = {item.criterion.id for item in scored_criteria(case)}
    nudged: set[str] = set()
    mentioned: set[str] = set()
    for exchange in exchanges:
        if exchange.nudged:
            nudged.update(exchange.criterion_ids)
        else:
            mentioned.update(
                identifier
                for identifier in exchange.criterion_ids
                if identifier in scored and identifier not in nudged
            )
    return frozenset(mentioned)


def _credit(
    item: GradedCriterion,
    result: CriterionResult | None,
    *,
    nudged: Collection[str],
    mentioned: Collection[str],
    reached: Collection[str],
) -> CriterionCredit:
    if item.phase not in reached:
        return "unreached"
    if result is None or result.verdict != "met":
        return "missed"
    if item.criterion.id in nudged:
        return "nudged"
    return "mentioned" if item.criterion.id in mentioned else "unprompted"


def criterion_credits(
    criteria: Iterable[GradedCriterion],
    results: Mapping[str, CriterionResult],
    nudged: Collection[str],
    mentioned: Collection[str],
    reached_phases: Collection[str],
) -> dict[Name, CriterionCredit]:
    return {
        item.criterion.id: _credit(
            item,
            results.get(item.criterion.id),
            nudged=nudged,
            mentioned=mentioned,
            reached=reached_phases,
        )
        for item in criteria
    }


def unaided_score(credits: Mapping[Name, CriterionCredit]) -> float | None:
    scored = [UNAIDED_CREDIT[credit] for credit in credits.values() if credit != "unreached"]
    return statistics.fmean(scored) if scored else None


def regressions(checks: Sequence[DoneCheck]) -> dict[str, int]:
    completed = [item for item in checks if item.status == "completed"]
    counts: Counter[str] = Counter()
    for before, after in pairwise(completed):
        if before.snapshot_digest == after.snapshot_digest:
            continue
        met = {item.criterion_id for item in before.judgments if item.verdict == "met"}
        counts.update(
            item.criterion_id
            for item in after.judgments
            if item.verdict == "unmet" and item.criterion_id in met
        )
    return dict(counts)


def right_first_time(checks: Iterable[DoneCheck]) -> dict[str, CriterionVerdict]:
    return next(iter(done_check_verdicts(checks)), {})


def nudge_rounds_by_phase(
    case: CaseFile, nudges: Sequence[NudgeEvent]
) -> tuple[PhaseNudgeRounds, ...]:
    return tuple(
        PhaseNudgeRounds(
            phase=phase,
            rounds=sum(event.phase == phase for event in nudges),
            criterion_ids=tuple(
                dict.fromkeys(
                    identifier
                    for event in nudges
                    if event.phase == phase
                    for identifier in event.criterion_ids
                )
            ),
        )
        for phase in phase_names(case)
        if any(event.phase == phase for event in nudges)
    )


def nudge_counts(nudges: Iterable[NudgeEvent]) -> Counter[str]:
    return Counter(
        identifier for event in nudges for identifier in dict.fromkeys(event.criterion_ids)
    )


def attempt_reached(attempt: AttemptCriteria) -> tuple[Name, ...]:
    return reached_phases(
        attempt.case,
        done_check_verdicts(attempt.done_checks),
        with_done_checks=attempt.with_done_checks,
    )


def criterion_account(attempt: AttemptCriteria) -> CriterionAccount:
    case = attempt.case
    criteria = phase_criteria(case)
    reached = attempt_reached(attempt)
    nudged = nudge_counts(attempt.nudges)
    mentioned = mentioned_criteria(case, attempt.exchanges)
    credits = criterion_credits(criteria, attempt.results, nudged, mentioned, reached)
    first = right_first_time(attempt.done_checks)
    regressed = regressions(attempt.done_checks)
    scored = {item.criterion.id for item in scored_criteria(case)}
    return CriterionAccount(
        unaided_score=unaided_score(
            {identifier: credit for identifier, credit in credits.items() if identifier in scored}
        )
        if _all_settled(attempt.results, credits, scored)
        else None,
        user_replies=sum(not exchange.nudged for exchange in attempt.exchanges),
        nudge_rounds=len(attempt.nudges),
        reached_phases=reached,
        unreached_phases=tuple(phase for phase in phase_names(case) if phase not in reached),
        nudge_rounds_by_phase=nudge_rounds_by_phase(case, attempt.nudges),
        criteria=tuple(
            CriterionProgress(
                criterion_id=item.criterion.id,
                must=item.criterion.must,
                phase=item.phase or "",
                credit=credits[item.criterion.id],
                nudges=nudged[item.criterion.id],
                mentioned=item.criterion.id in mentioned,
                right_first_time=first.get(item.criterion.id),
                regressions=regressed.get(item.criterion.id, 0),
            )
            for item in criteria
        ),
    )


def _all_settled(
    results: Mapping[str, CriterionResult],
    credits: Mapping[Name, CriterionCredit],
    scored: Collection[str],
) -> bool:
    return all(
        identifier in results and results[identifier].verdict in {"met", "unmet"}
        for identifier, credit in credits.items()
        if identifier in scored and credit != "unreached"
    )


def attempt_outcome(
    case: CaseFile,
    results: Mapping[str, CriterionResult],
    reached: Collection[str],
    stop_reason: str,
) -> tuple[AttemptOutcome, OutcomeReason]:
    musts = must_criteria(case)
    verdicts = {
        item.criterion.id: results[item.criterion.id].verdict
        if item.criterion.id in results
        else None
        for item in musts
    }
    unmet = [item for item in musts if verdicts[item.criterion.id] == "unmet"]
    budget = stop_reason in BUDGET_STOPS
    unobserved = stop_reason not in AGENT_STOPS
    if unmet and stop_reason == "role_error":
        return "indeterminate", "simulated_user_failed"
    if any(item.phase in reached for item in unmet) or (unmet and not unobserved):
        return "fail", "budget_exhausted" if budget else "unmet"
    if None in verdicts.values():
        return "indeterminate", "grading_error"
    if "disputed" in verdicts.values():
        return "indeterminate", "disputed"
    if "unclear" in verdicts.values():
        return "indeterminate", "unclear"
    if unmet:
        return "indeterminate", "phase_unreached"
    return "pass", "all_met"


def derived_figure(used: int) -> int:
    return math.ceil(used * BUDGET_FACTOR) + BUDGET_MARGIN


def derived_budget(*, turns: int, user_replies: int, done_checks: int) -> RunBudget:
    limits = RunBudget.model_fields
    return RunBudget(
        max_turns=min(derived_figure(turns), _maximum(limits["max_turns"].metadata)),
        max_user_replies=min(
            derived_figure(user_replies), _maximum(limits["max_user_replies"].metadata)
        ),
        max_done_checks=min(
            derived_figure(done_checks), _maximum(limits["max_done_checks"].metadata)
        ),
    )


def _maximum(metadata: Sequence[object]) -> int:
    return next(int(str(item.le)) for item in metadata if isinstance(item, Le))


def _rate(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def _distribution(values: Sequence[float]) -> Distribution:
    return Distribution(
        count=len(values),
        unknown=0,
        minimum=min(values) if values else None,
        maximum=max(values) if values else None,
        mean=statistics.fmean(values) if values else None,
        median=statistics.median(values) if values else None,
        stdev=statistics.stdev(values) if len(values) > 1 else None,
    )


def _credit_row(case_id: str, criterion_id: str, results: Sequence[Grading]) -> CreditRow:
    progress = [
        item
        for result in results
        if result.criterion_account
        for item in result.criterion_account.criteria
        if item.criterion_id == criterion_id
    ]
    verdicts = Counter(
        item.verdict
        for result in results
        for item in result.criteria
        if item.criterion_id == criterion_id
    )
    credits = Counter(item.credit for item in progress)
    nudged = sum(item.nudges > 0 for item in progress)
    checked = [item.right_first_time for item in progress if item.right_first_time is not None]
    first_met = sum(verdict == "met" for verdict in checked)
    return CreditRow(
        case_id=case_id,
        criterion_id=criterion_id,
        must=progress[0].must,
        phase=progress[0].phase or None,
        attempts=len(progress),
        met=verdicts["met"],
        unmet=verdicts["unmet"],
        unclear=verdicts["unclear"],
        disputed=verdicts["disputed"],
        unprompted=credits["unprompted"],
        mentioned=credits["mentioned"],
        nudged=credits["nudged"],
        missed=credits["missed"],
        unreached=credits["unreached"],
        nudged_attempts=nudged,
        nudged_rate=_rate(nudged, len(progress)),
        right_first_time_met=first_met,
        first_checked=len(checked),
        right_first_time_met_rate=_rate(first_met, len(checked)),
        regressions=sum(item.regressions for item in progress),
    )


def credit_summary(results: Sequence[Grading], counted: Sequence[Grading]) -> CreditSummary | None:
    if not results:
        return None
    accounted = [item for item in counted if item.criterion_account is not None]
    keys = dict.fromkeys(
        (case_id, progress.criterion_id)
        for result in accounted
        if (case_id := result.graded_case_id or result.case_id) is not None
        and result.criterion_account is not None
        for progress in result.criterion_account.criteria
    )
    return CreditSummary(
        attempts=len(results),
        outcomes=dict(Counter(item.outcome for item in results)),
        outcome_reasons=dict(
            Counter(item.outcome_reason for item in results if item.outcome_reason)
        ),
        pass_rate=_rate(sum(item.outcome == "pass" for item in counted), len(counted)),
        unaided_score=_distribution(
            [
                item.criterion_account.unaided_score
                for item in accounted
                if item.criterion_account and item.criterion_account.unaided_score is not None
            ]
        ),
        nudge_rounds=_distribution(
            [
                float(item.criterion_account.nudge_rounds)
                for item in accounted
                if item.criterion_account
            ]
        ),
        unreached_attempts=sum(
            bool(item.criterion_account.unreached_phases)
            for item in accounted
            if item.criterion_account
        ),
        other_problems=sum(len(item.other_problems) for item in counted),
        criteria=tuple(
            _credit_row(
                case_id,
                criterion_id,
                [item for item in accounted if (item.graded_case_id or item.case_id) == case_id],
            )
            for case_id, criterion_id in keys
        ),
    )
