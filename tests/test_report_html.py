import re
from datetime import UTC, datetime

import pytest

from dryheave.case_file import Limits
from dryheave.models import CommandSpec, TokenUsage
from dryheave.report_html import DASH, render_report_html
from dryheave.report_models import AttemptReport, ModelSetup, RunReport, RunSetup
from dryheave.reports import group_metrics, with_derived
from dryheave.result_models import (
    CheatCheck,
    CriterionAccount,
    CriterionProgress,
    CriterionResult,
    FeedbackOutcome,
    Grading,
    MetricsResult,
    MetricValue,
    PhaseNudgeRounds,
    RoleMetrics,
)
from dryheave.runner_models import FeedbackEvent
from dryheave.viewer_models import (
    CaseCriterionView,
    CaseFollowUpView,
    CaseMetricsView,
    CaseRubricView,
    CaseView,
    CriterionReasoning,
    JudgeReasoningView,
)

CASE_ID = "a" * 64


def _role(name: str, tokens: TokenUsage) -> RoleMetrics:
    return RoleMetrics(
        role=name,
        records=(),
        known_tokens=tokens,
        known_cost=None,
        currency=None,
        coverage="unknown",
        reasons=("fixture",),
    )


def _grading(**overrides: object) -> Grading:
    tokens = TokenUsage(provenance="fixture")
    cheat_check = CheatCheck(
        input_integrity="verified",
        capture_integrity="verified",
        cleanup="stopped",
        capture_complete=True,
        coverage=(),
    )
    base = Grading(
        run_id="a" * 32,
        bench_id="a" * 64,
        trial_id="trial-1",
        attempt_id="attempt-1",
        capture_id=None,
        case_id=CASE_ID,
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
        roles=(_role("agent", tokens), _role("simulated_user", tokens), _role("judge", tokens)),
    )
    return base.model_copy(update=overrides)


def _attempt(attempt_id: str, result: Grading) -> AttemptReport:
    return AttemptReport(
        attempt_id=attempt_id,
        trial_id=attempt_id,
        variant="base",
        stage="finished",
        grading_id=None,
        result=result,
        raw_evidence="unavailable",
    )


def _case_page(title: str = "Case title") -> CaseView:
    return CaseView(
        case_id=CASE_ID,
        title=title,
        opening_prompt="Do the thing.",
        phases=("fix", "docs"),
        criteria=(
            CaseCriterionView(
                criterion_id="builds",
                phase="fix",
                must=True,
                user_knows="It builds.",
                verifier=CommandSpec(argv=("make", "build")),
            ),
            CaseCriterionView(
                criterion_id="readme",
                phase="docs",
                must=False,
                user_knows="Document it.",
                user_volunteers=True,
                pass_if="README names the flag.",  # noqa: S106
            ),
            CaseCriterionView(
                criterion_id="tidy",
                phase=None,
                must=False,
                pass_if="The diff stays small.",  # noqa: S106
            ),
        ),
        background=("The team uses make.",),
        follow_ups=(
            CaseFollowUpView(
                follow_up_id="fix-follow-up-1", phase="fix", prompt="/review", slash=True
            ),
        ),
        rubrics=(CaseRubricView(criterion_id="code-quality", rubric="Be good.", origin="default"),),
        skip_defaults=(),
        metrics=(
            CaseMetricsView(
                metrics_id="coverage",
                description="Runs the test suite.",
                command=CommandSpec(argv=("make", "test")),
            ),
        ),
        limits=Limits(),
        required_tools=("xcodebuild",),
        repository_id="b" * 64,
        voice_id="c" * 64,
        starting_commit="deadbeef",
        solution_patch=True,
    )


def _criterion(key: str = "right-view", verdict: str = "met") -> CriterionResult:
    return CriterionResult(
        criterion_id=key,
        phase="fix",
        must=True,
        source="judge",
        outcome="pass" if verdict == "met" else "fail",
        verdict=verdict,
        observation="The view shows the right branch.",
        evidence="View.swift:12",
    )


def _account(
    key: str = "right-view", unaided_score: float = 0.75, nudge_rounds: int = 0
) -> CriterionAccount:
    return CriterionAccount(
        unaided_score=unaided_score,
        user_replies=1,
        nudge_rounds=nudge_rounds,
        reached_phases=("fix",),
        nudge_rounds_by_phase=(
            PhaseNudgeRounds(phase="fix", rounds=nudge_rounds, criterion_ids=(key,)),
        ),
        criteria=(
            CriterionProgress(
                criterion_id=key,
                must=True,
                phase="fix",
                credit="mentioned",
                nudges=0,
                mentioned=True,
                right_first_time="unmet",
            ),
        ),
    )


def _build_report(verdict: str = "met") -> RunReport:
    result = _grading(
        criteria=(
            CriterionResult(
                criterion_id="code-quality",
                phase=None,
                must=False,
                source="rubric",
                outcome="pass",
                score=0.8,
            ),
            _criterion(verdict=verdict),
        ),
        other_problems=("The empty state shows no message.",),
        metrics=(
            MetricsResult(
                metrics_id="coverage",
                outcome="completed",
                values=(
                    MetricValue(
                        metric_id="tests_passed", label="Tests passed", value=12, unit="tests"
                    ),
                ),
            ),
        ),
        criterion_account=_account(),
    )
    attempts = (_attempt("attempt-1", result),)
    groups = group_metrics(attempts)
    return with_derived(
        RunReport(
            run_id="a" * 32,
            created_at=datetime(2026, 12, 12, tzinfo=UTC),
            bench_id="a" * 64,
            durable_sequence=1,
            scheduled_trials=1,
            unstarted_trials=(),
            input_error=None,
            attempts=attempts,
            groups=groups,
        )
    )


def test_render_report_html_has_no_script_and_no_external_resource_references() -> None:
    html = render_report_html([(_build_report(), None)], {CASE_ID: _case_page()})
    assert "<script" not in html
    for match in re.finditer(r'(?:src|href)="([^"]*)"', html):
        assert match.group(1).startswith("#") or match.group(1) == ""


def test_render_report_html_shows_backend_derived_credit_and_counting() -> None:
    html = render_report_html([(_build_report(), None)], {CASE_ID: _case_page()})
    criteria = html[html.index("<h2>Credit by criterion</h2>") :]
    assert (
        f"<td>{CASE_ID}</td><td>right-view</td><td>must</td><td>fix</td><td>met 1/1 · "
        "unprompted 0, mentioned 1, nudged 0, missed 0"
    ) in criteria
    assert "right first time met 0.0%" in criteria
    assert "<td>Unaided score</td><td>n=1 · min 0.75" in criteria
    assert "<td>Other problems</td><td>1</td>" in criteria
    assert "<dt>Nudge rounds by phase</dt><dd>fix: 0 rounds (right-view)</dd>" in html
    assert "<li>The empty state shows no message.</li>" in html
    assert "<td>right-view</td><td>met</td><td>mentioned</td><td>0</td><td>not met</td>" in html
    assert "<td>finished</td><td>unknown</td><td>pass</td><td>counted</td>" in html
    assert "cost kinds none · model basis none · currencies unrecorded" in html


def test_case_section_shows_phases_criteria_checks_and_follow_ups() -> None:
    html = render_report_html([(_build_report(), None)], {CASE_ID: _case_page()})
    case = html[html.index("<h2>Case Case title</h2>") :]
    assert "<dt>Phases</dt><dd>fix \u2192 docs</dd>" in case
    assert (
        "<td>builds</td><td>must</td><td>fix</td><td>when asked</td><td>It builds.</td>"
        "<td>verifier: make build</td>"
    ) in case
    assert (
        "<td>readme</td><td>nice-to-have</td><td>docs</td><td>volunteers</td>"
        "<td>Document it.</td><td>README names the flag.</td>"
    ) in case
    assert (
        f"<td>tidy</td><td>nice-to-have</td><td>after the run</td><td>when asked</td>"
        f"<td>{DASH}</td><td>The diff stays small.</td>"
    ) in case
    assert "Background the simulated user may mention: The team uses make." in case
    assert "<td>fix-follow-up-1</td><td>fix</td><td>slash command</td><td>/review</td>" in case
    assert "<td>code-quality</td><td>default</td><td>Be good.</td>" in case


def test_render_report_html_escapes_hostile_values_across_interpolation_paths() -> None:
    hostile = '<img src=x onerror=alert(1)>"hostile"'
    criterion = CriterionResult.model_construct(
        criterion_id=hostile,
        phase=None,
        must=False,
        source="rubric",
        outcome="pass",
        execution=None,
        red_green=None,
        score=0.5,
        evidence_hash=None,
        error=None,
    )
    judged = CriterionResult.model_construct(
        criterion_id=hostile,
        phase="fix",
        must=True,
        source="judge",
        outcome="pass",
        verdict="met",
        observation=hostile,
        evidence="",
        score=None,
        execution=None,
        red_green=None,
        evidence_hash=None,
        error=None,
    )
    metric = MetricsResult(
        metrics_id="coverage",
        outcome="completed",
        values=(MetricValue(metric_id="tests_passed", label=hostile, value=1),),
    )
    result = _grading(criteria=(criterion, judged), metrics=(metric,))
    attempt = AttemptReport.model_construct(
        attempt_id=hostile,
        trial_id=hostile,
        variant=hostile,
        stage="finished",
        grading_id=None,
        capture_id=None,
        quarantine_id=None,
        pairing_id=None,
        result=result,
        current_exclusions=(),
        raw_evidence="unavailable",
        mode=None,
        roles=(),
    )
    attempts = (attempt,)
    report = RunReport(
        run_id="a" * 32,
        created_at=datetime(2026, 12, 12, tzinfo=UTC),
        bench_id="a" * 64,
        durable_sequence=1,
        scheduled_trials=1,
        unstarted_trials=(),
        input_error=None,
        attempts=attempts,
        groups=(),
    )
    base = _case_page(title=hostile)
    case = base.model_copy(
        update={
            "opening_prompt": hostile,
            "criteria": (
                base.criteria[1].model_copy(update={"user_knows": hostile, "pass_if": hostile}),
            ),
            "follow_ups": (
                base.follow_ups[0].model_copy(update={"prompt": hostile, "slash": False}),
            ),
        }
    )
    reasoning_view = JudgeReasoningView.model_construct(
        attempt_id=hostile,
        grading_id=None,
        status="ok",
        reason=None,
        reason_code=None,
        criteria=(CriterionReasoning.model_construct(criterion_id=hostile, rationale=hostile),),
    )
    html = render_report_html(
        [(report, None)], {CASE_ID: case}, reasoning={report.run_id: {hostile: reasoning_view}}
    )
    escaped = "&lt;img src=x onerror=alert(1)&gt;&quot;hostile&quot;"
    assert "<img src=x onerror=alert(1)>" not in html
    assert html.count(escaped) >= 10
    assert f"<td>{escaped}</td><td>{escaped}</td>" in html
    assert f"<td>fix-follow-up-1</td><td>fix</td><td>chat</td><td>{escaped}</td>" in html


def _variant_attempt(attempt_id: str, variant: str) -> AttemptReport:
    result = _grading(
        attempt_id=attempt_id,
        trial_id=attempt_id,
        variant=variant,
        criteria=(
            CriterionResult(
                criterion_id="code-quality", phase=None, must=False, source="rubric", outcome="pass"
            ),
            _criterion(),
        ),
        criterion_account=_account(),
    )
    return AttemptReport(
        attempt_id=attempt_id,
        trial_id=attempt_id,
        variant=variant,
        stage="finished",
        grading_id=None,
        result=result,
        raw_evidence="unavailable",
    )


def test_render_report_html_contains_each_variant_column_and_criterion_row() -> None:
    attempts = (
        _variant_attempt("attempt-1", "base"),
        _variant_attempt("attempt-2", "treatment"),
    )
    report = with_derived(
        RunReport(
            run_id="a" * 32,
            created_at=datetime(2026, 12, 12, tzinfo=UTC),
            bench_id="a" * 64,
            durable_sequence=2,
            scheduled_trials=2,
            unstarted_trials=(),
            input_error=None,
            attempts=attempts,
            groups=group_metrics(attempts),
        )
    )
    html = render_report_html([(report, None)], {CASE_ID: _case_page()})
    results = html[html.index("<h2>Results</h2>") :]
    results_thead = re.search(r"<thead>.*?</thead>", results, flags=re.DOTALL)
    assert results_thead is not None
    assert "base" in results_thead.group(0)
    assert "treatment" in results_thead.group(0)
    assert "<td>right-view</td><td>must</td><td>fix</td>" in html
    assert html.count("met 1/1") >= 2


def test_render_report_html_includes_reasoning_only_when_provided() -> None:
    report = _build_report()
    html_without = render_report_html([(report, None)], {CASE_ID: _case_page()})
    assert "reasoning not included" in html_without
    assert "<td>code-quality</td><td>rubric</td><td>rubric</td>" in html_without
    criterion_row = re.search(r"<tr><td>right-view</td><td>judge</td>.*?</tr>", html_without)
    assert criterion_row is not None
    assert criterion_row.group(0).endswith("<td>The view shows the right branch.</td></tr>")
    assert "the judge decided this because" not in html_without

    reasoning = {
        "attempt-1": JudgeReasoningView(
            attempt_id="attempt-1",
            grading_id="d" * 64,
            status="ok",
            criteria=(
                CriterionReasoning(
                    criterion_id="code-quality", rationale="the judge decided this because of X"
                ),
            ),
        )
    }
    html_with = render_report_html(
        [(report, None)], {CASE_ID: _case_page()}, reasoning={report.run_id: reasoning}
    )
    assert "the judge decided this because of X" in html_with


def test_render_report_html_opens_with_an_agent_summary_of_outcome_and_unaided_score() -> None:
    agent = _role(
        "agent",
        TokenUsage(
            uncached_input=28,
            cache_read=1_485_530,
            cache_write=53_840,
            output=9_191,
            provenance="fixture",
        ),
    ).model_copy(update={"known_cost": 0.906648, "currency": "USD"})
    result = _grading(
        attempt_id="a-4ff975651a324a13893fb9edf14b4bef",
        accepted_turns=2,
        agent_seconds=269.5,
        roles=(
            agent,
            _role("simulated_user", TokenUsage(provenance="x")),
            _role("judge", TokenUsage(provenance="x")),
        ),
        criteria=(_criterion(),),
        criterion_account=_account(nudge_rounds=2),
    )
    attempts = (_attempt("a-4ff975651a324a13893fb9edf14b4bef", result),)
    report = with_derived(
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
    )
    html = render_report_html([(report, None)], {CASE_ID: _case_page()})
    assert html.index("<h2>Summary</h2>") < html.index("<h2>Report</h2>")
    assert '<div class="scroller"><table class="topline">' in html
    assert (
        "<th>Variant / attempt</th><th>Outcome</th><th>Unaided score</th><th>Turns</th>"
        "<th>Right first time</th><th>Nudge rounds</th><th>Follow-ups</th><th>Time</th><th>Tokens</th>"
        "<th>Cost</th>"
    ) in html
    turns = '<td class="number">2</td>'
    resources = (
        '<td class="number">4m 30s</td><td class="number">1.55M</td><td class="number">$0.91</td>'
    )
    assert (
        '<tr class="variant"><td class="label">base · mean of 1</td>'
        '<td class="check pass">1/1</td><td class="number">0.75</td>'
        + turns
        + f'<td>{DASH}</td><td class="number">2.00</td><td>{DASH}</td>'
        + resources
        + "</tr>"
    ) in html
    assert (
        '<tr><td class="attempt" title="a-4ff975651a324a13893fb9edf14b4bef">a-4ff97565</td>'
        '<td class="check pass">✓</td><td class="number">0.75</td>'
        + turns
        + f'<td>{DASH}</td><td class="number">2</td><td>{DASH}</td>'
        + resources
        + "</tr>"
    ) in html


def test_render_report_html_renders_feedback_topline_cells_and_the_per_attempt_card() -> None:
    feedback = FeedbackOutcome(
        follow_ups=2,
        delivered_follow_ups=2,
        done_checks=1,
        nudges=1,
        dialogs_answered=0,
        right_first_time="passed",
        final_done_check="passed",
        completed=True,
        done_check_seconds=5.0,
        events=(
            FeedbackEvent(follow_up_id="fix-follow-up-1", kind="follow_up", outcome="sent", turn=1),
            FeedbackEvent(
                follow_up_id="check",
                kind="done_check",
                outcome="failed",
                turn=1,
                failed_criteria=("greeting",),
                seconds=2.0,
            ),
            FeedbackEvent(follow_up_id="check", kind="done_check", outcome="nudged", turn=1),
            FeedbackEvent(
                follow_up_id="check", kind="done_check", outcome="passed", turn=2, seconds=3.0
            ),
        ),
    )
    result = _grading(
        attempt_id="attempt-feedback",
        accepted_turns=2,
        agent_seconds=20.0,
        feedback=feedback,
        criterion_account=_account(nudge_rounds=1),
    )
    attempts = (_attempt("attempt-feedback", result),)
    report = with_derived(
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
    )
    html = render_report_html([(report, None)], {CASE_ID: _case_page()})
    assert '<td class="check pass">✓</td><td class="number">1</td><td>2/2</td>' in html
    assert '<td class="number">20s</td>' in html
    assert (
        '<td class="check pass">1/1</td><td class="number">1.00</td><td class="check pass">2/2</td>'
    ) in html
    assert "Follow-up, done-check, nudge and dialog events in order." in html
    assert "<dt>Done checks</dt><dd>1</dd>" in html
    assert "<td>greeting</td>" in html
    assert "<td>nudged</td>" in html


def _variant_report(run_id: str, attempt_id: str, variant: str = "sonnet-low") -> RunReport:
    attempts = (_variant_attempt(attempt_id, variant),)
    return with_derived(
        RunReport(
            run_id=run_id,
            created_at=datetime(2026, 12, 12, tzinfo=UTC),
            bench_id="a" * 64,
            durable_sequence=1,
            scheduled_trials=1,
            unstarted_trials=(),
            input_error=None,
            attempts=attempts,
            groups=group_metrics(attempts),
        )
    )


def _configured(model: str | None, effort: str | None = None, identity: str = "x") -> ModelSetup:
    return ModelSetup(
        status="configured", kind="claude", model=model, effort=effort, identity=identity
    )


def _setup(
    run_id: str, variant_model: str, simulated_user: ModelSetup, **fields: object
) -> RunSetup:
    return RunSetup.model_validate(
        {
            "run_id": run_id,
            "case_ids": (CASE_ID,),
            "variants": {"sonnet-low": _configured(variant_model, "low", "p" + run_id)},
            "simulated_user": simulated_user,
            "judge": _configured("claude-opus-5-5", "high", "judge"),
            "done_check_judge": ModelSetup(status="none"),
            **fields,
        }
    )


OLD_RUN, NEW_RUN = "1" * 32, "2" * 32


def test_render_report_html_puts_several_runs_in_one_summary_labelled_by_model() -> None:
    entries = [
        (
            _variant_report(OLD_RUN, "a-old"),
            _setup(
                OLD_RUN,
                "claude-sonnet-4-6",
                _configured("claude-sonnet-4-6", "low", "sim-old"),
                price_versions=("anthropic-2026-10-07",),
            ),
        ),
        (
            _variant_report(NEW_RUN, "a-new"),
            _setup(
                NEW_RUN,
                "claude-sonnet-5-5",
                _configured("claude-sonnet-5-5", "low", "sim-new"),
                price_versions=("anthropic-2026-10-14",),
            ),
        ),
    ]
    html = render_report_html(entries, {CASE_ID: _case_page()})
    summary = html[html.index("<h2>Summary</h2>") : html.index("<h2>Runs</h2>")]
    assert summary.count('<table class="topline">') == 1
    assert "<th>Run</th><th>Variant / attempt</th>" in summary
    assert summary.index('<td class="label">sonnet-low · sonnet-4-6@low · mean of 1</td>') < (
        summary.index('<td class="label">sonnet-low · sonnet-5-5@low · mean of 1</td>')
    )
    assert f'<td class="run" title="{OLD_RUN}">11111111</td>' in summary
    runs = html[html.index("<h2>Runs</h2>") :]
    assert '<td class="differs">sonnet-4-6@low</td>' in runs
    assert '<td class="differs">sonnet-5-5@low</td>' in runs
    assert "<td>opus-5-5@high</td>" in runs
    assert "<td>sonnet-low (sonnet-5-5@low)</td>" in runs
    assert "<td>anthropic-2026-10-14</td>" in runs
    assert "Highlighted settings differ between runs (simulated user)" in runs
    assert f'<h2 class="run">Run {OLD_RUN}</h2>' in html
    assert "<title>dryheave report 11111111, 22222222</title>" in html


def test_render_report_html_says_runs_match_only_when_every_compared_setting_is_known() -> None:
    simulated_user = _configured("claude-sonnet-4-6", "low", "sim")
    same = render_report_html(
        [
            (
                _variant_report(OLD_RUN, "a-old"),
                _setup(OLD_RUN, "claude-sonnet-4-6", simulated_user),
            ),
            (
                _variant_report(NEW_RUN, "a-new"),
                _setup(NEW_RUN, "claude-sonnet-5-5", simulated_user),
            ),
        ],
        {},
    )
    assert "Every run used the same case, simulated user, judge and done-check judge." in same
    assert f"<td>{DASH}</td>" in same

    unavailable = render_report_html(
        [
            (
                _variant_report(OLD_RUN, "a-old"),
                RunSetup(run_id=OLD_RUN, issues=("Bench a: missing",)),
            ),
            (
                _variant_report(NEW_RUN, "a-new"),
                RunSetup(run_id=NEW_RUN, issues=("Bench b: missing",)),
            ),
        ],
        {},
    )
    assert (
        "Could not compare the case, simulated user, judge and done-check judge: some runs&#x27; "
        "frozen settings are unavailable."
    ) in unavailable
    assert "Every run used the same" not in unavailable
    assert f"<li>Run {OLD_RUN}: Bench a: missing</li>" in unavailable


def test_render_report_html_names_roles_without_a_model() -> None:
    scripted = ModelSetup(status="configured", kind="scripted", identity="s")
    setups = [
        _setup(OLD_RUN, "claude-sonnet-4-6", scripted),
        _setup(NEW_RUN, "claude-sonnet-5-5", scripted).model_copy(
            update={"variants": {"sonnet-low": _configured(None, identity="profile")}}
        ),
    ]
    html = render_report_html(
        [
            (_variant_report(OLD_RUN, "a-old"), setups[0]),
            (_variant_report(NEW_RUN, "a-new"), setups[1]),
        ],
        {},
    )
    assert "<td>scripted</td>" in html
    assert "<td>sonnet-low (default model)</td>" in html


def test_render_report_html_escapes_hostile_run_settings() -> None:
    hostile = "<img src=x onerror=alert(1)>"
    setup = _setup(
        NEW_RUN,
        hostile,
        _configured(hostile, hostile),
        price_versions=(hostile,),
        issues=(hostile,),
    )
    html = render_report_html(
        [
            (_variant_report(OLD_RUN, "a-old"), _setup(OLD_RUN, "m", _configured("m"))),
            (_variant_report(NEW_RUN, "a-new"), setup),
        ],
        {},
    )
    assert "<img" not in html
    assert "&lt;img src=x onerror=alert(1)&gt;" in html


def _judged(attempt_id: str, rationale: str) -> JudgeReasoningView:
    return JudgeReasoningView(
        attempt_id=attempt_id,
        grading_id="d" * 64,
        status="ok",
        criteria=(CriterionReasoning(criterion_id="code-quality", rationale=rationale),),
    )


def test_render_report_html_shows_each_runs_own_reasoning_for_a_shared_attempt_id() -> None:
    simulated_user = _configured("m", identity="sim")
    html = render_report_html(
        [
            (_variant_report(OLD_RUN, "a-shared"), _setup(OLD_RUN, "m", simulated_user)),
            (_variant_report(NEW_RUN, "a-shared"), _setup(NEW_RUN, "m", simulated_user)),
        ],
        {},
        reasoning={
            OLD_RUN: {"a-shared": _judged("a-shared", "before the regrade")},
            NEW_RUN: {"a-shared": _judged("a-shared", "after the regrade")},
        },
    )
    old_section = html[html.index(f"Run {OLD_RUN}</h2>") : html.index(f"Run {NEW_RUN}</h2>")]
    new_section = html[html.index(f"Run {NEW_RUN}</h2>") :]
    assert "before the regrade" in old_section
    assert "after the regrade" in new_section


def test_render_report_html_shows_each_case_baseline_row_and_budget() -> None:
    from dryheave.report_models import BaselineVariant
    from dryheave.runner_models import RunBudget

    baseline = _variant_report(OLD_RUN, "a-baseline", variant="baseline")
    case_id = "c" * 64
    report = _variant_report(NEW_RUN, "a-new").model_copy(
        update={
            "budget": RunBudget(),
            "budgets": {case_id: RunBudget(max_turns=11, max_user_replies=8, max_done_checks=8)},
            "baselines": (
                BaselineVariant(
                    case_id=case_id,
                    run_id=OLD_RUN,
                    label="baseline (n=1)",
                    budget=RunBudget(),
                    group=baseline.groups[0],
                ),
            ),
        }
    )
    html = render_report_html([(report, None)], {})
    summary = html[html.index("<h2>Summary</h2>") : html.index("<h2>Report</h2>")]
    assert (
        '<td class="label">baseline (n=1) · baseline for case cccccccc · budget 60 turns, '
        "40 simulated user replies, 20 done checks</td>"
    ) in summary
    assert (
        "<dt>Budget for case cccccccc</dt><dd>11 turns, 8 simulated user replies, "
        "8 done checks</dd>"
    ) in html
    assert (
        f"<dt>Baseline for case cccccccc</dt><dd>baseline (n=1) from run {OLD_RUN}, budget 60 "
        "turns, 40 simulated user replies, 20 done checks</dd>"
    ) in html


def test_render_report_html_says_a_case_without_a_baseline_is_untested() -> None:
    report = _variant_report(NEW_RUN, "a-new").model_copy(update={"skipped_baselines": ("d" * 64,)})
    html = render_report_html([(report, None)], {})
    assert (
        "<dt>Baseline for case dddddddd</dt><dd>No baseline: case untested, default budgets.</dd>"
    ) in html


@pytest.mark.parametrize(
    ("outcome", "reason", "verdict", "mark", "words", "said"),
    [
        ("fail", "unmet", "unmet", "✗", "not met", "fail (not met)"),
        ("indeterminate", "disputed", "disputed", "?", "conflicting", "no verdict (conflicting)"),
    ],
)
def test_render_report_html_says_outcomes_and_verdicts_in_the_report_words(
    outcome: str, reason: str, verdict: str, mark: str, words: str, said: str
) -> None:
    result = _grading(
        outcome=outcome,
        outcome_reason=reason,
        counted=outcome != "indeterminate",
        criteria=(_criterion(verdict=verdict),),
    )
    attempts = (_attempt("attempt-1", result),)
    report = with_derived(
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
    )
    html = render_report_html([(report, None)], {CASE_ID: _case_page()})
    assert f"{mark} {words}</td>" in html
    assert f"<dt>Outcome</dt><dd>{said}</dd>" in html
    assert f"<td>right-view</td><td>judge</td><td>must</td><td>fail</td><td>{words}</td>" in html


def test_render_report_html_shows_agent_usage_only_when_subagents_exist() -> None:
    from dryheave.result_models import AgentPartMetrics

    without = render_report_html([(_build_report(), None)], {CASE_ID: _case_page()})
    assert "Agent usage" not in without

    parts = (
        AgentPartMetrics(
            kind="main",
            agent_id="root",
            models=("root-model",),
            known_tokens=TokenUsage(
                uncached_input=100,
                cache_write=50,
                cache_read=200,
                output=25,
                provenance="fixture",
            ),
            known_cost=0.0019,
            currency="USD",
            coverage="partial",
            record_count=1,
        ),
        AgentPartMetrics(
            kind="subagent",
            agent_id="sub-1",
            parent_id="root",
            name="reviewer",
            agent_type="code-reviewer",
            models=("sub-model",),
            known_tokens=TokenUsage(
                uncached_input=40,
                cache_write=10,
                cache_read=80,
                output=15,
                provenance="fixture",
            ),
            known_cost=0.0002,
            currency="USD",
            coverage="partial",
            record_count=1,
        ),
        AgentPartMetrics(
            kind="subagent",
            agent_id="sub-2",
            parent_id="root",
            name="<unsafe>",
            known_tokens=TokenUsage(
                uncached_input=30,
                cache_write=None,
                cache_read=60,
                output=10,
                provenance="fixture",
            ),
            known_cost=None,
            coverage="partial",
            record_count=1,
        ),
        AgentPartMetrics(
            kind="unassigned",
            known_tokens=TokenUsage(uncached_input=7, output=3, provenance="fixture"),
            known_cost=None,
            coverage="partial",
            record_count=1,
        ),
    )
    tokens = TokenUsage(provenance="fixture")
    agent = _role("agent", tokens).model_copy(update={"parts": parts})
    grading = _grading(roles=(agent, _role("simulated_user", tokens), _role("judge", tokens)))
    attempt = _attempt("attempt-1", grading)
    report = with_derived(
        RunReport(
            run_id="a" * 32,
            created_at=datetime.now(UTC),
            bench_id="a" * 64,
            durable_sequence=1,
            scheduled_trials=1,
            unstarted_trials=(),
            input_error=None,
            attempts=(attempt,),
            groups=group_metrics((attempt,)),
        )
    )
    html = render_report_html([(report, None)], {CASE_ID: _case_page()})
    assert "<h2>Agent usage</h2>" in html
    assert "<th>Part</th><th>ID</th><th>Type</th><th>Name</th>" in html
    assert "<td>subagent</td><td>sub-1</td><td>code-reviewer</td><td>reviewer</td>" in html
    assert "<td>sub-model</td><td>40</td><td>10</td><td>80</td><td>15</td>" in html
    assert "<td>&lt;unsafe&gt;</td>" in html
    assert "<unsafe>" not in html
    assert "<td>unassigned</td>" in html
    assert "<td>30</td><td>unknown</td><td>60</td><td>10</td><td>unknown</td>" in html


def test_render_report_html_shows_stalled_calls_only_when_present() -> None:
    from dryheave.drivers.models import StalledCall

    without = render_report_html([(_build_report(), None)], {CASE_ID: _case_page()})
    assert "Stalled or timed-out commands" not in without

    stalled = (
        StalledCall(
            tool_call_id="c1",
            tool_name="Bash",
            command="pytest -q <unsafe>",
            thread_id="sub-1",
            parent_thread_id="root",
            agent_kind="subagent",
            agent_name="reviewer",
            agent_type="code-reviewer",
            status="finished",
            reported_after_seconds=600.0,
            duration_seconds=725.0,
        ),
        StalledCall(
            tool_call_id="c2",
            tool_name="Bash",
            command="sleep 999",
            thread_id="root",
            agent_kind="main",
            status="open",
            duration_seconds=120.0,
            at_timeout=True,
        ),
    )
    tokens = TokenUsage(provenance="fixture")
    grading = _grading(
        roles=(_role("agent", tokens), _role("simulated_user", tokens), _role("judge", tokens))
    ).model_copy(update={"stalled_calls": stalled})
    attempt = _attempt("attempt-1", grading).model_copy(update={"stalled_calls": stalled})
    report = with_derived(
        RunReport(
            run_id="a" * 32,
            created_at=datetime.now(UTC),
            bench_id="a" * 64,
            durable_sequence=1,
            scheduled_trials=1,
            unstarted_trials=(),
            input_error=None,
            attempts=(attempt,),
            groups=group_metrics((attempt,)),
        )
    )
    html = render_report_html([(report, None)], {CASE_ID: _case_page()})
    assert "<h2>Stalled or timed-out commands</h2>" in html
    assert (
        "<td>subagent</td><td>sub-1</td><td>code-reviewer</td><td>reviewer</td>"
        "<td>finished</td><td>Bash: pytest -q &lt;unsafe&gt;</td>"
        "<td>10m 00s</td><td>12m 05s</td><td>no</td>"
    ) in html
    assert (
        "<td>main</td><td>root</td><td>\u2013</td><td>\u2013</td>"
        "<td>open</td><td>Bash: sleep 999</td>"
        "<td>\u2013</td><td>2m 00s</td><td>yes</td>"
    ) in html
    assert "<unsafe>" not in html
