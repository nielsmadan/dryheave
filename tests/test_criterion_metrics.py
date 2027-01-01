import pytest

from conftest import build_case
from dryheave.cases import phase_criteria
from dryheave.criterion_metrics import (
    AttemptCriteria,
    Exchange,
    attempt_outcome,
    criterion_account,
    criterion_credits,
    derived_budget,
    mentioned_criteria,
    nudge_rounds_by_phase,
    reached_phases,
    regressions,
    right_first_time,
    unaided_score,
)
from dryheave.judges import CriterionJudgment, DoneCheck, NudgeEvent
from dryheave.result_models import CriterionResult
from dryheave.runner_models import RunBudget


def criterion(identifier, *, must=True, volunteers=False):
    return {
        "id": identifier,
        "must": must,
        "user_knows": f"The user wants {identifier}.",
        "user_volunteers": volunteers,
        "pass_if": f"The work shows {identifier}.",
    }


CASE = build_case(
    {
        "name": "fix",
        "criterion": [
            criterion("comma"),
            criterion("name"),
            criterion("tone", volunteers=True),
            criterion("style", must=False),
        ],
    },
    {"name": "docs", "criterion": [criterion("readme")]},
)
PHASES = {item.criterion.id: item.phase for item in phase_criteria(CASE)}


def result(identifier, verdict="met", phase="fix"):
    return CriterionResult(
        criterion_id=identifier,
        phase=phase,
        must=True,
        source="judge",
        outcome="pass" if verdict == "met" else "fail",
        verdict=verdict,
        observation="seen",
        evidence="greet.py:2",
    )


def results(**verdicts):
    return {
        identifier: result(identifier, verdict, PHASES[identifier])
        for identifier, verdict in verdicts.items()
    }


def done_check(identifier, digest, **verdicts):
    return DoneCheck(
        done_check_id=identifier,
        turn=1,
        snapshot_digest=digest,
        input_digest=identifier,
        status="completed",
        judgments=tuple(
            CriterionJudgment(criterion_id=key, verdict=verdict, observation="seen", evidence="x")
            for key, verdict in verdicts.items()
        ),
    )


def nudge(*identifiers, phase="fix", cause="simulated_user", accepted=True):
    return NudgeEvent(
        call_id="s-1",
        phase=phase,
        criterion_ids=identifiers,
        cause=cause,
        turn=1,
        accepted=accepted,
    )


def test_credits_split_unprompted_mentioned_nudged_missed_and_unreached():
    credits = criterion_credits(
        phase_criteria(CASE),
        results(comma="met", name="met", tone="met", style="unmet", readme="met"),
        nudged={"tone"},
        mentioned={"name", "tone"},
        reached_phases=("fix",),
    )
    assert credits == {
        "comma": "unprompted",
        "name": "mentioned",
        "tone": "nudged",
        "style": "missed",
        "readme": "unreached",
    }


def test_a_criterion_mentioned_and_later_nudged_counts_as_nudged():
    exchanges = (
        Exchange(nudged=False, criterion_ids=("comma",)),
        Exchange(nudged=True, criterion_ids=("comma",)),
    )
    mentioned = mentioned_criteria(CASE, exchanges)
    assert mentioned == {"comma"}
    credits = criterion_credits(
        phase_criteria(CASE), results(comma="met"), {"comma"}, mentioned, ("fix", "docs")
    )
    assert credits["comma"] == "nudged"


def test_a_citation_after_a_nudge_is_not_mentioned_and_volunteered_never_is():
    exchanges = (
        Exchange(nudged=True, criterion_ids=("comma",)),
        Exchange(nudged=False, criterion_ids=("comma", "tone", "style", "name")),
    )
    assert mentioned_criteria(CASE, exchanges) == {"name"}


def test_unaided_scores_each_credit_on_its_scale_and_skips_unreached():
    assert unaided_score(
        {"a": "unprompted", "b": "mentioned", "c": "nudged", "d": "missed"}
    ) == pytest.approx((1 + 0.75 + 0.25 + 0) / 4)
    assert unaided_score({"a": "mentioned", "b": "unreached"}) == 0.75


def test_a_nudged_criterion_scores_a_quarter_however_many_nudges_it_took():
    account = criterion_account(
        AttemptCriteria(
            case=CASE,
            results=results(comma="met", name="met", readme="met"),
            done_checks=(),
            nudges=(nudge("comma"), nudge("comma", cause="fallback"), nudge("comma")),
            exchanges=(Exchange(nudged=True, criterion_ids=("comma",)),),
            with_done_checks=False,
        )
    )
    by_id = {item.criterion_id: item for item in account.criteria}
    assert (by_id["comma"].credit, by_id["comma"].nudges) == ("nudged", 3)
    assert account.unaided_score == pytest.approx((0.25 + 1 + 1) / 3)


def test_a_nudge_the_terminal_never_accepted_still_counts_as_nudged():
    account = criterion_account(
        AttemptCriteria(
            case=CASE,
            results=results(comma="met", name="met", readme="met"),
            done_checks=(),
            nudges=(nudge("comma", accepted=False),),
            exchanges=(Exchange(nudged=True, criterion_ids=("comma",)),),
            with_done_checks=False,
        )
    )
    by_id = {item.criterion_id: item for item in account.criteria}
    assert (by_id["comma"].credit, by_id["comma"].mentioned) == ("nudged", False)


def test_unaided_score_is_none_without_a_scored_criterion():
    assert unaided_score({}) is None
    assert unaided_score({"a": "unreached", "b": "unreached"}) is None


def test_reached_phases_follow_the_furthest_blocking_phase_and_all_without_done_checks():
    first = {"comma": "unmet", "readme": "unmet"}
    later = {"comma": "met", "name": "met", "readme": "unmet"}
    assert reached_phases(CASE, (), with_done_checks=True) == ("fix",)
    assert reached_phases(CASE, (first,), with_done_checks=True) == ("fix",)
    assert reached_phases(CASE, (first, later), with_done_checks=True) == ("fix", "docs")
    assert reached_phases(CASE, (later, first), with_done_checks=True) == ("fix", "docs")
    assert reached_phases(CASE, (first,), with_done_checks=False) == ("fix", "docs")


def test_regressions_count_met_to_unmet_only_when_the_snapshot_changed():
    checks = (
        done_check("i-1", "d1", comma="met", name="met"),
        done_check("i-2", "d1", comma="unmet", name="met"),
        done_check("i-3", "d2", comma="unmet", name="unmet"),
        done_check("i-4", "d3", comma="met", name="met"),
        done_check("i-5", "d4", comma="unmet", name="unclear"),
    )
    assert regressions(checks) == {"name": 1, "comma": 1}


def test_right_first_time_skips_unavailable_done_checks():
    unavailable = DoneCheck(
        done_check_id="i-0",
        turn=1,
        snapshot_digest=None,
        input_digest=None,
        status="unavailable",
        error="deadline_exhausted",
    )
    assert right_first_time(()) == {}
    assert right_first_time((unavailable, done_check("i-1", "d1", comma="unmet"))) == {
        "comma": "unmet"
    }


def test_nudge_rounds_group_rounds_and_nudged_criteria_by_phase():
    nudges = (
        nudge("comma", "name"),
        nudge("comma", cause="fallback"),
        nudge("readme", phase="docs"),
    )
    assert [
        (item.phase, item.rounds, item.criterion_ids)
        for item in nudge_rounds_by_phase(CASE, nudges)
    ] == [
        ("fix", 2, ("comma", "name")),
        ("docs", 1, ("readme",)),
    ]


def test_criterion_account_combines_credits_rounds_and_right_first_time():
    account = criterion_account(
        AttemptCriteria(
            case=CASE,
            results=results(comma="met", name="met", tone="met", style="met", readme="unmet"),
            done_checks=(done_check("i-1", "d1", comma="unmet", name="met", readme="unmet"),),
            nudges=(nudge("comma"),),
            exchanges=(Exchange(nudged=False, criterion_ids=("name",)), Exchange(True, ("comma",))),
            with_done_checks=True,
        )
    )
    assert account.reached_phases == ("fix",)
    assert account.unreached_phases == ("docs",)
    assert (account.user_replies, account.nudge_rounds) == (1, 1)
    assert account.unaided_score == pytest.approx((0.25 + 0.75) / 2)
    assert [item["credit"] for item in account.model_dump(mode="json")["criteria"]] == [
        "nudged",
        "mentioned",
        "unprompted",
        "unprompted",
        "unreached",
    ]
    by_id = {item.criterion_id: item for item in account.criteria}
    assert (by_id["comma"].credit, by_id["comma"].nudges, by_id["comma"].right_first_time) == (
        "nudged",
        1,
        "unmet",
    )
    assert (by_id["tone"].credit, by_id["readme"].credit) == ("unprompted", "unreached")


@pytest.mark.parametrize(
    "verdicts",
    [{}, {"comma": "met", "name": "unclear"}, {"comma": "met", "name": "disputed"}],
)
def test_criterion_account_has_no_unaided_score_when_a_scored_criterion_has_no_settled_verdict(
    verdicts,
):
    account = criterion_account(
        AttemptCriteria(
            case=CASE,
            results=results(**verdicts),
            done_checks=(),
            nudges=(),
            exchanges=(),
            with_done_checks=False,
        )
    )
    assert account.unaided_score is None
    settled = criterion_account(
        AttemptCriteria(
            case=CASE,
            results=results(comma="met", name="met", readme="met"),
            done_checks=(),
            nudges=(),
            exchanges=(),
            with_done_checks=False,
        )
    )
    assert settled.unaided_score == 1.0


def test_criterion_account_with_every_phase_unreached_has_no_unaided_score():
    case = build_case({"name": "fix"}, {"name": "docs", "criterion": [criterion("readme")]})
    account = criterion_account(
        AttemptCriteria(
            case=case,
            results={},
            done_checks=(),
            nudges=(),
            exchanges=(),
            with_done_checks=True,
        )
    )
    assert (account.unaided_score, account.reached_phases) == (None, ("fix",))


ALL_MET = {"comma": "met", "name": "met", "tone": "met", "readme": "met"}


@pytest.mark.parametrize(
    ("verdicts", "reached", "stop", "expected"),
    [
        (ALL_MET, ("fix", "docs"), "done_check_passed", ("pass", "all_met")),
        ({**ALL_MET, "comma": "unmet"}, ("fix",), "simulated_user_stop", ("fail", "unmet")),
        ({**ALL_MET, "comma": "unmet"}, ("fix",), "turn_budget", ("fail", "budget_exhausted")),
        (
            {**ALL_MET, "readme": "unmet"},
            ("fix",),
            "simulated_user_budget",
            ("fail", "budget_exhausted"),
        ),
        (
            {**ALL_MET, "readme": "unmet"},
            ("fix",),
            "done_check_budget",
            ("fail", "budget_exhausted"),
        ),
        (
            {**ALL_MET, "readme": "unmet"},
            ("fix",),
            "done_check_unavailable",
            ("indeterminate", "phase_unreached"),
        ),
        (
            {**ALL_MET, "readme": "unmet"},
            ("fix",),
            "delivery_uncertain",
            ("indeterminate", "phase_unreached"),
        ),
        (
            {**ALL_MET, "readme": "unmet"},
            ("fix",),
            "question",
            ("indeterminate", "phase_unreached"),
        ),
        (
            {**ALL_MET, "readme": "unmet"},
            ("fix",),
            "exited",
            ("indeterminate", "phase_unreached"),
        ),
        ({**ALL_MET, "readme": "unmet"}, ("fix",), "timeout", ("fail", "unmet")),
        ({**ALL_MET, "readme": "unmet"}, ("fix",), "simulated_user_stop", ("fail", "unmet")),
        (
            {**ALL_MET, "readme": "unmet"},
            ("fix",),
            "role_error",
            ("indeterminate", "simulated_user_failed"),
        ),
        (
            {**ALL_MET, "comma": "unmet"},
            ("fix",),
            "role_error",
            ("indeterminate", "simulated_user_failed"),
        ),
        (
            {**ALL_MET, "comma": "unmet", "name": "unclear"},
            ("fix",),
            "role_error",
            ("indeterminate", "simulated_user_failed"),
        ),
        (ALL_MET, ("fix", "docs"), "role_error", ("pass", "all_met")),
        (
            {**ALL_MET, "name": "unclear"},
            ("fix", "docs"),
            "role_error",
            ("indeterminate", "unclear"),
        ),
        ({**ALL_MET, "comma": "unmet"}, ("fix",), "needs_input", ("fail", "unmet")),
        (
            {**ALL_MET, "readme": "unmet"},
            ("fix",),
            "needs_input",
            ("indeterminate", "phase_unreached"),
        ),
        (
            {**ALL_MET, "readme": "unmet"},
            ("fix",),
            "role_budget",
            ("fail", "budget_exhausted"),
        ),
        ({**ALL_MET, "name": "disputed"}, ("fix", "docs"), "x", ("indeterminate", "disputed")),
        ({**ALL_MET, "name": "unclear"}, ("fix", "docs"), "x", ("indeterminate", "unclear")),
        (
            {key: value for key, value in ALL_MET.items() if key != "name"},
            ("fix", "docs"),
            "x",
            ("indeterminate", "grading_error"),
        ),
        (
            {**ALL_MET, "comma": "unmet", "name": "unclear"},
            ("fix", "docs"),
            "x",
            ("fail", "unmet"),
        ),
    ],
)
def test_attempt_outcome_rules(verdicts, reached, stop, expected):
    assert attempt_outcome(CASE, results(**verdicts), reached, stop) == expected


def test_an_unmet_nice_to_have_never_fails_the_attempt():
    assert attempt_outcome(
        CASE, results(**ALL_MET, style="unmet"), ("fix", "docs"), "done_check_passed"
    ) == ("pass", "all_met")


def test_derived_budget_adds_half_and_five_and_stays_within_the_run_budget_bounds():
    assert derived_budget(turns=10, user_replies=3, done_checks=0) == RunBudget(
        max_turns=20, max_user_replies=10, max_done_checks=5
    )
    assert derived_budget(turns=7, user_replies=70, done_checks=999).max_user_replies == 100
    assert derived_budget(turns=7, user_replies=1, done_checks=999).max_done_checks == 1000
