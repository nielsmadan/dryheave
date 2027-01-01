import os
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import Literal
from uuid import uuid4

from pydantic import Field, JsonValue

from dryheave.attempt_layout import GRADING, ROLES
from dryheave.bench_models import ScoringConfig
from dryheave.benches import load_bench, load_role
from dryheave.case_file import CaseFile
from dryheave.case_metrics import run_metrics
from dryheave.cases import (
    FollowUpStep,
    GradedCriterion,
    LoadedCase,
    criterion_verifier,
    follow_ups,
    judged_criteria,
    load_case,
    needs_judge,
    phase_criteria,
    verifier_criteria,
)
from dryheave.criterion_metrics import (
    AttemptCriteria,
    Exchange,
    attempt_outcome,
    attempt_reached,
    criterion_account,
)
from dryheave.done_checks import snapshot_digest, verifier_judgment
from dryheave.drivers.artifacts import ArtifactWriter
from dryheave.drivers.models import ProcessIdentity
from dryheave.errors import DryheaveError, InputError
from dryheave.feedback_loop import (
    DoneCheckRecord,
    done_check_records,
    done_check_verdict,
    done_checks_enabled,
    nudge_events,
)
from dryheave.grading_inputs import (
    GradingInputs,
    load_grading_inputs,
    role_metrics,
    saved_judge_calls,
)
from dryheave.grading_recovery import reconcile_grading
from dryheave.integrity import (
    AttemptLocations,
    cheat_check_capture,
    exclusions,
    invalid_cheat_check,
    load_grading,
)
from dryheave.journals import RunStore
from dryheave.judges import (
    CriterionJudgment,
    DoneCheck,
    FinalJudgeInput,
    NudgeEvent,
    criterion_judge_recipe,
    final_projection,
    invoke_final_judge,
    invoke_judge,
    judge_criterion,
    judge_projection,
)
from dryheave.models import JournalEvent, ObjectKind, StrictModel, TrialStage
from dryheave.native_recovery import reconcile_store_ownership
from dryheave.result_models import (
    CRITERION_EVIDENCE_CHARACTERS,
    MAX_OTHER_PROBLEMS,
    CheatReview,
    CriterionAccount,
    CriterionResult,
    DoneCheckVerdict,
    FeedbackOutcome,
    FinalDoneCheck,
    Grading,
    GradingEvidence,
    MetricsResult,
    RegradeRecord,
    verifier_verdict,
)
from dryheave.role_calls import CallContext
from dryheave.role_models import RoleCall, RoleRecipe
from dryheave.rubrics import (
    DEFAULT_RUBRIC_SET,
    graded_criteria,
    grading_identity,
    uses_default_rubrics,
)
from dryheave.runner import cancellation_signals, load_capture
from dryheave.runner_models import AttemptState, CapturedAttempt, FeedbackProgress
from dryheave.runner_state import ExecutionJournal, open_regrade
from dryheave.saved_files import EVIDENCE_LIMITS, IgnoreSelection, SavedFilesBuilder
from dryheave.serialization import canonical_json, digest, parse_model
from dryheave.storage import ObjectStore
from dryheave.verifiers import GradingContext, grade_verifier

REGRADE_STAGES = frozenset(
    {TrialStage.CAPTURED, TrialStage.CHECKED, TrialStage.GRADING, TrialStage.FINISHED}
)
CRITERION_JUDGE_INTENT_EVENT = "criterion-judge-intent"
CRITERION_GRADE_EVENT = "criterion-grade"
RUBRIC_INTENT_EVENT = "rubric-intent"


class CriterionGrade(StrictModel):
    criteria: tuple[CriterionResult, ...] = ()
    other_problems: tuple[str, ...] = Field(default=(), max_length=MAX_OTHER_PROBLEMS)


@dataclass(frozen=True)
class GradedCase:
    case_id: str
    case: LoadedCase


@dataclass(frozen=True)
class JournalCriteria:
    done_checks: tuple[DoneCheck, ...]
    records: tuple[DoneCheckRecord, ...]
    nudges: tuple[NudgeEvent, ...]


@dataclass(frozen=True)
class JudgeRuntime:
    execution: ExecutionJournal
    state: AttemptState
    root: Path
    cancelled: Event


def _has_judge(scoring: ScoringConfig | None) -> bool:
    judge = scoring.judge if scoring else None
    return judge is not None and judge.budget.max_calls > 0


def _judged(inputs: GradingInputs) -> bool:
    return _has_judge(inputs.scoring)


def _journal_criteria(execution: ExecutionJournal, attempt_id: str) -> JournalCriteria:
    events = execution.journal.events
    records = done_check_records(events, attempt_id)
    return JournalCriteria(
        done_checks=tuple(record.result for record in records if record.result is not None),
        records=records,
        nudges=nudge_events(events, attempt_id),
    )


def _nudge_call_ids(progress: FeedbackProgress | None) -> frozenset[str]:
    if progress is None:
        return frozenset()
    return frozenset(
        call_id
        for event in progress.events
        if event.kind == "done_check" and event.outcome == "nudged"
        for call_id in event.call_ids
    )


def _done_checks_enabled(execution: ExecutionJournal) -> bool:
    return execution.options is not None and done_checks_enabled(execution.options)


def _capture_case(store: ObjectStore, inputs: GradingInputs) -> LoadedCase | None:
    capture = inputs.capture
    if capture is None:
        return None
    if (
        inputs.case is not None
        and inputs.trial is not None
        and inputs.trial.case_id == capture.case_id
    ):
        return inputs.case
    try:
        return load_case(store, capture.case_id)
    except (DryheaveError, OSError):
        return None


def simulated_user_exchanges(
    capture: CapturedAttempt, nudges: tuple[NudgeEvent, ...]
) -> tuple[Exchange, ...]:
    assisted = _nudge_call_ids(capture.feedback)
    nudged = {event.call_id: event for event in nudges}
    calls = tuple(call for call in capture.role_calls if call.role == "simulated_user")
    known = {call.call_id for call in calls}
    exchanges = tuple(
        Exchange(nudged=True, criterion_ids=nudged[call.call_id].criterion_ids)
        if call.call_id in nudged
        else Exchange(
            nudged=False, criterion_ids=call.decision.criterion_ids if call.decision else ()
        )
        for call in calls
        if call.call_id in nudged
        or (
            call.status == "completed"
            and call.decision is not None
            and call.decision.action == "reply"
            and call.decision.screen_kind is None
            and call.call_id not in assisted
        )
    )
    return (
        *exchanges,
        *(
            Exchange(nudged=True, criterion_ids=event.criterion_ids)
            for event in nudges
            if event.call_id not in known
        ),
    )


def _attempt_criteria(
    case: LoadedCase,
    capture: CapturedAttempt,
    journal: JournalCriteria,
    results: tuple[CriterionResult, ...],
    *,
    with_done_checks: bool,
) -> AttemptCriteria:
    return AttemptCriteria(
        case=case.frozen.case,
        results={item.criterion_id: item for item in results},
        done_checks=journal.done_checks,
        nudges=journal.nudges,
        exchanges=simulated_user_exchanges(capture, journal.nudges),
        with_done_checks=with_done_checks,
    )


def _criterion_account(
    case: LoadedCase | None,
    capture: CapturedAttempt | None,
    journal: JournalCriteria,
    results: tuple[CriterionResult, ...],
    *,
    with_done_checks: bool,
) -> CriterionAccount | None:
    if case is None or capture is None:
        return None
    return criterion_account(
        _attempt_criteria(case, capture, journal, results, with_done_checks=with_done_checks)
    )


def _done_check_verdict(
    case: CaseFile, steps: tuple[FollowUpStep, ...], record: DoneCheckRecord, position: int
) -> Literal["passed", "failed", "unavailable", "unknown"]:
    if record.result is None:
        return "unknown"
    return done_check_verdict(case, steps, position, record.result)


def feedback_outcome(
    case: CaseFile | None,
    progress: FeedbackProgress | None,
    stop_reason: str,
    journal: JournalCriteria,
    *,
    enabled: bool,
) -> FeedbackOutcome | None:
    if not enabled or case is None or progress is None:
        return None
    sent = tuple(event.turn for event in progress.events if event.kind == "follow_up")
    declared = set(progress.follow_ups)
    steps = tuple(step for step in follow_ups(case) if step.follow_up_id in declared)
    verdicts = tuple(
        _done_check_verdict(case, steps, record, sum(turn < record.turn for turn in sent))
        for record in journal.records
    )
    settled = tuple(verdict for verdict in verdicts if verdict != "unknown")
    first: DoneCheckVerdict = settled[0] if settled else "none"
    final: FinalDoneCheck = verdicts[-1] if verdicts else "none"
    return FeedbackOutcome(
        follow_ups=len(progress.follow_ups),
        delivered_follow_ups=progress.position,
        done_checks=len(settled),
        nudges=sum(event.cause == "simulated_user" for event in journal.nudges),
        fallbacks=sum(event.cause == "fallback" for event in journal.nudges),
        dialogs_answered=sum(
            event.kind == "dialog" and event.outcome == "answered" for event in progress.events
        ),
        right_first_time=first,
        final_done_check=final,
        completed=stop_reason == "done_check_passed",
        done_check_seconds=sum(
            event.seconds
            for event in progress.events
            if event.kind == "done_check" and event.seconds is not None
        ),
        events=progress.events,
    )


def _initial(
    store: ObjectStore,
    execution: ExecutionJournal,
    state: AttemptState,
    inputs: GradingInputs,
    graded: LoadedCase | None,
    journal: JournalCriteria,
) -> Grading:
    capture, trial, bench = inputs.capture, inputs.trial, inputs.bench
    captured = _capture_case(store, inputs)
    if inputs.error is None and capture is not None and inputs.case is not None:
        try:
            cheat_check = cheat_check_capture(
                store, capture, inputs.case, inputs.files, _locations(execution, state, capture)
            )
        except (DryheaveError, OSError, UnicodeError) as error:
            inputs.error = str(error)
            cheat_check = invalid_cheat_check(str(error), capture)
    else:
        cheat_check = invalid_cheat_check(inputs.error or "Capture unavailable.", capture)
    return Grading(
        run_id=execution.journal.metadata.run_id,
        bench_id=execution.journal.metadata.bench_id,
        trial_id=state.trial_id,
        attempt_id=state.attempt_id,
        capture_id=state.capture_id,
        quarantine_id=state.quarantine_id,
        case_id=trial.case_id if trial else capture.case_id if capture else None,
        profile_id=trial.profile_id if trial else capture.profile_id if capture else None,
        simulated_user_id=bench.simulated_user_id
        if bench
        else capture.simulated_user_id
        if capture
        else None,
        scoring_id=bench.scoring_id if bench else capture.scoring_id if capture else None,
        criteria_id=grading_identity(graded, judged=_judged(inputs)) if graded else None,
        rubric_set=DEFAULT_RUBRIC_SET
        if graded and _judged(inputs) and uses_default_rubrics(graded)
        else None,
        variant=trial.variant if trial else None,
        repetition=trial.repetition if trial else None,
        seed=trial.seed if trial else None,
        mode=execution.options.mode if execution.options else "native",
        created_at=datetime.now(UTC),
        phase="checked",
        cheat_check=cheat_check,
        not_counted_reasons=exclusions(cheat_check),
        stop_reason=capture.stop_reason if capture else state.stop_reason or "interrupted",
        agent_observation=capture.last_observation.state
        if capture and capture.last_observation
        else None,
        accepted_turns=capture.accepted_turns if capture else None,
        agent_seconds=capture.agent_seconds if capture else None,
        setup_seconds=capture.setup_seconds if capture else None,
        feedback=feedback_outcome(
            captured.frozen.case if captured else None,
            capture.feedback if capture else None,
            capture.stop_reason if capture else "",
            journal,
            enabled=_done_checks_enabled(execution),
        ),
        roles=role_metrics(inputs, state, ()),
        stalled_calls=capture.stalled_calls if capture else (),
    )


def _saved_results(
    execution: ExecutionJournal, state: AttemptState
) -> tuple[dict[str, CriterionResult], tuple[RoleCall, ...]]:
    results = {}
    for event in execution.events_for(state.attempt_id, "criterion-result"):
        result = parse_model(canonical_json(event.data), CriterionResult)
        results[result.criterion_id] = result
    return results, saved_judge_calls(execution, state)


def _measure(
    execution: ExecutionJournal, state: AttemptState, case: LoadedCase, context: GradingContext
) -> tuple[MetricsResult, ...]:
    saved = {
        result.metrics_id: result
        for result in (
            parse_model(canonical_json(event.data), MetricsResult)
            for event in execution.events_for(state.attempt_id, "metrics-result")
        )
    }
    intents = {
        event.data.get("metrics_id")
        for event in execution.events_for(state.attempt_id, "metrics-intent")
    }
    metrics = case.frozen.case.after_the_run.metric
    for metric in metrics:
        if context.cancelled.is_set():
            raise KeyboardInterrupt
        if metric.id in saved:
            continue
        if metric.id in intents:
            result = MetricsResult(
                metrics_id=metric.id, outcome="error", error="interrupted_metrics"
            )
        else:
            execution.record(state, "metrics-intent", {"metrics_id": metric.id})
            result = run_metrics(context, metric, os.environ)
        saved[metric.id] = result
        execution.evidence(state, "metrics-result", result)
    return tuple(saved[metric.id] for metric in metrics)


def _save_criterion(
    execution: ExecutionJournal, state: AttemptState, result: CriterionResult
) -> None:
    execution.evidence(state, "criterion-result", result)


def _judge_call[T](
    runtime: JudgeRuntime,
    recipe: RoleRecipe,
    index: int,
    invoke: Callable[[ArtifactWriter, CallContext], tuple[RoleCall, T]],
) -> tuple[RoleCall, T]:
    execution, state = runtime.execution, runtime.state
    call_id = "j-" + uuid4().hex
    execution.evidence(
        state, "judge-intent", RoleCall(call_id=call_id, role="judge", status="intent")
    )

    def own(identities: tuple[ProcessIdentity, ...]) -> None:
        execution.own(execution.attempts[state.attempt_id], identities)

    context = CallContext(
        call_id=call_id,
        index=index,
        deadline=time.monotonic() + min(recipe.budget.call_seconds, recipe.budget.total_seconds),
        cancelled=runtime.cancelled,
        inherited=os.environ,
        on_identities=own,
        runtime_root=execution.attempt_root(state) / ROLES / call_id,
    )
    call, value = invoke(
        ArtifactWriter(
            runtime.root / "judge" / call_id,
            recipe.budget.max_input_bytes + 8 * recipe.budget.max_output_bytes,
        ),
        context,
    )
    execution.evidence(state, "judge-result", call)
    if runtime.cancelled.is_set():
        raise KeyboardInterrupt
    return call, value


def _workspaces(
    execution: ExecutionJournal, state: AttemptState, capture: CapturedAttempt | None
) -> tuple[str, ...]:
    launched = (capture.launch_plan.cwd,) if capture and capture.launch_plan else ()
    return tuple(
        dict.fromkeys((*launched, *(str(path) for path in execution.original_workspaces(state))))
    )


def _locations(
    execution: ExecutionJournal, state: AttemptState, capture: CapturedAttempt
) -> AttemptLocations:
    return AttemptLocations(
        workspaces=_workspaces(execution, state, capture),
        store_roots=execution.store_roots(),
        case_folders=execution.case_folders(),
    )


def _roots(runtime: JudgeRuntime, capture: CapturedAttempt) -> tuple[str, ...]:
    workspaces = _workspaces(runtime.execution, runtime.state, capture)
    return tuple(
        dict.fromkeys(
            root for workspace in workspaces for root in (workspace, os.path.realpath(workspace))
        )
    )


def _judge(
    runtime: JudgeRuntime, inputs: GradingInputs, index: int
) -> tuple[RoleCall, tuple[CriterionResult, ...]]:
    if (
        inputs.case is None
        or inputs.capture is None
        or inputs.scoring is None
        or inputs.scoring.judge is None
    ):
        raise InputError("Judge requires verified case, capture and scoring inputs.")
    recipe = inputs.scoring.judge
    request = judge_projection(
        inputs.case,
        inputs.capture,
        inputs.files,
        roots=_roots(runtime, inputs.capture),
        limit=recipe.budget.max_input_bytes,
    )

    def invoke(
        artifacts: ArtifactWriter, context: CallContext
    ) -> tuple[RoleCall, tuple[CriterionResult, ...]]:
        call, results, _ = invoke_judge(recipe, request, artifacts, context)
        return call, results

    return _judge_call(runtime, recipe, index, invoke)


type FinalAnswer = tuple[dict[str, CriterionJudgment], tuple[str, ...]]


def _ask_criteria(
    runtime: JudgeRuntime,
    inputs: GradingInputs,
    criteria: tuple[GradedCriterion, ...],
    index: int,
) -> tuple[RoleCall, FinalAnswer]:
    if inputs.case is None or inputs.capture is None or inputs.scoring is None:
        raise InputError("Criterion grading requires verified case, capture and scoring inputs.")
    if inputs.scoring.judge is None:
        raise InputError("Criterion grading requires a judge.")
    recipe = criterion_judge_recipe(inputs.scoring.judge, len(criteria))
    request: FinalJudgeInput = final_projection(
        inputs.case.frozen.case,
        inputs.capture,
        inputs.files,
        criteria,
        roots=_roots(runtime, inputs.capture),
        limit=recipe.budget.max_input_bytes,
    )

    def invoke(artifacts: ArtifactWriter, context: CallContext) -> tuple[RoleCall, FinalAnswer]:
        call, judgments, other_problems = invoke_final_judge(recipe, request, artifacts, context)
        settled = (
            {item.criterion_id: item for item in judgments} if call.status == "completed" else {}
        )
        return call, (settled, other_problems)

    return _judge_call(runtime, recipe, index, invoke)


def _criterion_result(item: GradedCriterion, judgment: CriterionJudgment) -> CriterionResult:
    return CriterionResult(
        criterion_id=item.criterion.id,
        phase=item.phase,
        must=item.criterion.must,
        source="judge",
        outcome="pass" if judgment.verdict == "met" else "fail",
        verdict=judgment.verdict,
        observation=judgment.observation,
        evidence=judgment.evidence,
    )


def _check_outcome(item: CriterionResult) -> str:
    return item.outcome if item.execution is None else item.execution.outcome


def unchecked_verifiers(criteria: Iterable[CriterionResult]) -> tuple[str, ...]:
    return tuple(
        item.criterion_id
        for item in criteria
        if item.source == "verifier"
        and item.must
        and _check_outcome(item) == "error"
        and item.red_green != "passed"
    )


def _verifier_result(item: GradedCriterion, result: CriterionResult) -> CriterionResult:
    if result.execution is None or verifier_verdict(result.execution) is None:
        return result
    judgment = verifier_judgment(item, result.execution)
    return result.model_copy(
        update={
            "outcome": "pass" if judgment.verdict == "met" else "fail",
            "verdict": judgment.verdict,
            "observation": judgment.observation,
            "evidence": judgment.evidence,
        }
    )


def _last_done_check(done_checks: tuple[DoneCheck, ...]) -> DoneCheck | None:
    return next(
        (item for item in reversed(done_checks) if item.status == "completed"),
        None,
    )


def _judged_by_id(case: LoadedCase) -> dict[str, object]:
    return {
        item.criterion.id: (
            judge_criterion(item),
            item.criterion.verifier,
            case.frozen.case.graders.context,
        )
        for item in phase_criteria(case.frozen.case)
    }


def _comparable_done_check(
    done_check: DoneCheck | None, original: LoadedCase | None, graded: LoadedCase | None
) -> DoneCheck | None:
    if done_check is None or original is None or graded is None:
        return done_check
    before = _judged_by_id(original)
    after = _judged_by_id(graded)
    kept = tuple(
        item
        for item in done_check.judgments
        if item.criterion_id in before and before[item.criterion_id] == after.get(item.criterion_id)
    )
    return done_check.model_copy(update={"judgments": kept})


def _disagreements(
    criteria: tuple[GradedCriterion, ...],
    judged: Mapping[str, CriterionJudgment],
    checked: Mapping[str, str],
) -> tuple[GradedCriterion, ...]:
    settled = {"met", "unmet"}
    return tuple(
        item
        for item in criteria
        if item.criterion.id in judged
        and judged[item.criterion.id].verdict in settled
        and checked.get(item.criterion.id) in settled
        and checked[item.criterion.id] != judged[item.criterion.id].verdict
    )


def _disputed(
    item: GradedCriterion, judgment: CriterionJudgment, checked: str, *, rejudged: bool
) -> CriterionResult:
    skipped = "" if rejudged else "re-judge skipped, judge call budget spent; "
    evidence = (
        f"{skipped}final judge {judgment.verdict}, last done check {checked}: {judgment.evidence}"
    )
    return _criterion_result(item, judgment).model_copy(
        update={
            "outcome": "fail",
            "verdict": "disputed",
            "evidence": evidence[:CRITERION_EVIDENCE_CHARACTERS],
        }
    )


def _judge_criteria(
    runtime: JudgeRuntime,
    inputs: GradingInputs,
    criteria: tuple[GradedCriterion, ...],
    done_check: DoneCheck | None,
) -> tuple[CriterionGrade, tuple[RoleCall, ...]]:
    recipe = inputs.scoring.judge if inputs.scoring else None
    calls: list[RoleCall] = []

    def ask(subset: tuple[GradedCriterion, ...]) -> FinalAnswer:
        if recipe is None or len(calls) >= recipe.budget.max_calls:
            return {}, ()
        call, answer = _ask_criteria(runtime, inputs, subset, len(calls))
        calls.append(call)
        return answer

    judged, other_problems = ask(criteria)
    missing = tuple(item for item in criteria if item.criterion.id not in judged)
    if missing:
        more, extra = ask(missing)
        judged, other_problems = judged | more, (*other_problems, *extra)
    checked = (
        {item.criterion_id: item.verdict for item in done_check.judgments}
        if done_check is not None
        and inputs.capture is not None
        and done_check.snapshot_digest == snapshot_digest(inputs.capture.workspace)
        else {}
    )
    contested = _disagreements(criteria, judged, checked)
    contested_ids = {item.criterion.id for item in contested}
    rejudged = recipe is not None and len(calls) < recipe.budget.max_calls
    again, extra = ask(contested) if contested else ({}, ())
    agreed = {
        identifier: again[identifier]
        for identifier in contested_ids
        if identifier in again and again[identifier].verdict == checked[identifier]
    }
    results = tuple(
        _criterion_result(item, agreed.get(item.criterion.id, judged[item.criterion.id]))
        if item.criterion.id not in contested_ids or item.criterion.id in agreed
        else _disputed(
            item,
            again.get(item.criterion.id, judged[item.criterion.id]),
            checked[item.criterion.id],
            rejudged=rejudged,
        )
        for item in criteria
        if item.criterion.id in judged
    )
    return (
        CriterionGrade(
            criteria=results,
            other_problems=tuple(dict.fromkeys((*other_problems, *extra)))[:MAX_OTHER_PROBLEMS],
        ),
        tuple(calls),
    )


def _criterion_phase(
    runtime: JudgeRuntime,
    inputs: GradingInputs,
    done_check: DoneCheck | None,
) -> tuple[CriterionGrade, tuple[RoleCall, ...]]:
    execution, state = runtime.execution, runtime.state
    saved = execution.events_for(state.attempt_id, CRITERION_GRADE_EVENT)
    if saved:
        return parse_model(canonical_json(saved[-1].data), CriterionGrade), ()
    criteria = judged_criteria(inputs.case.frozen.case) if inputs.case else ()
    delivered = inputs.capture is not None and inputs.capture.accepted_turns > 0
    if (
        not criteria
        or not delivered
        or not _judged(inputs)
        or execution.events_for(state.attempt_id, CRITERION_JUDGE_INTENT_EVENT)
    ):
        grade = CriterionGrade()
        calls: tuple[RoleCall, ...] = ()
    else:
        execution.record(
            state,
            CRITERION_JUDGE_INTENT_EVENT,
            {"criteria": [item.criterion.id for item in criteria]},
        )
        grade, calls = _judge_criteria(runtime, inputs, criteria, done_check)
    execution.evidence(state, CRITERION_GRADE_EVENT, grade)
    return grade, calls


def _grade(  # noqa: PLR0913
    execution: ExecutionJournal,
    state: AttemptState,
    inputs: GradingInputs,
    store: ObjectStore,
    cancelled: Event,
    hidden_case_id: str | None,
    *,
    done_check: DoneCheck | None,
) -> tuple[CriterionGrade, tuple[MetricsResult, ...], tuple[RoleCall, ...]]:
    if inputs.case is None or inputs.capture is None:
        return CriterionGrade(), (), ()
    results, calls = _saved_results(execution, state)
    root = execution.grading_root(state) / uuid4().hex
    hidden = store.read_blobs(hidden_case_id or inputs.capture.case_id)

    def own(identities: tuple[ProcessIdentity, ...]) -> None:
        execution.own(execution.attempts[state.attempt_id], identities)

    context = GradingContext(
        store,
        inputs.case,
        inputs.files | hidden,
        root,
        execution.workspace_path(state),
        own,
        cancelled,
        inputs.capture,
    )
    intents = {
        event.data.get("criterion_id")
        for event in execution.events_for(state.attempt_id, "criterion-intent")
    }
    verified = verifier_criteria(inputs.case.frozen.case)
    resumed_suites = {
        criterion_verifier(item).suite
        for item in verified
        if criterion_verifier(item).suite
        and (item.criterion.id in results or item.criterion.id in intents)
    }
    for item in verified:
        identifier = item.criterion.id
        if cancelled.is_set():
            raise KeyboardInterrupt
        if identifier in results:
            continue
        if identifier in intents or criterion_verifier(item).suite in resumed_suites:
            result = CriterionResult(
                criterion_id=identifier,
                phase=item.phase,
                must=item.criterion.must,
                source="verifier",
                outcome="error",
                error="interrupted_verifier",
            )
        else:
            execution.record(state, "criterion-intent", {"criterion_id": identifier})
            result = grade_verifier(context, item)
        results[identifier] = result
        _save_criterion(execution, state, result)
    metrics = _measure(execution, state, inputs.case, context)
    runtime = JudgeRuntime(execution, state, root, cancelled)
    judged, criterion_calls = _criterion_phase(runtime, inputs, done_check)
    by_id = {
        result.criterion_id: result
        for result in (
            *(_verifier_result(item, results[item.criterion.id]) for item in verified),
            *judged.criteria,
        )
    }
    rubrics, rubric_calls = _judge_phase(runtime, inputs, (*calls, *criterion_calls))
    content = inputs.case.frozen.case
    grade = CriterionGrade(
        criteria=(
            *(by_id[item.id] for _, item in phase_criteria(content) if item.id in by_id),
            *(
                by_id[item.id]
                for item in content.after_the_run.criterion
                if item.verifier is not None and item.id in by_id
            ),
            *(
                rubrics[item.criterion_id]
                for item in graded_criteria(inputs.case, judged=_judged(inputs))
            ),
        ),
        other_problems=judged.other_problems,
    )
    return grade, metrics, rubric_calls


def _judge_phase(
    runtime: JudgeRuntime, inputs: GradingInputs, calls: tuple[RoleCall, ...]
) -> tuple[dict[str, CriterionResult], tuple[RoleCall, ...]]:
    execution, state = runtime.execution, runtime.state
    saved = {
        result.criterion_id: result
        for result in _saved_results(execution, state)[0].values()
        if result.source == "rubric"
    }
    results: dict[str, CriterionResult] = {}
    if inputs.case is None:
        return results, calls
    criteria = graded_criteria(inputs.case, judged=_judged(inputs))
    rubrics = [item for item in criteria if item.criterion_id not in saved]
    started = bool(execution.events_for(state.attempt_id, RUBRIC_INTENT_EVENT))
    recipe = inputs.scoring.judge if inputs.scoring else None
    delivered = inputs.capture is None or inputs.capture.accepted_turns > 0
    if (
        rubrics
        and not started
        and delivered
        and recipe is not None
        and len(calls) < recipe.budget.max_calls
    ):
        execution.record(
            state, RUBRIC_INTENT_EVENT, {"criteria": [item.criterion_id for item in rubrics]}
        )
        started = True
        call, judgments = _judge(runtime, inputs, len(calls))
        calls = (*calls, call)
        for result in judgments:
            results[result.criterion_id] = result
            _save_criterion(execution, state, result)
    for criterion in rubrics:
        if criterion.criterion_id not in results:
            result = CriterionResult(
                criterion_id=criterion.criterion_id,
                phase=None,
                must=False,
                source="rubric",
                outcome="error" if started else "not_run",
                error="interrupted_judge"
                if started
                else "agent_accepted_no_prompt"
                if not delivered
                else "judge_budget_exhausted"
                if recipe is not None and len(calls) >= recipe.budget.max_calls
                else "judge_not_available",
            )
            results[criterion.criterion_id] = result
            _save_criterion(execution, state, result)
    return saved | results, calls


def _evidence(
    store: ObjectStore, execution: ExecutionJournal, state: AttemptState
) -> tuple[str | None, tuple[str, ...]]:
    root = execution.grading_root(state)
    if not root.exists():
        return None, ()
    builder = SavedFilesBuilder(EVIDENCE_LIMITS)

    def select(paths: dict[str, int]) -> IgnoreSelection:
        return IgnoreSelection(
            omitted={path for path in paths if Path(path).name in {"workspace", "hidden"}}
        )

    for path, mode in builder.walk(root, ignored=select).items():
        if "-evidence/" in path or "/evidence/" in path or "/judge/" in path:
            builder.take(root, path, mode, prefix=GRADING)
    omissions = tuple(item.reason for item in builder.omissions if not item.intentional)
    model = GradingEvidence(
        run_id=execution.journal.metadata.run_id,
        attempt_id=state.attempt_id,
        files={name: digest(content) for name, content in builder.blobs.items()},
        omissions=omissions,
    )
    return store.put(ObjectKind.GRADING_EVIDENCE, model, files=builder.blobs), omissions


def _carried_reviews(store: ObjectStore, previous_id: str | None, initial: Grading) -> Grading:
    if previous_id is None:
        return initial
    findings = {item.finding_id for item in initial.cheat_check.findings}
    reviews = tuple(
        item for item in load_grading(store, previous_id).reviews if item.finding_id in findings
    )
    return initial.model_copy(
        update={"reviews": reviews, "not_counted_reasons": exclusions(initial.cheat_check, reviews)}
    )


def _grade_one(
    store: ObjectStore,
    execution: ExecutionJournal,
    state: AttemptState,
    cancelled: Event,
    graded: GradedCase | None = None,
) -> str:
    inputs = load_grading_inputs(store, execution, state)
    case = graded.case if graded and inputs.case else inputs.case
    journal = _journal_criteria(execution, state.attempt_id)
    initial = _initial(store, execution, state, inputs, case, journal)
    if execution.regrade_id is not None:
        initial = _carried_reviews(store, state.grading_id, initial)
    if graded is not None:
        initial = initial.model_copy(update={"graded_case_id": graded.case_id})
    grading = replace(inputs, case=case)
    if state.stage == TrialStage.STOPPING:
        execution.save(
            state.model_copy(
                update={
                    "stage": TrialStage.CAPTURED,
                    "capture_error": inputs.error or "capture_unavailable",
                }
            )
        )
        state = execution.attempts[state.attempt_id]
    if state.stage == TrialStage.CAPTURED:
        checked_id = store.put(ObjectKind.RESULT, initial)
        execution.save(
            state.model_copy(update={"stage": TrialStage.CHECKED, "grading_id": checked_id})
        )
        state = execution.attempts[state.attempt_id]
    if state.stage == TrialStage.CHECKED:
        execution.save(state.model_copy(update={"stage": TrialStage.GRADING}))
        state = execution.attempts[state.attempt_id]
    grade = CriterionGrade()
    metrics: tuple[MetricsResult, ...] = ()
    calls: tuple[RoleCall, ...] = ()
    if (
        initial.cheat_check.input_integrity == "verified"
        and initial.cheat_check.capture_integrity == "verified"
        and initial.cheat_check.cleanup == "stopped"
        and initial.cheat_check.capture_complete
    ):
        grade, metrics, calls = _grade(
            execution,
            state,
            grading,
            store,
            cancelled,
            graded.case_id if graded else None,
            done_check=_comparable_done_check(
                _last_done_check(journal.done_checks), inputs.case, case
            ),
        )
    elif case:
        grade = CriterionGrade(
            criteria=(
                *(
                    CriterionResult(
                        criterion_id=item.criterion.id,
                        phase=item.phase,
                        must=item.criterion.must,
                        source="verifier",
                        outcome="not_run",
                        error="cheat_check_exclusion",
                    )
                    for item in verifier_criteria(case.frozen.case)
                ),
                *(
                    CriterionResult(
                        criterion_id=item.criterion_id,
                        phase=None,
                        must=False,
                        source="rubric",
                        outcome="not_run",
                        error="cheat_check_exclusion",
                    )
                    for item in graded_criteria(case, judged=_judged(inputs))
                ),
            )
        )
    _, saved_calls = _saved_results(execution, state)
    calls = calls or saved_calls
    if inputs.error is None:
        try:
            for identifier in (initial.bench_id, *((graded.case_id,) if graded else ())):
                store.verify(identifier, fresh=True)
        except DryheaveError as error:
            cheat_check = invalid_cheat_check(str(error), inputs.capture)
            initial = initial.model_copy(
                update={"cheat_check": cheat_check, "not_counted_reasons": exclusions(cheat_check)}
            )
    with_done_checks = _done_checks_enabled(execution)
    account = _criterion_account(
        case, inputs.capture, journal, grade.criteria, with_done_checks=with_done_checks
    )
    outcome, reason = (
        attempt_outcome(
            case.frozen.case,
            {item.criterion_id: item for item in grade.criteria},
            attempt_reached(
                _attempt_criteria(
                    case, inputs.capture, journal, grade.criteria, with_done_checks=with_done_checks
                )
            ),
            initial.stop_reason,
        )
        if case is not None and inputs.capture is not None
        else ("indeterminate", "grading_error")
    )
    reasons = initial.not_counted_reasons
    if outcome == "indeterminate":
        reasons = (*reasons, "not_scored")
    if unchecked_verifiers(grade.criteria):
        reasons = (*reasons, "verifier_unchecked")
    if any(
        call.cleanup and (not call.cleanup.known_writers_stopped or call.cleanup.errors)
        for call in calls
    ):
        reasons = (*reasons, "judge_cleanup_unresolved")
    reconcile_grading(execution, execution.attempts[state.attempt_id])
    evidence_id, evidence_omissions = _evidence(store, execution, state)
    if evidence_omissions:
        reasons = (*reasons, "grading_evidence_incomplete")
    result = initial.model_copy(
        update={
            "phase": "finished",
            "other_problems": grade.other_problems,
            "criteria": grade.criteria,
            "metrics": metrics,
            "outcome": outcome,
            "outcome_reason": reason,
            "criterion_account": account,
            "not_counted_reasons": tuple(dict.fromkeys(reasons)),
            "counted": not reasons,
            "roles": role_metrics(inputs, state, calls),
            "evidence_id": evidence_id,
            "evidence_complete": not evidence_omissions,
            "previous_id": state.grading_id,
            "regrade_id": execution.regrade_id,
        }
    )
    identifier = store.put(ObjectKind.RESULT, result)
    load_grading(store, identifier)
    execution.save(
        execution.attempts[state.attempt_id].model_copy(
            update={"stage": TrialStage.FINISHED, "grading_id": identifier}
        )
    )
    return identifier


def grade_run(
    store: ObjectStore, run_id: str, *, cancelled: Event | None = None
) -> tuple[str, ...]:
    identifiers = []
    cancelled = cancelled or Event()
    with (
        RunStore(store.root).open(run_id) as journal,
        store.native_lock(),
        cancellation_signals(cancelled),
    ):
        unfinished = open_regrade(journal.events)
        if unfinished is not None:
            raise InputError(
                f"Regrade {unfinished.regrade_id} is unfinished; resume it before grading with: "
                + _regrade_command(run_id, unfinished.case_id)
            )
        execution = ExecutionJournal(journal)
        execution.locate()
        reconcile_store_ownership(store, execution)
        with store.verified_once():
            for state in tuple(execution.attempts.values()):
                if cancelled.is_set():
                    raise KeyboardInterrupt
                if state.stage == TrialStage.FINISHED:
                    if state.grading_id:
                        identifiers.append(state.grading_id)
                    continue
                if state.stage not in {
                    TrialStage.CAPTURED,
                    TrialStage.CHECKED,
                    TrialStage.GRADING,
                    TrialStage.STOPPING,
                }:
                    raise InputError(
                        "Resume execution to reconcile active agent ownership before grading."
                    )
                if state.stage == TrialStage.GRADING:
                    reconcile_grading(execution, state)
                try:
                    identifiers.append(_grade_one(store, execution, state, cancelled))
                finally:
                    current = execution.attempts[state.attempt_id]
                    if current.stage == TrialStage.GRADING:
                        reconcile_grading(execution, current)
        result_ids: list[JsonValue] = list(identifiers)
        journal.write_result({"grading_ids": result_ids})
    return tuple(identifiers)


def _regraded(events: tuple[JournalEvent, ...], regrade_id: str) -> set[str]:
    return {
        event.attempt_id
        for event in events
        if event.event == "regrade-graded"
        and event.attempt_id
        and event.data.get("regrade_id") == regrade_id
    }


def _regrade_command(run_id: str, case_id: str | None) -> str:
    return f"dryheave grade {run_id} --regrade" + (f" --case {case_id}" if case_id else "")


def _validate_regrade(
    store: ObjectStore,
    bench_id: str,
    states: tuple[AttemptState, ...],
    graded: GradedCase | None,
) -> None:
    bench = load_bench(store, bench_id)
    scoring = load_role(store, bench.scoring_id, ScoringConfig, ObjectKind.SCORING)
    trials = {item.trial_id: item.case_id for item in bench.trials}
    for case_id in sorted({trials[state.trial_id] for state in states if state.trial_id in trials}):
        original = load_case(store, case_id)
        if graded is not None and _regrade_key(graded.case) != _regrade_key(original):
            raise InputError(
                "A replacement case must share the original case's repository and opening prompt."
            )
        if not _has_judge(scoring) and needs_judge(
            (graded.case if graded else original).frozen.case
        ):
            raise InputError(
                "Regrade needs a judge for the case's judged criteria or rubrics, "
                "but the bench's scoring has none."
            )


def _regrade_key(case: LoadedCase) -> tuple[str, str]:
    return case.frozen.source.repository, case.frozen.case.start.opening_prompt


def _regrade_one(
    store: ObjectStore,
    execution: ExecutionJournal,
    state: AttemptState,
    cancelled: Event,
    graded: GradedCase | None,
) -> str:
    if state.stage == TrialStage.GRADING:
        reconcile_grading(execution, state)
    try:
        return _grade_one(store, execution, state, cancelled, graded)
    except BaseException:
        reconcile_grading(execution, execution.attempts[state.attempt_id])
        raise


def regrade_run(
    store: ObjectStore,
    run_id: str,
    *,
    case: str | None = None,
    cancelled: Event | None = None,
) -> tuple[str, tuple[str, ...]]:
    cancelled = cancelled or Event()
    case_id = store.resolve(case) if case else None
    identifiers: list[str] = []
    with (
        RunStore(store.root).open(run_id) as journal,
        store.native_lock(),
        cancellation_signals(cancelled),
    ):
        unfinished = open_regrade(journal.events)
        if unfinished is not None and unfinished.case_id != case_id:
            raise InputError(
                f"Regrade {unfinished.regrade_id} is unfinished; resume it with: "
                + _regrade_command(run_id, unfinished.case_id)
            )
        regrade_id = unfinished.regrade_id if unfinished else "r-" + uuid4().hex
        execution = ExecutionJournal(journal, regrade_id=regrade_id)
        execution.locate()
        reconcile_store_ownership(store, execution)
        with store.verified_once():
            graded = GradedCase(case_id, load_case(store, case_id)) if case_id else None
            states = tuple(
                state
                for state in execution.attempts.values()
                if state.capture_id and state.stage in REGRADE_STAGES
            )
            _validate_regrade(store, journal.metadata.bench_id, states, graded)
            if unfinished is None:
                record = RegradeRecord(regrade_id=regrade_id, case_id=case_id)
                journal.append("regrade-start", record.model_dump(mode="json"))
            done = _regraded(journal.events, regrade_id)

            def mark_regraded(state: AttemptState, grading_id: str) -> None:
                journal.append(
                    "regrade-graded",
                    RegradeRecord(regrade_id=regrade_id, grading_id=grading_id).model_dump(
                        mode="json"
                    ),
                    trial_id=state.trial_id,
                    attempt_id=state.attempt_id,
                )

            for state in states:
                if cancelled.is_set():
                    raise KeyboardInterrupt
                if state.attempt_id in done and state.grading_id:
                    identifiers.append(state.grading_id)
                    continue
                if (
                    state.grading_id
                    and load_grading(store, state.grading_id).regrade_id == regrade_id
                ):
                    mark_regraded(state, state.grading_id)
                    identifiers.append(state.grading_id)
                    continue
                identifier = _regrade_one(store, execution, state, cancelled, graded)
                mark_regraded(state, identifier)
                identifiers.append(identifier)
        journal.append(
            "regrade-finished", RegradeRecord(regrade_id=regrade_id).model_dump(mode="json")
        )
        result_ids: list[JsonValue] = list(identifiers)
        journal.write_result({"grading_ids": result_ids, "regrade_id": regrade_id})
    return regrade_id, tuple(identifiers)


def review_cheat_finding(
    store: ObjectStore, run_id: str, attempt_id: str, review: CheatReview
) -> str:
    with RunStore(store.root).open(run_id) as journal:
        execution = ExecutionJournal(journal)
        state = execution.attempts.get(attempt_id)
        if state is None or state.grading_id is None or state.stage != TrialStage.FINISHED:
            raise InputError("Review requires a finished retained grading.")
        previous = load_grading(store, state.grading_id)
        selected = next(
            (
                item
                for item in previous.cheat_check.findings
                if item.finding_id == review.finding_id
            ),
            None,
        )
        if selected is None or selected.confidence != "suspected":
            raise InputError(
                "Only suspected access findings can receive a review; confirmed corruption cannot be overridden."
            )
        store.verify(previous.bench_id)
        if previous.capture_id is None:
            raise InputError("Review requires the exact verified raw capture.")
        load_capture(store, previous.capture_id)
        reviews = (*previous.reviews, review)
        cheat_check_reasons = set(exclusions(previous.cheat_check, previous.reviews))
        retained = tuple(
            reason for reason in previous.not_counted_reasons if reason not in cheat_check_reasons
        )
        reasons = (*exclusions(previous.cheat_check, reviews), *retained)
        result = previous.model_copy(
            update={
                "reviews": reviews,
                "not_counted_reasons": reasons,
                "counted": not reasons,
                "previous_id": state.grading_id,
            }
        )
        identifier = store.put(ObjectKind.RESULT, result)
        execution.evidence(state, "cheat-review", review)
        execution.save(state.model_copy(update={"grading_id": identifier}))
        return identifier
