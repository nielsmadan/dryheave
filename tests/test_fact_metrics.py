import pytest

from conftest import build_case
from dryheave.cases import phase_criteria
from dryheave.fact_metrics import (
    AttemptFacts,
    Exchange,
    attempt_outcome,
    corrections,
    criterion_credits,
    derived_budget,
    fact_account,
    mentioned_criteria,
    reached_phases,
    regressions,
    right_first_time,
    unaided_score,
)
from dryheave.judges import FactInspection, FactJudgment, NudgeEvent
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


def inspection(identifier, digest, **verdicts):
    return FactInspection(
        inspection_id=identifier,
        turn=1,
        snapshot_digest=digest,
        input_digest=identifier,
        status="completed",
        judgments=tuple(
            FactJudgment(criterion_id=key, verdict=verdict, observation="seen", evidence="x")
            for key, verdict in verdicts.items()
        ),
    )


def nudge(*identifiers, phase="fix", cause="fix_request", accepted=True):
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
    account = fact_account(
        AttemptFacts(
            case=CASE,
            results=results(comma="met", name="met", readme="met"),
            inspections=(),
            nudges=(nudge("comma"), nudge("comma", cause="fallback"), nudge("comma")),
            exchanges=(Exchange(nudged=True, criterion_ids=("comma",)),),
            workflow=False,
        )
    )
    by_id = {item.criterion_id: item for item in account.facts}
    assert (by_id["comma"].credit, by_id["comma"].raised) == ("nudged", 3)
    assert account.unaided_score == pytest.approx((0.25 + 1 + 1) / 3)


def test_a_nudge_the_terminal_never_accepted_still_counts_as_nudged():
    account = fact_account(
        AttemptFacts(
            case=CASE,
            results=results(comma="met", name="met", readme="met"),
            inspections=(),
            nudges=(nudge("comma", accepted=False),),
            exchanges=(Exchange(nudged=True, criterion_ids=("comma",)),),
            workflow=False,
        )
    )
    by_id = {item.criterion_id: item for item in account.facts}
    assert (by_id["comma"].credit, by_id["comma"].mentioned) == ("nudged", False)


def test_unaided_score_is_none_without_a_scored_fact():
    assert unaided_score({}) is None
    assert unaided_score({"a": "unreached", "b": "unreached"}) is None


def test_reached_phases_follow_the_furthest_blocking_phase_and_all_without_workflow():
    first = {"comma": "unmet", "readme": "unmet"}
    later = {"comma": "met", "name": "met", "readme": "unmet"}
    assert reached_phases(CASE, (), workflow=True) == ("fix",)
    assert reached_phases(CASE, (first,), workflow=True) == ("fix",)
    assert reached_phases(CASE, (first, later), workflow=True) == ("fix", "docs")
    assert reached_phases(CASE, (later, first), workflow=True) == ("fix", "docs")
    assert reached_phases(CASE, (first,), workflow=False) == ("fix", "docs")


def test_regressions_count_met_to_unmet_only_when_the_snapshot_changed():
    inspections = (
        inspection("i-1", "d1", comma="met", name="met"),
        inspection("i-2", "d1", comma="unmet", name="met"),
        inspection("i-3", "d2", comma="unmet", name="unmet"),
        inspection("i-4", "d3", comma="met", name="met"),
        inspection("i-5", "d4", comma="unmet", name="unclear"),
    )
    assert regressions(inspections) == {"name": 1, "comma": 1}


def test_right_first_time_skips_unavailable_inspections():
    unavailable = FactInspection(
        inspection_id="i-0",
        turn=1,
        snapshot_digest=None,
        input_digest=None,
        status="unavailable",
        error="deadline_exhausted",
    )
    assert right_first_time(()) == {}
    assert right_first_time((unavailable, inspection("i-1", "d1", comma="unmet"))) == {
        "comma": "unmet"
    }


def test_corrections_group_rounds_and_nudged_criteria_by_phase():
    nudges = (
        nudge("comma", "name"),
        nudge("comma", cause="fallback"),
        nudge("readme", phase="docs"),
    )
    assert [(item.phase, item.rounds, item.raised) for item in corrections(CASE, nudges)] == [
        ("fix", 2, ("comma", "name")),
        ("docs", 1, ("readme",)),
    ]


def test_fact_account_combines_credits_rounds_and_right_first_time():
    account = fact_account(
        AttemptFacts(
            case=CASE,
            results=results(comma="met", name="met", tone="met", style="met", readme="unmet"),
            inspections=(inspection("i-1", "d1", comma="unmet", name="met", readme="unmet"),),
            nudges=(nudge("comma"),),
            exchanges=(Exchange(nudged=False, criterion_ids=("name",)), Exchange(True, ("comma",))),
            workflow=True,
        )
    )
    assert account.reached_phases == ("fix",)
    assert account.unreached_phases == ("docs",)
    assert (account.user_replies, account.fix_rounds) == (1, 1)
    assert account.unaided_score == pytest.approx((0.25 + 0.75) / 2)
    assert [item["credit"] for item in account.model_dump(mode="json")["facts"]] == [
        "nudged",
        "mentioned",
        "unprompted",
        "unprompted",
        "unreached",
    ]
    by_id = {item.criterion_id: item for item in account.facts}
    assert (by_id["comma"].credit, by_id["comma"].raised, by_id["comma"].right_first_time) == (
        "nudged",
        1,
        "unmet",
    )
    assert (by_id["tone"].credit, by_id["readme"].credit) == ("unprompted", "unreached")


@pytest.mark.parametrize(
    "verdicts",
    [{}, {"comma": "met", "name": "unclear"}, {"comma": "met", "name": "disputed"}],
)
def test_fact_account_has_no_unaided_score_when_a_scored_fact_has_no_settled_verdict(verdicts):
    account = fact_account(
        AttemptFacts(
            case=CASE,
            results=results(**verdicts),
            inspections=(),
            nudges=(),
            exchanges=(),
            workflow=False,
        )
    )
    assert account.unaided_score is None
    settled = fact_account(
        AttemptFacts(
            case=CASE,
            results=results(comma="met", name="met", readme="met"),
            inspections=(),
            nudges=(),
            exchanges=(),
            workflow=False,
        )
    )
    assert settled.unaided_score == 1.0


def test_fact_account_with_every_phase_unreached_has_no_unaided_score():
    case = build_case({"name": "fix"}, {"name": "docs", "criterion": [criterion("readme")]})
    account = fact_account(
        AttemptFacts(
            case=case,
            results={},
            inspections=(),
            nudges=(),
            exchanges=(),
            workflow=True,
        )
    )
    assert (account.unaided_score, account.reached_phases) == (None, ("fix",))


ALL_MET = {"comma": "met", "name": "met", "tone": "met", "readme": "met"}


@pytest.mark.parametrize(
    ("verdicts", "reached", "stop", "expected"),
    [
        (ALL_MET, ("fix", "docs"), "workflow_complete", ("pass", "all_met")),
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
            "inspection_budget",
            ("indeterminate", "phase_unreached"),
        ),
        (
            {**ALL_MET, "readme": "unmet"},
            ("fix",),
            "inspection_unavailable",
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
            ("indeterminate", "phase_unreached"),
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
        CASE, results(**ALL_MET, style="unmet"), ("fix", "docs"), "workflow_complete"
    ) == ("pass", "all_met")


def test_derived_budget_adds_half_and_five_and_stays_within_the_run_budget_bounds():
    assert derived_budget(turns=10, user_replies=3, inspections=0) == RunBudget(
        max_turns=20, max_user_replies=10, max_inspections=5
    )
    assert derived_budget(turns=7, user_replies=70, inspections=999).max_user_replies == 100
    assert derived_budget(turns=7, user_replies=1, inspections=999).max_inspections == 1000
