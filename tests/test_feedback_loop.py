from datetime import UTC, datetime

import pytest

from conftest import build_case, with_phases
from dryheave.cases import FollowUpStep, GradedCriterion, follow_ups
from dryheave.errors import MissingSkillError
from dryheave.feedback_loop import (
    DoneCheckRecord,
    blocking_phase,
    dialog_source,
    done_check_records,
    done_check_verdict,
    done_checks_enabled,
    follow_up_steps,
    follow_ups_enabled,
    missing_skills,
    next_feedback_action,
    nudge_events,
    nudged_criteria,
    require_follow_up_skills,
    slash_steps,
)
from dryheave.judges import CriterionJudgment, DoneCheck, NudgeEvent
from dryheave.models import JournalEvent
from dryheave.runner_models import RunBudget, RunOptions

PROMPT = FollowUpStep("fix-follow-up-1", "fix", "/code-review --quick", None)


def criterion(identifier: str, *, must: bool = True) -> dict:
    return {
        "id": identifier,
        "must": must,
        "user_knows": f"{identifier} text",
        "pass_if": f"{identifier} check",
    }


CASE = build_case(
    {
        "name": "fix",
        "criterion": [criterion("comma"), criterion("tone", must=False)],
        "follow_up": [{"prompt": "Update the docs."}],
    },
    {
        "name": "docs",
        "criterion": [criterion("readme"), criterion("style", must=False)],
        "follow_up": [{"prompt": "Summarize."}],
    },
)
DOCS, SUMMARY = follow_ups(CASE)
STEPS = (DOCS, SUMMARY)


@pytest.mark.parametrize(
    ("position", "verdicts", "expected"),
    [
        (0, {"comma": "unmet", "readme": "unmet"}, "nudge"),
        (0, {"comma": "met", "readme": "unmet"}, "deliver_prompt"),
        (0, {"comma": "unclear", "readme": "unmet"}, "deliver_prompt"),
        (1, {"comma": "met", "readme": "unmet"}, "nudge"),
        (1, {"comma": "unmet", "readme": "met"}, "nudge"),
        (1, {"comma": "met", "readme": "met"}, "deliver_prompt"),
        (2, {"comma": "met", "readme": "unclear"}, "complete"),
        (2, {"comma": "met", "readme": "met", "tone": "unmet"}, "complete"),
        (2, {"comma": "met", "readme": "unmet"}, "nudge"),
    ],
)
def test_next_feedback_action_table(position, verdicts, expected) -> None:
    assert next_feedback_action(CASE, STEPS, position, verdicts) == expected


@pytest.mark.parametrize(
    ("verdicts", "expected"),
    [
        ({"comma": "met", "readme": "met"}, "complete"),
        ({"comma": "met", "readme": "unmet"}, "nudge"),
        ({"comma": "unmet", "readme": "met"}, "nudge"),
    ],
)
def test_without_follow_ups_a_done_check_completes_or_nudges(verdicts, expected) -> None:
    assert next_feedback_action(CASE, (), 0, verdicts) == expected


def test_next_feedback_action_rejects_negative_position() -> None:
    with pytest.raises(ValueError, match="must not be negative"):
        next_feedback_action(CASE, STEPS, -1, {})


def test_the_earliest_phase_with_an_unmet_requirement_blocks() -> None:
    assert blocking_phase(CASE, {"comma": "unmet", "readme": "unmet"}) == "fix"
    assert blocking_phase(CASE, {"comma": "met", "readme": "unmet", "tone": "unmet"}) == "docs"
    assert blocking_phase(CASE, {"comma": "unclear", "readme": "met", "style": "unmet"}) is None


def test_nudged_criteria_are_the_unmet_musts_and_nice_to_haves_of_one_phase() -> None:
    verdicts = {"comma": "unmet", "tone": "unmet", "readme": "unmet", "style": "met"}
    fix, docs = CASE.phase
    assert nudged_criteria(CASE, "fix", verdicts) == tuple(
        GradedCriterion("fix", item) for item in fix.criterion
    )
    assert nudged_criteria(CASE, "docs", verdicts) == (GradedCriterion("docs", docs.criterion[0]),)


def test_follow_up_ids_number_each_phase_from_one() -> None:
    case = with_phases(
        CASE,
        CASE.phase[0].model_copy(
            update={"follow_up": (*CASE.phase[0].follow_up, *CASE.phase[1].follow_up)}
        ),
        CASE.phase[1],
    )
    assert [(item.follow_up_id, item.phase) for item in follow_ups(case)] == [
        ("fix-follow-up-1", "fix"),
        ("fix-follow-up-2", "fix"),
        ("docs-follow-up-1", "docs"),
    ]


VERIFIER = {"script": "graders/comma.py", "run": ["python3", "{script}"], "pass_marker": "RAN"}
VERIFIED = build_case(
    {
        "name": "fix",
        "criterion": [
            {"id": "comma", "must": True, "user_knows": "comma text", "verifier": VERIFIER},
            criterion("tone", must=False),
        ],
        "follow_up": [{"prompt": "Update the docs."}],
    },
    {
        "name": "docs",
        "criterion": [criterion("readme"), criterion("style", must=False)],
        "follow_up": [{"prompt": "Summarize."}],
    },
)


def done_check(status: str = "completed", **verdicts: str) -> DoneCheck:
    return DoneCheck(
        done_check_id="i-1",
        turn=1,
        snapshot_digest="d" if status == "completed" else None,
        input_digest="d" if status == "completed" else None,
        status=status,
        error=None if status == "completed" else "deadline_exhausted",
        judgments=tuple(
            CriterionJudgment(criterion_id=key, verdict=value, observation="seen", evidence="e")
            for key, value in verdicts.items()
        ),
    )


@pytest.mark.parametrize(
    ("case", "result", "expected"),
    [
        (VERIFIED, done_check(comma="met", readme="unmet"), "passed"),
        (VERIFIED, done_check(comma="unmet", readme="unmet"), "failed"),
        (VERIFIED, done_check(comma="unclear", readme="unmet"), "unavailable"),
        (CASE, done_check(comma="unclear", readme="unmet"), "passed"),
        (VERIFIED, done_check("unavailable"), "unavailable"),
    ],
    ids=["met", "nudge", "unchecked-verifier", "unclear-judged-criterion", "unavailable"],
)
def test_done_check_verdict_treats_an_unchecked_verifier_requirement_as_unavailable(
    case, result, expected
) -> None:
    assert done_check_verdict(case, follow_ups(case), 0, result) == expected


def test_a_done_check_without_follow_ups_fails_only_on_an_unmet_must() -> None:
    assert done_check_verdict(CASE, (), 0, done_check(comma="met", readme="met")) == "passed"
    assert done_check_verdict(CASE, (), 0, done_check(comma="met", readme="unmet")) == "failed"


@pytest.mark.parametrize(
    ("follow_up", "max_done_checks", "checks", "steps"),
    [
        (True, 20, True, (DOCS, SUMMARY)),
        (False, 20, True, ()),
        (True, 0, False, ()),
        (False, 0, False, ()),
    ],
)
def test_follow_ups_need_done_checks_and_done_checks_need_a_budget(
    follow_up, max_done_checks, checks, steps
) -> None:
    options = RunOptions(follow_ups=follow_up, budget=RunBudget(max_done_checks=max_done_checks))
    assert done_checks_enabled(options) is checks
    assert follow_ups_enabled(options) is bool(steps)
    assert follow_up_steps(CASE, options) == steps


def test_dialog_source_is_the_latest_follow_up_before_the_end():
    review = FollowUpStep("fix-follow-up-1", "fix", "/code-review --quick", "Fix them.")
    steps = (review, DOCS)
    assert [dialog_source(steps, end) for end in range(4)] == [None, review, DOCS, DOCS]


def event(sequence: int, name: str, data: dict, attempt_id: str = "a-1") -> JournalEvent:
    return JournalEvent(
        sequence=sequence,
        previous_hash=None,
        timestamp=datetime(2026, 10, 23, tzinfo=UTC),
        event=name,
        attempt_id=attempt_id,
        trial_id="t-1",
        data=data,
    )


def test_done_check_records_pair_each_intent_with_its_result_or_leave_it_unknown() -> None:
    finished = DoneCheck(
        done_check_id="i-1",
        turn=2,
        snapshot_digest="s",
        input_digest="d",
        status="completed",
        judgments=(
            CriterionJudgment(criterion_id="comma", verdict="met", observation="", evidence="x"),
        ),
    )
    events = (
        event(1, "done-check-intent", {"done_check_id": "i-1", "turn": 2, "private": []}),
        event(2, "done-check", finished.model_dump(mode="json")),
        event(3, "done-check-intent", {"done_check_id": "i-9", "turn": 1}, attempt_id="a-2"),
        event(4, "done-check-intent", {"done_check_id": "i-2", "turn": 4, "private": []}),
    )
    assert done_check_records(events, "a-1") == (
        DoneCheckRecord("i-1", 2, finished),
        DoneCheckRecord("i-2", 4, None),
    )


def test_nudge_events_are_read_back_for_one_attempt() -> None:
    nudge = NudgeEvent(
        call_id="c-1",
        phase="fix",
        criterion_ids=("comma",),
        cited=("tone",),
        cause="fallback",
        turn=3,
        accepted=False,
    )
    events = (
        event(1, "nudge", nudge.model_dump(mode="json")),
        event(2, "nudge", nudge.model_dump(mode="json"), attempt_id="a-2"),
    )
    assert nudge_events(events, "a-1") == (nudge,)


def test_a_nudge_journaled_twice_reads_back_once_with_its_latest_acceptance() -> None:
    nudge = NudgeEvent(
        call_id="c-1",
        phase="fix",
        criterion_ids=("comma",),
        cited=("tone",),
        cause="simulated_user",
        turn=3,
        accepted=False,
    )
    accepted = nudge.model_copy(update={"accepted": True})
    events = (
        event(1, "nudge", nudge.model_dump(mode="json")),
        event(2, "nudge", accepted.model_dump(mode="json")),
    )
    assert nudge_events(events, "a-1") == (accepted,)


def test_missing_skills_names_every_skill_name_without_a_skill_once() -> None:
    names = ("code-review", "release-notes", "simplify", "release-notes")
    assert missing_skills(names, ("code-review",)) == ("release-notes", "simplify")
    assert missing_skills(names, ("code-review", "release-notes", "simplify")) == ()


def test_slash_steps_keep_only_slash_follow_ups_in_order() -> None:
    notes = FollowUpStep("fix-follow-up-3", "fix", " \n/release-notes", None)
    steps = (PROMPT, FollowUpStep("fix-follow-up-2", "fix", "Update the docs.", None), notes)
    assert slash_steps(steps) == (PROMPT, notes)


def test_feedback_loop_skills_refusal_names_every_blocked_variant_and_skill() -> None:
    require_follow_up_skills("Codex", {"luna": ("code-review",)}, ("code-review",))
    with pytest.raises(MissingSkillError) as raised:
        require_follow_up_skills(
            "Codex",
            {
                "luna": ("code-review", "release-notes"),
                "terra": ("code-review",),
                "sol": ("simplify",),
            },
            ("code-review",),
        )
    assert str(raised.value) == (
        "Variants luna, sol cannot run follow-up skills 'release-notes', 'simplify': "
        "the Codex config has no skills/release-notes/SKILL.md, skills/simplify/SKILL.md."
    )


def test_feedback_loop_skills_refusal_for_one_variant_and_skill_names_the_agent_config() -> None:
    with pytest.raises(MissingSkillError) as raised:
        require_follow_up_skills("Claude", {"terra": ("code-review",)}, ())
    assert str(raised.value) == (
        "Variant terra cannot run follow-up skill 'code-review': "
        "the Claude config has no skills/code-review/SKILL.md."
    )
