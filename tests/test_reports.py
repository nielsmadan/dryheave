import json
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import pytest

from conftest import FIRST_SHOT, HOST
from dryheave.bench_models import PriceRate, PriceTable, ScoringConfig
from dryheave.benches import create_bench, load_bench
from dryheave.errors import DryheaveError
from dryheave.grading import grade_run
from dryheave.models import CommandSpec, TokenUsage
from dryheave.report_models import (
    AttemptReport,
    Distribution,
    GroupMetrics,
    ModelSetup,
    PriceBasis,
    RunReport,
)
from dryheave.reports import compare_runs, distribution, group_metrics, report_run, run_setups
from dryheave.result_models import (
    CheatCheck,
    CheckExecution,
    CriterionAccount,
    CriterionProgress,
    CriterionResult,
    Grading,
    MetricsResult,
    MetricValue,
    RoleMetrics,
    UsageCharge,
)
from dryheave.role_models import RoleBudget, RoleRecipe
from dryheave.runner import run_bench
from dryheave.runner_models import RunOptions
from dryheave.serialization import canonical_json, digest


@pytest.mark.integration
def test_partial_judge_spend_across_attempts_uses_one_defensive_snapshot(
    store, benchmark, monkeypatch
):
    from dryheave.journals import RunJournal, RunStore
    from dryheave.role_models import RoleCall
    from dryheave.runner_state import ExecutionJournal

    summary = run_bench(
        store,
        create_bench(store, benchmark.model_copy(update={"repetitions": 4})),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    with RunStore(store.root).open(summary.run_id) as journal:
        execution = ExecutionJournal(journal)
        for index, state in enumerate(execution.attempts.values(), 1):
            execution.evidence(
                state,
                "judge-result",
                RoleCall(call_id="observed", role="judge", status="completed", cost=index / 4),
            )
            execution.evidence(
                state, "judge-intent", RoleCall(call_id="pending", role="judge", status="intent")
            )
    getter = RunJournal.events.fget
    snapshots = []

    def snapshot(journal):
        snapshots.append(journal.metadata.run_id)
        return getter(journal)

    monkeypatch.setattr(RunJournal, "events", property(snapshot))
    report = report_run(store, summary.run_id)
    assert snapshots == [summary.run_id]
    assert [attempt.roles[2].known_cost for attempt in report.attempts] == [0.25, 0.5, 0.75, 1.0]
    assert report.groups[0].known_spend_by_currency == {"UNSPECIFIED": 2.5}
    assert report.groups[0].unknown_cost_records == 4
    assert all(attempt.roles[2].coverage == "partial" for attempt in report.attempts)


@pytest.mark.integration
def test_currencyless_proven_zero_is_neutral_and_pending_spend_is_visible(
    store, graded_benchmark, tmp_path
):
    response = {
        "decision": {"action": "stop", "reason": "The fixture is complete."},
        "usage": {
            "uncached_input": 100,
            "cache_read": 0,
            "cache_write": 0,
            "output": 50,
            "provenance": "synthetic observed usage",
        },
        "observed_model": "fixture-model",
    }
    script = tmp_path / "simulated_user.py"
    script.write_text("print(" + repr(json.dumps(response)) + ")\n")
    recipe = RoleRecipe(
        kind="json-command",
        isolation="trusted-native",
        command=CommandSpec(argv=(sys.executable, str(script))),
    )
    scoring = ScoringConfig(
        prices=PriceTable(
            version="fixture-v1",
            effective_date="2026-09-01",
            currency="USD",
            rates=(
                PriceRate(
                    model="fixture-model",
                    uncached_input=1.0,
                    cache_read=0.0,
                    cache_write=0.0,
                    output=2.0,
                ),
            ),
        )
    )
    summary = run_bench(
        store,
        create_bench(
            store,
            graded_benchmark.model_copy(update={"simulated_user": recipe, "scoring": scoring}),
        ),
        options=FIRST_SHOT,
        host=HOST,
    )
    pending = report_run(store, summary.run_id)
    assert pending.groups[0].known_spend_by_currency == {"USD": 0.0002}
    assert pending.groups[0].costs.mean == 0.0002
    grade_run(store, summary.run_id)
    report = report_run(store, summary.run_id)
    assert report.groups[0].costs.mean == 0.0002
    assert report.groups[0].costs.unknown == 0
    assert report.groups[0].known_spend_by_currency == {"USD": 0.0002}


@pytest.mark.integration
def test_compatible_comparison_retains_partial_attempt_attrition(
    store, graded_benchmark, monkeypatch
):
    from dryheave.fixture_agent import FixtureTerminal

    identifier = create_bench(store, graded_benchmark.model_copy(update={"repetitions": 2}))
    before = run_bench(
        store,
        identifier,
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    grade_run(store, before.run_id)
    cancelled = threading.Event()
    close = FixtureTerminal.close

    def stop_after_first(terminal):
        report = close(terminal)
        cancelled.set()
        return report

    monkeypatch.setattr(FixtureTerminal, "close", stop_after_first)
    after = run_bench(
        store,
        identifier,
        options=RunOptions(mode="offline-fixture"),
        cancelled=cancelled,
        host=HOST,
    )
    assert len(after.unstarted_trials) == 1
    grade_run(store, after.run_id)
    comparison = compare_runs(store, before.run_id, after.run_id)
    assert comparison.paired_count == 1
    assert comparison.after_metrics[0].scheduled_trials == 2
    assert comparison.after_metrics[0].attempts == 1


def test_unstarted_variant_scheduling_remains_visible(store, graded_benchmark):
    cancelled = threading.Event()
    cancelled.set()
    summary = run_bench(
        store,
        create_bench(store, graded_benchmark),
        options=RunOptions(mode="offline-fixture"),
        cancelled=cancelled,
        host=HOST,
    )
    report = report_run(store, summary.run_id)
    assert report.groups[0].scheduled_trials == 1
    assert report.groups[0].attempts == 0
    assert report.groups[0].counted_completion_rate is None


@pytest.mark.integration
def test_latest_ungraded_retry_is_attrition_and_retains_earlier_spend(
    store, graded_benchmark, tmp_path
):
    from dryheave.bundles import export_bundle
    from dryheave.journals import RunStore
    from dryheave.role_models import RoleCall
    from dryheave.runner_state import ExecutionJournal

    summary = run_bench(
        store,
        create_bench(store, graded_benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    with RunStore(store.root).open(summary.run_id) as journal:
        execution = ExecutionJournal(journal)
        state = execution.attempts[summary.attempts[0].attempt_id]
        execution.evidence(
            state,
            "judge-result",
            RoleCall(
                call_id="paid-judge",
                role="judge",
                status="completed",
                cost=0.25,
            ),
        )
    grade_run(store, summary.run_id)
    earlier = export_bundle(store, summary.run_id, tmp_path / "before.tar").roots[0]
    store.set_alias("earlier-report", earlier)
    retry = run_bench(
        store,
        resume=summary.run_id,
        retry=(state.trial_id,),
        host=HOST,
    )
    comparison = compare_runs(store, "earlier-report", summary.run_id)
    assert (comparison.before_input, comparison.after_input) == ("earlier-report", summary.run_id)
    assert (comparison.before_reference, comparison.after_reference) == (earlier, summary.run_id)
    assert comparison.before_sequence < comparison.after_sequence
    assert (comparison.before, comparison.after) == (summary.run_id, summary.run_id)
    assert comparison.paired_count == 0
    assert (comparison.excluded_before, comparison.excluded_after) == (0, 1)
    assert comparison.after_metrics[0].attempts == 2
    assert comparison.after_metrics[0].known_spend_by_currency == {"UNSPECIFIED": 0.25}
    later = export_bundle(store, summary.run_id, tmp_path / "after.tar").roots[0]
    store.set_alias("earlier-report", later, replace=True)
    assert report_run(store, "earlier-report").durable_sequence == comparison.after_sequence
    assert (
        report_run(store, comparison.before_reference).durable_sequence
        == comparison.before_sequence
    )
    assert (
        report_run(store, summary.run_id).attempts[-1].attempt_id == retry.attempts[-1].attempt_id
    )


@pytest.mark.integration
def test_completely_ungraded_matching_run_is_reported_as_attrition(store, graded_benchmark):
    identifier = create_bench(store, graded_benchmark)
    before = run_bench(
        store,
        identifier,
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    grade_run(store, before.run_id)
    after = run_bench(
        store,
        identifier,
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    comparison = compare_runs(store, before.run_id, after.run_id)
    assert comparison.paired_count == 0
    assert (comparison.excluded_before, comparison.excluded_after) == (0, 1)


@pytest.mark.integration
def test_saved_variant_comparison_records_real_failure_improvement_and_selected_spend(
    store, graded_benchmark, tmp_path, monkeypatch
):
    from dryheave.bench_models import VariantSpec
    from dryheave.fixture_agent import FixtureTerminal
    from dryheave.journals import RunStore
    from dryheave.report_models import Comparison
    from dryheave.role_models import RoleCall
    from dryheave.runner_state import ExecutionJournal
    from dryheave.serialization import canonical_json, parse_model

    base_profile = store.resolve(graded_benchmark.variants[0].profile)
    close = FixtureTerminal.close

    def finish_fixture(terminal):
        if terminal.plan.profile_id == base_profile:
            (Path(terminal.plan.cwd) / "greet.py").write_text(
                'def greet(name):\n    return "Hello " + name\n'
            )
        return close(terminal)

    monkeypatch.setattr(FixtureTerminal, "close", finish_fixture)
    draft = graded_benchmark.model_copy(
        update={
            "variants": (
                *graded_benchmark.variants,
                VariantSpec(name="changed", profile=base_profile, model="changed-model"),
            )
        }
    )
    summary = run_bench(
        store,
        create_bench(store, draft),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    variants = {item.trial_id: item.variant for item in report_run(store, summary.run_id).attempts}
    with RunStore(store.root).open(summary.run_id) as journal:
        execution = ExecutionJournal(journal)
        for state in execution.attempts.values():
            execution.evidence(
                state,
                "judge-result",
                RoleCall(
                    call_id=state.attempt_id + "-cost",
                    role="judge",
                    status="completed",
                    cost=0.1 if variants[state.trial_id] == "base" else 0.2,
                ),
            )
    grade_run(store, summary.run_id)
    report = report_run(store, summary.run_id)
    results = {item.variant: item.result for item in report.attempts}
    assert [
        (results[name].outcome, results[name].outcome_reason, results[name].counted)
        for name in ("base", "changed")
    ] == [("fail", "unmet", True), ("pass", "all_met", True)]
    assert [results[name].criteria[0].source for name in ("base", "changed")] == [
        "verifier",
        "verifier",
    ]
    assert {group.variant: group.counted_completion_rate for group in report.groups} == {
        "base": 0.0,
        "changed": 1.0,
    }
    comparison = compare_runs(
        store, summary.run_id, summary.run_id, before_variant="base", after_variant="changed"
    )
    saved = tmp_path / "comparison.json"
    saved.write_bytes(canonical_json(comparison))
    restored = parse_model(saved.read_bytes(), Comparison)
    assert restored.paired_count == 1
    assert (restored.excluded_before, restored.excluded_after) == (0, 0)
    assert restored.pairs[0].verdict_changes == {"punctuation": ("unmet", "met")}
    assert (restored.pairs[0].before_outcome, restored.pairs[0].after_outcome) == (
        "fail",
        "pass",
    )
    assert (restored.before_variant, restored.after_variant) == ("base", "changed")
    assert (restored.before_reference, restored.after_reference) == (summary.run_id, summary.run_id)
    assert (restored.before_sequence, restored.after_sequence) == (report.durable_sequence,) * 2
    assert [group.variant for group in restored.before_metrics] == ["base"]
    assert [group.variant for group in restored.after_metrics] == ["changed"]
    assert restored.before_metrics[0].known_spend_by_currency == {"UNSPECIFIED": pytest.approx(0.1)}
    assert restored.after_metrics[0].known_spend_by_currency == {"UNSPECIFIED": pytest.approx(0.2)}


def _fixture_role(name: str, tokens: TokenUsage) -> RoleMetrics:
    return RoleMetrics(
        role=name,
        records=(),
        known_tokens=tokens,
        known_cost=None,
        currency=None,
        coverage="unknown",
        reasons=("fixture",),
    )


def _fixture_grading(tokens: TokenUsage, case_id: str = "a" * 64) -> Grading:
    cheat_check = CheatCheck(
        input_integrity="verified",
        capture_integrity="verified",
        cleanup="stopped",
        capture_complete=True,
        coverage=(),
    )
    return Grading(
        run_id="a" * 32,
        bench_id="a" * 64,
        trial_id="trial-1",
        attempt_id="attempt-1",
        capture_id=None,
        case_id=case_id,
        profile_id=None,
        simulated_user_id=None,
        scoring_id=None,
        criteria_id=None,
        variant="base",
        mode="offline-fixture",
        created_at=datetime.now(UTC),
        phase="finished",
        cheat_check=cheat_check,
        outcome="pass",
        outcome_reason="all_met",
        counted=True,
        not_counted_reasons=(),
        stop_reason="completed",
        agent_observation="completed",
        roles=(
            _fixture_role("agent", tokens),
            _fixture_role("simulated_user", tokens),
            _fixture_role("judge", tokens),
        ),
    )


def test_group_metrics_reports_total_input_as_sum_of_uncached_cache_read_and_cache_write() -> None:
    tokens = TokenUsage(
        uncached_input=100,
        cache_read=20,
        cache_write=30,
        output=10,
        reasoning=0,
        provenance="fixture",
    )
    attempt = AttemptReport(
        attempt_id="attempt-1",
        trial_id="trial-1",
        variant="base",
        stage="finished",
        grading_id=None,
        result=_fixture_grading(tokens),
        raw_evidence="unavailable",
    )
    groups = group_metrics((attempt,))
    group = groups[0]
    assert group.cache_read_tokens is not None and group.cache_read_tokens.mean == 20
    assert group.cache_write_tokens is not None and group.cache_write_tokens.mean == 30
    assert group.total_input_tokens is not None and group.total_input_tokens.mean == 150


def test_group_metrics_token_distributions_count_an_not_counted_retained_attempt() -> None:
    tokens = TokenUsage(
        uncached_input=100,
        cache_read=20,
        cache_write=30,
        output=10,
        reasoning=0,
        provenance="fixture",
    )
    counted_attempt = AttemptReport(
        attempt_id="attempt-1",
        trial_id="trial-1",
        variant="base",
        stage="finished",
        grading_id=None,
        result=_fixture_grading(tokens),
        raw_evidence="unavailable",
    )
    excluded_result = _fixture_grading(tokens).model_copy(
        update={"counted": False, "not_counted_reasons": ("contaminated",)}
    )
    excluded_attempt = AttemptReport(
        attempt_id="attempt-2",
        trial_id="trial-2",
        variant="base",
        stage="finished",
        grading_id=None,
        result=excluded_result,
        raw_evidence="unavailable",
    )
    group = group_metrics((counted_attempt, excluded_attempt))[0]
    assert group.counted == 1
    assert group.cache_read_tokens is not None
    assert group.cache_read_tokens.count == 2


def test_group_metrics_reports_a_partial_role_known_cost_as_a_lower_bound() -> None:
    tokens = TokenUsage(provenance="fixture")
    priced = RoleMetrics(
        role="agent",
        records=(
            UsageCharge(
                identity="r1",
                usage=None,
                cost=0.5,
                cost_kind="estimated",
                currency="USD",
                raw_evidence_sha256="a" * 64,
                reason="fixture",
            ),
        ),
        known_tokens=tokens,
        known_cost=0.5,
        currency="USD",
        coverage="partial",
        reasons=("fixture",),
    )
    grading = _fixture_grading(tokens).model_copy(
        update={
            "roles": (
                priced,
                _fixture_role("simulated_user", tokens),
                _fixture_role("judge", tokens),
            )
        }
    )
    attempt = AttemptReport(
        attempt_id="attempt-1",
        trial_id="trial-1",
        variant="base",
        stage="finished",
        grading_id=None,
        result=grading,
        raw_evidence="unavailable",
    )
    group = group_metrics((attempt,))[0]
    assert group.cost_by_role["agent"].mean == 0.5


def _criterion_result(key: str, verdict: str = "met", phase: str = "fix") -> CriterionResult:
    return CriterionResult(
        criterion_id=key,
        phase=phase,
        must=True,
        source="judge",
        outcome="pass" if verdict == "met" else "fail",
        verdict=verdict,
        observation="seen",
        evidence="greet.py:2",
    )


def _progress(
    key: str, credit: str = "unprompted", *, nudges: int = 0, first: str | None = None
) -> CriterionProgress:
    return CriterionProgress(
        criterion_id=key,
        must=True,
        phase="fix",
        credit=credit,
        nudges=nudges,
        mentioned=credit == "mentioned",
        right_first_time=first,
    )


def _account(
    *progress: CriterionProgress,
    unaided_score: float | None = 1.0,
    replies: int = 0,
    nudge_rounds: int = 0,
    unreached: tuple[str, ...] = (),
) -> CriterionAccount:
    return CriterionAccount(
        unaided_score=unaided_score,
        user_replies=replies,
        nudge_rounds=nudge_rounds,
        reached_phases=("fix",),
        unreached_phases=unreached,
        criteria=progress,
    )


def _fixture_attempt(attempt_id: str, result: Grading) -> AttemptReport:
    return AttemptReport(
        attempt_id=attempt_id,
        trial_id=attempt_id,
        variant="base",
        stage="finished",
        grading_id=None,
        result=result,
        raw_evidence="unavailable",
    )


def test_group_metrics_summarizes_criterion_pass_counts_and_score_distribution() -> None:
    tokens = TokenUsage(provenance="fixture")
    first = _fixture_grading(tokens).model_copy(
        update={
            "criteria": (
                CriterionResult(
                    criterion_id="code-quality",
                    phase=None,
                    must=False,
                    source="rubric",
                    outcome="pass",
                    score=0.8,
                ),
            )
        }
    )
    second = _fixture_grading(tokens).model_copy(
        update={
            "criteria": (
                CriterionResult(
                    criterion_id="code-quality",
                    phase=None,
                    must=False,
                    source="rubric",
                    outcome="fail",
                    score=0.2,
                ),
            )
        }
    )
    group = group_metrics(
        (_fixture_attempt("attempt-1", first), _fixture_attempt("attempt-2", second))
    )[0]
    assert len(group.criteria) == 1
    summary = group.criteria[0]
    assert (summary.criterion_id, summary.passes, summary.graded) == ("code-quality", 1, 2)
    assert (summary.scores.count, summary.scores.mean) == (2, 0.5)


def test_criterion_pass_rate_counts_a_crashed_verifier_as_a_graded_fail() -> None:
    tokens = TokenUsage(provenance="fixture")

    def attempt(
        attempt_id: str,
        execution: CheckExecution,
        outcome: Literal["pass", "fail", "error"],
        verdict: Literal["met", "unmet"] | None,
    ) -> AttemptReport:
        criterion = CriterionResult(
            criterion_id="punctuation",
            phase="fix",
            must=True,
            source="verifier",
            outcome=outcome,
            verdict=verdict,
            execution=execution,
        )
        result = _fixture_grading(tokens).model_copy(update={"criteria": (criterion,)})
        return _fixture_attempt(attempt_id, result)

    passed = CheckExecution(outcome="pass", returncode=0, process_outcome="exited")
    crashed = CheckExecution(
        outcome="error",
        returncode=1,
        process_outcome="exited",
        error="expected_execution_evidence_missing",
    )
    not_launched = CheckExecution(outcome="error", error="InputError")
    group = group_metrics(
        (
            attempt("attempt-1", passed, "pass", "met"),
            attempt("attempt-2", crashed, "fail", "unmet"),
            attempt("attempt-3", not_launched, "error", None),
        )
    )[0]
    (summary,) = group.criteria
    assert (summary.criterion_id, summary.passes, summary.graded) == ("punctuation", 1, 2)


def test_group_metrics_metric_distribution_ignores_non_numeric_values() -> None:
    tokens = TokenUsage(provenance="fixture")

    def with_metric(value: object) -> Grading:
        return _fixture_grading(tokens).model_copy(
            update={
                "metrics": (
                    MetricsResult(
                        metrics_id="coverage",
                        outcome="completed",
                        values=(
                            MetricValue(
                                metric_id="tests_passed",
                                label="Tests passed",
                                value=value,
                                unit="tests",
                            ),
                        ),
                    ),
                )
            }
        )

    group = group_metrics(
        (
            _fixture_attempt("attempt-1", with_metric(12)),
            _fixture_attempt("attempt-2", with_metric("error")),
        )
    )[0]
    assert len(group.metrics) == 1
    summary = group.metrics[0]
    assert (summary.metric_id, summary.label, summary.unit) == (
        "tests_passed",
        "Tests passed",
        "tests",
    )
    assert (summary.values.count, summary.values.mean) == (1, 12)


def test_group_metrics_user_replies_distribution_counts_unaccounted_attempts_as_unknown() -> None:
    tokens = TokenUsage(provenance="fixture")
    accounted = _fixture_grading(tokens).model_copy(
        update={"criterion_account": _account(replies=2)}
    )
    unaccounted = _fixture_grading(tokens)
    group = group_metrics(
        (_fixture_attempt("attempt-1", accounted), _fixture_attempt("attempt-2", unaccounted))
    )[0]
    assert group.user_replies is not None
    assert (group.user_replies.count, group.user_replies.unknown) == (1, 1)
    assert (group.criteria, group.metrics) == ((), ())


def test_credit_summary_does_not_pool_colliding_criterion_ids_across_different_cases() -> None:
    from dryheave.criterion_metrics import credit_summary

    tokens = TokenUsage(provenance="fixture")
    case_a, case_b = "a" * 64, "b" * 64

    def with_criterion(case_id: str, verdict: str) -> Grading:
        return _fixture_grading(tokens, case_id=case_id).model_copy(
            update={
                "criteria": (_criterion_result("builds", verdict),),
                "criterion_account": _account(
                    _progress("builds", "unprompted" if verdict == "met" else "missed")
                ),
            }
        )

    results = [
        with_criterion(case_a, "met"),
        with_criterion(case_a, "met"),
        with_criterion(case_b, "unmet"),
    ]
    group = credit_summary(results, results)
    assert group is not None
    assert [
        (row.case_id, row.met, row.unmet, row.unprompted, row.attempts) for row in group.criteria
    ] == [
        (case_a, 2, 0, 2, 2),
        (case_b, 0, 1, 0, 1),
    ]


def _graded_items(outcome: str, value: int, graded_case_id: str | None) -> Grading:
    return _fixture_grading(TokenUsage(provenance="fixture")).model_copy(
        update={
            "graded_case_id": graded_case_id,
            "criteria": (
                CriterionResult(
                    criterion_id="quality", phase=None, must=False, source="rubric", outcome=outcome
                ),
            ),
            "metrics": (
                MetricsResult(
                    metrics_id="coverage",
                    outcome="completed",
                    values=(MetricValue(metric_id="tests", label="Tests", value=value),),
                ),
            ),
        }
    )


def test_group_metrics_merges_a_regrade_against_the_reported_case_with_unregraded_attempts() -> (
    None
):
    reported_case = "a" * 64
    group = group_metrics(
        (
            _fixture_attempt("attempt-1", _graded_items("pass", 4, reported_case)),
            _fixture_attempt("attempt-2", _graded_items("fail", 2, None)),
        )
    )[0]
    assert [(item.case_id, item.passes, item.graded) for item in group.criteria] == [
        (reported_case, 1, 2)
    ]
    assert [(item.case_id, item.values.count, item.values.mean) for item in group.metrics] == [
        (reported_case, 2, 3)
    ]


def test_group_metrics_keys_a_regrade_against_a_different_case_under_its_graded_case() -> None:
    original_case, regraded_case = "a" * 64, "c" * 64
    group = group_metrics(
        (
            _fixture_attempt("attempt-1", _graded_items("pass", 4, regraded_case)),
            _fixture_attempt("attempt-2", _graded_items("fail", 2, None)),
        )
    )[0]
    assert sorted((item.case_id, item.passes, item.graded) for item in group.criteria) == [
        (original_case, 0, 1),
        (regraded_case, 1, 1),
    ]
    assert sorted((item.case_id, item.values.mean) for item in group.metrics) == [
        (original_case, 2),
        (regraded_case, 4),
    ]


@pytest.mark.parametrize(
    ("before_graded", "after_graded", "paired"),
    [
        (None, None, 1),
        (None, "a" * 64, 1),
        ("c" * 64, "c" * 64, 1),
        (None, "c" * 64, 0),
        ("c" * 64, "d" * 64, 0),
    ],
)
def test_compare_pairs_attempts_only_when_graded_against_the_same_case(
    store, monkeypatch, before_graded, after_graded, paired
) -> None:
    from dryheave import reports
    from dryheave.report_models import RunReport

    def run(run_id: str, graded_case_id: str | None) -> RunReport:
        result = _graded_items("pass", 4, graded_case_id).model_copy(
            update={"run_id": run_id, "repetition": 1}
        )
        attempt = _fixture_attempt("attempt-1", result).model_copy(update={"pairing_id": "e" * 64})
        return RunReport(
            run_id=run_id,
            created_at=datetime(2026, 12, 12, tzinfo=UTC),
            bench_id="a" * 64,
            compatibility_id="f" * 64,
            durable_sequence=1,
            scheduled_trials=1,
            unstarted_trials=(),
            input_error=None,
            attempts=(attempt,),
            groups=(),
        )

    reports_by_id = {"1" * 32: run("1" * 32, before_graded), "2" * 32: run("2" * 32, after_graded)}
    monkeypatch.setattr(reports, "report_run", lambda _store, run_id, **_: reports_by_id[run_id])
    comparison = compare_runs(store, "1" * 32, "2" * 32)
    assert comparison.paired_count == paired


def test_compare_rejects_incompatible_runs_naming_the_simulated_user(store, monkeypatch) -> None:
    from dryheave import reports
    from dryheave.report_models import RunReport

    def run(run_id: str, compatibility_id: str) -> RunReport:
        return RunReport(
            run_id=run_id,
            created_at=datetime(2026, 12, 12, tzinfo=UTC),
            bench_id="a" * 64,
            compatibility_id=compatibility_id,
            durable_sequence=1,
            scheduled_trials=0,
            unstarted_trials=(),
            input_error=None,
            attempts=(),
            groups=(),
        )

    reports_by_id = {"1" * 32: run("1" * 32, "b" * 64), "2" * 32: run("2" * 32, "c" * 64)}
    monkeypatch.setattr(reports, "report_run", lambda _store, run_id, **_: reports_by_id[run_id])
    with pytest.raises(DryheaveError, match=r"case/criteria/simulated user/scoring"):
        compare_runs(store, "1" * 32, "2" * 32)


def test_report_derives_group_price_basis_criteria_and_counting() -> None:
    from dryheave.report_models import PriceBasis, RunReport
    from dryheave.reports import with_derived

    def charge(kind: str, currency: str | None, version: str | None) -> UsageCharge:
        return UsageCharge(
            identity="charge",
            usage=None,
            model_basis="observed",
            cost=0.1,
            cost_kind=kind,
            currency=currency,
            price_version=version,
            price_date="2026-10-01" if version else None,
            raw_evidence_sha256="f" * 64,
            reason="fixture",
        )

    tokens = TokenUsage(provenance="fixture")

    def graded(
        attempt_id: str, trial_id: str, criteria: tuple[str, ...] | None, **update: object
    ) -> AttemptReport:
        role = _fixture_role("agent", tokens).model_copy(
            update={"records": (charge("estimated", "USD", "v1"), charge("unknown", None, None))}
        )
        result = _fixture_grading(tokens).model_copy(
            update={
                "attempt_id": attempt_id,
                "trial_id": trial_id,
                "roles": (
                    role,
                    _fixture_role("simulated_user", tokens),
                    _fixture_role("judge", tokens),
                ),
                "criteria": tuple(_criterion_result(key) for key in criteria or ()),
                "criterion_account": None
                if criteria is None
                else _account(
                    *(
                        _progress(key, "mentioned" if key == "deadline" else "unprompted")
                        for key in criteria
                    ),
                    unaided_score=0.875 if "deadline" in criteria else 1.0,
                ),
                **update,
            }
        )
        return _fixture_attempt(attempt_id, result).model_copy(update={"trial_id": trial_id})

    attempts = (
        graded("attempt-1", "trial-1", ("budget",), counted=False, not_counted_reasons=("x",)),
        graded("attempt-2", "trial-1", ("budget", "deadline", "other")),
        graded("attempt-3", "trial-2", ("budget",)),
        graded("attempt-4", "trial-3", None),
        graded("attempt-5", "trial-4", None, counted=False, phase="checked"),
        _fixture_attempt("attempt-6", None).model_copy(update={"trial_id": "trial-5"}),
        _fixture_attempt("attempt-7", _fixture_grading(tokens)).model_copy(
            update={"variant": "other", "current_exclusions": ("current_inputs_invalid",)}
        ),
    )
    report = with_derived(
        RunReport(
            run_id="a" * 32,
            created_at=datetime(2026, 12, 12, tzinfo=UTC),
            bench_id="a" * 64,
            durable_sequence=1,
            scheduled_trials=6,
            unstarted_trials=(),
            input_error=None,
            attempts=attempts,
            groups=group_metrics(attempts),
        )
    )
    assert [item.counting for item in report.attempts] == [
        "excluded",
        "counted",
        "counted",
        "counted",
        "ungraded",
        "unchecked",
        "excluded",
    ]
    by_variant = {(group.variant, group.mode): group for group in report.groups}
    base = by_variant[("base", "offline-fixture")]
    assert sorted(by_variant) == [
        ("base", "offline-fixture"),
        ("base", "pending"),
        ("other", "offline-fixture"),
    ]
    assert base.price_basis == PriceBasis(
        kinds=(("estimated", 5), ("unknown", 5)),
        bases=(("observed", 10),),
        currencies=("USD",),
        versions=("v1",),
        dates=("2026-10-01",),
    )
    criteria = base.credit
    assert criteria is not None
    assert (criteria.attempts, criteria.outcomes, criteria.pass_rate) == (3, {"pass": 3}, 1.0)
    assert (criteria.unaided_score.count, criteria.unaided_score.mean) == (2, pytest.approx(0.9375))
    assert [
        (row.criterion_id, row.met, row.unprompted, row.mentioned) for row in criteria.criteria
    ] == [
        ("budget", 2, 2, 0),
        ("deadline", 1, 0, 1),
        ("other", 1, 1, 0),
    ]
    other = by_variant[("other", "offline-fixture")].credit
    assert other is not None
    assert (other.attempts, other.criteria) == (1, ())


def test_group_metrics_metric_distribution_counts_booleans_as_zero_and_one() -> None:
    tokens = TokenUsage(provenance="fixture")

    def with_metric(value: object) -> Grading:
        return _fixture_grading(tokens).model_copy(
            update={
                "metrics": (
                    MetricsResult(
                        metrics_id="coverage",
                        outcome="completed",
                        values=(
                            MetricValue(
                                metric_id="build_succeeded", label="Build succeeded", value=value
                            ),
                        ),
                    ),
                )
            }
        )

    group = group_metrics(
        (
            _fixture_attempt("attempt-1", with_metric(True)),
            _fixture_attempt("attempt-2", with_metric(False)),
        )
    )[0]
    summary = group.metrics[0]
    assert (summary.values.count, summary.values.mean) == (2, 0.5)


def test_group_metrics_metric_distribution_skips_overflowing_and_non_finite_values() -> None:
    tokens = TokenUsage(provenance="fixture")

    def with_metric(value: object) -> Grading:
        return _fixture_grading(tokens).model_copy(
            update={
                "metrics": (
                    MetricsResult(
                        metrics_id="coverage",
                        outcome="completed",
                        values=(MetricValue(metric_id="huge", label="Huge value", value=value),),
                    ),
                )
            }
        )

    group = group_metrics(
        (
            _fixture_attempt("attempt-1", with_metric(12)),
            _fixture_attempt("attempt-2", with_metric(10**400)),
        )
    )[0]
    summary = group.metrics[0]
    assert (summary.values.count, summary.values.unknown, summary.values.mean) == (1, 1, 12)


def test_distribution_guards_stdev_overflow_on_large_finite_floats() -> None:
    result = distribution([1.7e308, -1.7e308, 1.7e308])
    assert result.count == 3
    assert result.stdev is None


def test_group_metrics_restricts_new_summaries_to_the_latest_retained_attempt_per_trial() -> None:
    tokens = TokenUsage(provenance="fixture")

    def with_check(outcome: str, accepted_turns: int) -> Grading:
        verdict = "met" if outcome == "pass" else "unmet"
        return _fixture_grading(tokens).model_copy(
            update={
                "criterion_account": _account(
                    _progress("right-view", "unprompted" if verdict == "met" else "missed"),
                    replies=1,
                ),
                "criteria": (_criterion_result("right-view", verdict),),
                "accepted_turns": accepted_turns,
            }
        )

    first_attempt = AttemptReport(
        attempt_id="attempt-1",
        trial_id="trial-1",
        variant="base",
        stage="finished",
        grading_id=None,
        result=with_check("fail", 5),
        raw_evidence="unavailable",
    )
    retry_attempt = AttemptReport(
        attempt_id="attempt-2",
        trial_id="trial-1",
        variant="base",
        stage="finished",
        grading_id=None,
        result=with_check("pass", 7),
        raw_evidence="unavailable",
    )
    from dryheave.reports import with_derived

    attempts = (first_attempt, retry_attempt)
    group = with_derived(
        RunReport(
            run_id="a" * 32,
            created_at=datetime(2026, 12, 12, tzinfo=UTC),
            bench_id="a" * 64,
            durable_sequence=1,
            scheduled_trials=1,
            unstarted_trials=(),
            input_error=None,
            attempts=attempts,
            groups=group_metrics(attempts),
        )
    ).groups[0]
    assert group.credit is not None
    assert [(row.met, row.unmet, row.attempts) for row in group.credit.criteria] == [(1, 0, 1)]
    assert group.user_replies is not None
    assert group.user_replies.count == 1
    assert group.accepted_turns.count == 2
    assert group.accepted_turns.mean == 6


def _empty_distribution() -> Distribution:
    return Distribution(
        count=0, unknown=0, minimum=None, maximum=None, mean=None, median=None, stdev=None
    )


def test_group_metrics_serializer_drops_empty_criteria_metrics_credit_and_user_replies() -> None:
    group = GroupMetrics(
        variant="base",
        mode="offline-fixture",
        scheduled_trials=None,
        attempts=0,
        completed=0,
        scored=0,
        counted=0,
        cheat_check_excluded=0,
        not_counted_reasons={},
        counted_passes=0,
        counted_completion_rate=None,
        agents_reporting_completion=0,
        durations=_empty_distribution(),
        input_tokens=_empty_distribution(),
        output_tokens=_empty_distribution(),
        accepted_turns=_empty_distribution(),
        known_spend_by_currency={},
        unknown_cost_records=0,
        partial_cost_attempts=0,
        costs=_empty_distribution(),
        criteria=(),
        metrics=(),
        user_replies=None,
    )
    parsed = json.loads(canonical_json(group))
    assert not {"criteria", "metrics", "credit", "user_replies"} & set(parsed)


def test_portable_report_without_optional_group_fields_loads_them_defaulted(store) -> None:
    from dryheave.models import Manifest, ObjectKind

    legacy_group = {
        "variant": "base",
        "mode": "offline-fixture",
        "scheduled_trials": None,
        "attempts": 0,
        "completed": 0,
        "scored": 0,
        "counted": 0,
        "cheat_check_excluded": 0,
        "not_counted_reasons": {},
        "counted_passes": 0,
        "counted_completion_rate": None,
        "agents_reporting_completion": 0,
        "durations": json.loads(canonical_json(_empty_distribution())),
        "input_tokens": json.loads(canonical_json(_empty_distribution())),
        "output_tokens": json.loads(canonical_json(_empty_distribution())),
        "accepted_turns": json.loads(canonical_json(_empty_distribution())),
        "known_spend_by_currency": {},
        "unknown_cost_records": 0,
        "partial_cost_attempts": 0,
        "costs": json.loads(canonical_json(_empty_distribution())),
    }
    legacy_report = {
        "schema_version": 2,
        "kind": "run-report",
        "run_id": "a" * 32,
        "created_at": "2026-12-12T00:00:00Z",
        "bench_id": "a" * 64,
        "compatibility_id": None,
        "durable_sequence": 0,
        "scheduled_trials": None,
        "unstarted_trials": [],
        "input_error": None,
        "attempts": [],
        "groups": [legacy_group],
        "portable": True,
        "omissions": [],
    }
    manifest = Manifest(kind=ObjectKind.PORTABLE_REPORT, payload=legacy_report)
    identifier = store.put_manifest(manifest, files={})
    report = report_run(store, identifier)
    group = report.groups[0]
    assert (group.criteria, group.metrics, group.user_replies, group.credit) == (
        (),
        (),
        None,
        None,
    )
    assert (report.budget, report.baselines, report.bench_name) == (None, (), None)
    assert (group.cache_read_tokens, group.cache_write_tokens, group.total_input_tokens) == (
        None,
        None,
        None,
    )
    assert group.cost_by_role == {}


def _topline_attempt(  # noqa: PLR0913
    attempt_id: str,
    trial_id: str,
    *,
    cost: float,
    seconds: float,
    outcome: str = "pass",
    unaided_score: float | None = None,
    nudge_rounds: int = 0,
) -> AttemptReport:
    tokens = TokenUsage(
        uncached_input=100, cache_read=1000, cache_write=200, output=50, provenance="fixture"
    )
    agent = _fixture_role("agent", tokens).model_copy(
        update={"known_cost": cost, "currency": "USD"}
    )
    judge = _fixture_role("judge", TokenUsage(output=9999, provenance="fixture")).model_copy(
        update={"known_cost": 5.0, "currency": "USD"}
    )
    result = _fixture_grading(TokenUsage(provenance="fixture")).model_copy(
        update={
            "attempt_id": attempt_id,
            "trial_id": trial_id,
            "accepted_turns": 3,
            "agent_seconds": seconds,
            "roles": (agent, _fixture_role("simulated_user", tokens), judge),
            "outcome": outcome,
            "outcome_reason": {"pass": "all_met", "fail": "unmet"}.get(outcome, "unclear"),
            "counted": outcome != "indeterminate",
            "not_counted_reasons": () if outcome != "indeterminate" else ("not_scored",),
            "criterion_account": _account(unaided_score=unaided_score, nudge_rounds=nudge_rounds),
        }
    )
    return _fixture_attempt(attempt_id, result).model_copy(update={"trial_id": trial_id})


def test_report_derives_agent_topline_per_attempt_and_variant_from_latest_attempts() -> None:
    from dryheave.report_models import AttemptTopline, GroupTopline, RunReport
    from dryheave.reports import with_derived

    attempts = (
        _topline_attempt("attempt-1", "trial-1", cost=9.0, seconds=999.0, outcome="indeterminate"),
        _topline_attempt(
            "attempt-2", "trial-1", cost=1.0, seconds=100.0, unaided_score=0.75, nudge_rounds=1
        ),
        _topline_attempt(
            "attempt-3",
            "trial-2",
            cost=2.0,
            seconds=300.0,
            outcome="fail",
            unaided_score=0.25,
            nudge_rounds=3,
        ),
    )
    report = with_derived(
        RunReport(
            run_id="a" * 32,
            created_at=datetime(2026, 12, 12, tzinfo=UTC),
            bench_id="a" * 64,
            durable_sequence=1,
            scheduled_trials=2,
            unstarted_trials=(),
            input_error=None,
            attempts=attempts,
            groups=group_metrics(attempts),
        )
    )
    assert [item.topline.latest for item in report.attempts if item.topline] == [
        False,
        True,
        True,
    ]
    assert report.attempts[1].topline == AttemptTopline(
        latest=True,
        turns=3,
        seconds=100.0,
        tokens=1350,
        cost=1.0,
        currency="USD",
        outcome="pass",
        outcome_reason="all_met",
        unaided_score=0.75,
        nudge_rounds=1,
        counted=True,
    )
    assert report.groups[0].topline == GroupTopline(
        attempts=2,
        turns=3.0,
        seconds=200.0,
        tokens=1350.0,
        cost=1.5,
        currency="USD",
        passes=1,
        graded=2,
        unaided_score=0.5,
        nudge_rounds=2.0,
    )


def test_group_topline_counts_passes_and_unaided_score_over_counted_attempts_only() -> None:
    from dryheave.reports import attempt_topline, group_topline

    counted = _topline_attempt("attempt-a", "trial-a", cost=1.0, seconds=1.0, unaided_score=1.0)
    failed = _topline_attempt(
        "attempt-b", "trial-b", cost=1.0, seconds=1.0, outcome="fail", unaided_score=0.0
    )
    excluded = _topline_attempt(
        "attempt-c", "trial-c", cost=1.0, seconds=1.0, unaided_score=0.5, nudge_rounds=4
    ).model_copy(update={"current_exclusions": ("contamination_suspected",)})
    toplines = [attempt_topline(item, latest=True) for item in (counted, failed, excluded)]
    assert [item.counted for item in toplines] == [True, True, False]
    group = group_topline(toplines)
    assert (group.attempts, group.passes, group.graded) == (3, 1, 2)
    assert (group.unaided_score, group.nudge_rounds) == (0.5, 0.0)


def test_attempt_topline_leaves_tokens_unknown_when_a_category_is_unobserved() -> None:
    from dryheave.reports import attempt_topline

    item = _topline_attempt("attempt-1", "trial-1", cost=1.0, seconds=1.0)
    assert item.result is not None
    partial = item.model_copy(
        update={
            "result": item.result.model_copy(
                update={
                    "roles": (
                        _fixture_role(
                            "agent", TokenUsage(uncached_input=5, output=5, provenance="x")
                        ),
                        *item.result.roles[1:],
                    )
                }
            )
        }
    )
    topline = attempt_topline(partial, latest=True)
    assert (topline.tokens, topline.cost, topline.currency) == (None, None, None)


def _feedback_outcome(**overrides: object):
    from dryheave.result_models import FeedbackOutcome

    base = {
        "follow_ups": 0,
        "delivered_follow_ups": 0,
        "done_checks": 0,
        "nudges": 0,
        "dialogs_answered": 0,
        "right_first_time": "none",
        "final_done_check": "none",
        "done_check_seconds": 0.0,
    }
    base.update(overrides)
    return FeedbackOutcome(**base)


def test_attempt_topline_keeps_agent_seconds_and_carries_feedback_fields() -> None:
    from dryheave.reports import attempt_topline

    item = _topline_attempt("attempt-1", "trial-1", cost=1.0, seconds=100.0)
    assert item.result is not None
    outcome = _feedback_outcome(
        follow_ups=2,
        delivered_follow_ups=2,
        done_checks=1,
        nudges=1,
        right_first_time="passed",
        final_done_check="passed",
        done_check_seconds=15.0,
    )
    with_feedback = item.model_copy(
        update={"result": item.result.model_copy(update={"feedback": outcome})}
    )
    topline = attempt_topline(with_feedback, latest=True)
    assert topline.seconds == 100.0
    assert (topline.right_first_time, topline.follow_ups, topline.follow_ups_delivered) == (
        "passed",
        "2/2",
        2,
    )


def test_group_topline_aggregates_right_first_time_and_feedback_completion() -> None:
    from dryheave.reports import attempt_topline, group_topline

    passed = _feedback_outcome(
        follow_ups=2,
        delivered_follow_ups=2,
        done_checks=1,
        right_first_time="passed",
        final_done_check="passed",
        completed=True,
    )
    failed = _feedback_outcome(
        follow_ups=2,
        delivered_follow_ups=0,
        done_checks=1,
        nudges=2,
        right_first_time="failed",
        final_done_check="failed",
    )
    attempt_a = _topline_attempt("attempt-a", "trial-a", cost=1.0, seconds=10.0)
    attempt_b = _topline_attempt("attempt-b", "trial-b", cost=1.0, seconds=10.0)
    attempt_c = _topline_attempt("attempt-c", "trial-c", cost=1.0, seconds=10.0)
    assert attempt_a.result and attempt_b.result and attempt_c.result
    with_a = attempt_a.model_copy(
        update={"result": attempt_a.result.model_copy(update={"feedback": passed})}
    )
    with_b = attempt_b.model_copy(
        update={"result": attempt_b.result.model_copy(update={"feedback": failed})}
    )
    toplines = [
        attempt_topline(with_a, latest=True),
        attempt_topline(with_b, latest=True),
        attempt_topline(attempt_c, latest=True),
    ]
    group = group_topline(toplines)
    assert group.right_first_time_passes == 1
    assert group.right_first_time_attempts == 2
    assert group.follow_ups_delivered == 2
    assert group.follow_ups_declared == 4


def test_attempt_topline_hides_feedback_fields_without_done_checks() -> None:
    from dryheave.reports import attempt_topline, group_topline

    attempt_a = _topline_attempt("attempt-a", "trial-a", cost=1.0, seconds=10.0)
    topline = attempt_topline(attempt_a, latest=True)
    assert (topline.right_first_time, topline.follow_ups, topline.follow_ups_declared) == (
        None,
        None,
        0,
    )
    group = group_topline([topline])
    assert (
        group.right_first_time_attempts,
        group.follow_ups_declared,
        group.follow_ups_delivered,
    ) == (0, 0, 0)


def test_attempt_topline_counts_done_checks_without_follow_ups() -> None:
    from dryheave.reports import attempt_topline

    nudged_only = _feedback_outcome(
        done_checks=2, nudges=1, right_first_time="failed", final_done_check="passed"
    )
    attempt_a = _topline_attempt("attempt-a", "trial-a", cost=1.0, seconds=10.0)
    assert attempt_a.result is not None
    with_feedback = attempt_a.model_copy(
        update={"result": attempt_a.result.model_copy(update={"feedback": nudged_only})}
    )
    topline = attempt_topline(with_feedback, latest=True)
    assert (topline.right_first_time, topline.follow_ups) == ("failed", "off")


JUDGE = RoleRecipe(
    kind="json-command",
    isolation="trusted-native",
    model="claude-opus-5-5",
    effort="high",
    command=CommandSpec(argv=(sys.executable, "judge.py")),
)


def _bare_report(bench_id: str, run_id: str = "a" * 32, versions=()) -> RunReport:
    return RunReport.model_construct(
        run_id=run_id,
        bench_id=bench_id,
        groups=(GroupMetrics.model_construct(price_basis=PriceBasis(versions=versions)),),
    )


def test_run_setups_read_the_frozen_case_roles_and_variant_profiles(store, benchmark):
    identifier = create_bench(
        store, benchmark.model_copy(update={"scoring": ScoringConfig(judge=JUDGE)})
    )
    bench = load_bench(store, identifier)
    (setup,) = run_setups(store, [_bare_report(identifier, versions=("v1",))])
    assert setup.case_ids == bench.case_ids
    assert setup.variants["base"].status == "configured"
    assert setup.variants["base"].identity == bench.variants[0].profile_id
    assert (setup.simulated_user.kind, setup.simulated_user.identity) == (
        "scripted",
        bench.simulated_user_id,
    )
    judge = ModelSetup(
        status="configured",
        kind="json-command",
        model="claude-opus-5-5",
        effort="high",
        identity=digest(canonical_json(JUDGE)),
    )
    assert (setup.judge, setup.done_check_judge) == (judge, judge)
    assert setup.price_versions == ("v1",)
    assert setup.issues == ()


def test_run_setups_show_no_done_check_judge_when_its_budget_disables_done_checks(store, benchmark):
    disabled = JUDGE.model_copy(update={"budget": RoleBudget(max_calls=0)})
    identifier = create_bench(
        store, benchmark.model_copy(update={"scoring": ScoringConfig(judge=disabled)})
    )
    (setup,) = run_setups(store, [_bare_report(identifier)])
    assert setup.judge.status == "configured"
    assert setup.done_check_judge == ModelSetup(status="none")


def test_run_setups_mark_a_missing_bench_unavailable_with_its_reason(store):
    (setup,) = run_setups(store, [_bare_report("f" * 64)])
    assert setup.case_ids is None
    assert setup.simulated_user.status == "unavailable"
    assert setup.issues[0].startswith("Bench " + "f" * 64)


def test_run_setups_record_an_unloadable_profile_as_an_issue(store, benchmark, monkeypatch):
    identifier = create_bench(store, benchmark)
    profile_id = load_bench(store, identifier).variants[0].profile_id

    def unloadable(_store, _reference):
        raise DryheaveError("profile corrupt")

    monkeypatch.setattr("dryheave.reports.load_profile", unloadable)
    (setup,) = run_setups(store, [_bare_report(identifier)])
    assert setup.variants["base"] == ModelSetup(status="unavailable", identity=profile_id)
    assert setup.issues == (f"Profile {profile_id}: profile corrupt",)


def test_run_setups_load_a_shared_bench_once(store, benchmark, monkeypatch):
    identifier = create_bench(store, benchmark)
    from dryheave import reports

    inspected = []
    original = reports.inspect_bench

    def counting(store_, reference):
        inspected.append(reference)
        return original(store_, reference)

    monkeypatch.setattr(reports, "inspect_bench", counting)
    setups = run_setups(
        store, [_bare_report(identifier, "1" * 32), _bare_report(identifier, "2" * 32)]
    )
    assert inspected == [identifier]
    assert [setup.run_id for setup in setups] == ["1" * 32, "2" * 32]


@pytest.mark.integration
def test_report_joins_each_matching_case_baseline_as_a_row_with_its_budget(store, graded_benchmark):
    from conftest import baseline_run
    from dryheave.runner_models import RunBudget

    case_id = store.resolve(graded_benchmark.cases[0])
    baseline = baseline_run(store, graded_benchmark, case_id)
    bench_id = create_bench(store, graded_benchmark)
    budget = RunBudget(max_turns=8, max_user_replies=8, max_done_checks=5)
    options = RunOptions(
        mode="offline-fixture",
        budget=FIRST_SHOT.budget,
        budgets={case_id: budget},
        baseline_runs={case_id: baseline},
    )
    run = run_bench(store, bench_id, options=options, host=HOST)
    report = report_run(store, run.run_id)
    assert (report.budget, report.budgets) == (FIRST_SHOT.budget, {case_id: budget})
    (row,) = report.baselines
    assert (row.case_id, row.run_id, row.label, row.budget) == (
        case_id,
        baseline,
        "baseline (n=1)",
        FIRST_SHOT.budget,
    )
    assert row.group.counted_passes == 1
    assert (report.skipped_baselines, report.bench_name) == ((), None)

    other = create_bench(
        store,
        graded_benchmark.model_copy(
            update={
                "simulated_user": graded_benchmark.simulated_user.model_copy(
                    update={"budget": RoleBudget(max_calls=5)}
                )
            }
        ),
    )
    mismatched = run_bench(store, other, options=options, host=HOST)
    assert report_run(store, mismatched.run_id).baselines == ()


@pytest.mark.integration
def test_a_bench_file_run_names_its_report_and_notes_each_case_without_a_baseline(
    store, graded_benchmark
):
    case_id = store.resolve(graded_benchmark.cases[0])
    bench_id = create_bench(store, graded_benchmark, bench_file=True)
    run = run_bench(store, bench_id, options=FIRST_SHOT, host=HOST)
    report = report_run(store, run.run_id)
    assert (report.bench_name, report.skipped_baselines) == (graded_benchmark.name, (case_id,))


def _baseline_journal(store, bench_id, options):
    from dryheave.journals import RunStore
    from dryheave.runner_state import ExecutionJournal

    runs = RunStore(store.root)
    run_id = runs.create(bench_id)
    with runs.open(run_id) as journal:
        ExecutionJournal(journal).configure(options)
    return ExecutionJournal(runs.inspect(run_id))


def test_baseline_differences_allow_another_judge_but_not_another_done_check_judge(
    store, benchmark
):
    from dryheave.reports import baseline_differences
    from dryheave.role_choices import JUDGE_BUDGET, RoleChoice, claude_role_recipe

    def judge(model):
        return claude_role_recipe(RoleChoice(model, None), "claude", JUDGE_BUDGET)

    def bench(judge_model, done_check_model):
        scoring = ScoringConfig(
            judge=judge(judge_model),
            done_check_judge=judge(done_check_model) if done_check_model else None,
        )
        return load_bench(
            store, create_bench(store, benchmark.model_copy(update={"scoring": scoring}))
        )

    case_id = store.resolve(benchmark.cases[0])
    baseline = _baseline_journal(
        store,
        create_bench(
            store,
            benchmark.model_copy(
                update={
                    "scoring": ScoringConfig(
                        judge=judge("claude-sonnet-4-6"),
                        done_check_judge=judge("claude-haiku-4-5"),
                    )
                }
            ),
        ),
        RunOptions(follow_ups=True, baseline_of=case_id),
    )
    same = bench("claude-opus-4-5", "claude-haiku-4-5")
    assert baseline_differences(store, baseline, same, case_id, follow_ups=True) == ()
    assert baseline_differences(store, baseline, same, case_id, follow_ups=False) == (
        "follow-up setting",
    )
    assert baseline_differences(
        store, baseline, bench("claude-opus-4-5", None), case_id, follow_ups=True
    ) == ("done-check judge",)
    assert baseline_differences(store, baseline, same, "e" * 64, follow_ups=True) == ("case",)


def test_attempt_report_omits_empty_stalled_calls_and_loads_legacy_bytes() -> None:
    from dryheave.drivers.models import StalledCall

    attempt = _topline_attempt("attempt-1", "trial-1", cost=0.1, seconds=5.0)
    raw = canonical_json(attempt)
    assert b"stalled_calls" not in raw
    reloaded = AttemptReport.model_validate_json(raw)
    assert reloaded.stalled_calls == ()
    assert canonical_json(reloaded) == raw

    stalled = (
        StalledCall(
            tool_call_id="u1",
            tool_name="Bash",
            command="pytest -q",
            thread_id="root",
            agent_kind="main",
            status="open",
            reported_after_seconds=600.0,
            duration_seconds=610.0,
            at_timeout=True,
        ),
    )
    with_stall = attempt.model_copy(update={"stalled_calls": stalled})
    assert AttemptReport.model_validate_json(canonical_json(with_stall)).stalled_calls == stalled
