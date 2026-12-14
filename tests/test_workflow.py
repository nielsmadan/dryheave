from datetime import UTC, datetime

import pytest

from conftest import build_case, with_phases
from dryheave.cases import FollowUpStep, GradedCriterion, follow_ups
from dryheave.errors import MissingSkillError
from dryheave.judges import FactInspection, FactJudgment, NudgeEvent
from dryheave.models import JournalEvent
from dryheave.workflow import (
    InspectionRecord,
    blocking_phase,
    dialog_source,
    inspection_records,
    inspection_verdict,
    missing_skills,
    next_workflow_action,
    nudge_events,
    nudged_criteria,
    require_workflow_skills,
    slash_steps,
    workflow_steps,
)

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
def test_next_workflow_action_table(position, verdicts, expected) -> None:
    assert next_workflow_action(CASE, position, verdicts) == expected


def test_next_workflow_action_rejects_negative_position() -> None:
    with pytest.raises(ValueError, match="must not be negative"):
        next_workflow_action(CASE, -1, {})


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


def inspection(status: str = "completed", **verdicts: str) -> FactInspection:
    return FactInspection(
        inspection_id="i-1",
        turn=1,
        snapshot_digest="d" if status == "completed" else None,
        input_digest="d" if status == "completed" else None,
        status=status,
        error=None if status == "completed" else "deadline_exhausted",
        judgments=tuple(
            FactJudgment(criterion_id=key, verdict=value, observation="seen", evidence="e")
            for key, value in verdicts.items()
        ),
    )


@pytest.mark.parametrize(
    ("case", "result", "expected"),
    [
        (VERIFIED, inspection(comma="met", readme="unmet"), "passed"),
        (VERIFIED, inspection(comma="unmet", readme="unmet"), "failed"),
        (VERIFIED, inspection(comma="unclear", readme="unmet"), "unavailable"),
        (CASE, inspection(comma="unclear", readme="unmet"), "passed"),
        (VERIFIED, inspection("unavailable"), "unavailable"),
    ],
    ids=["met", "nudge", "unchecked-verifier", "unclear-judged-criterion", "unavailable"],
)
def test_inspection_verdict_treats_an_unchecked_verifier_requirement_as_unavailable(
    case, result, expected
) -> None:
    assert inspection_verdict(case, 0, result) == expected


def test_workflow_steps_are_the_follow_ups_only_when_enabled() -> None:
    assert workflow_steps(CASE, enabled=True) == (DOCS, SUMMARY)
    assert workflow_steps(CASE, enabled=False) == ()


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


def test_inspection_records_pair_each_intent_with_its_result_or_leave_it_unknown() -> None:
    finished = FactInspection(
        inspection_id="i-1",
        turn=2,
        snapshot_digest="s",
        input_digest="d",
        status="completed",
        judgments=(
            FactJudgment(criterion_id="comma", verdict="met", observation="", evidence="x"),
        ),
    )
    events = (
        event(1, "inspection-intent", {"inspection_id": "i-1", "turn": 2, "private": []}),
        event(2, "fact-inspection", finished.model_dump(mode="json")),
        event(3, "inspection-intent", {"inspection_id": "i-9", "turn": 1}, attempt_id="a-2"),
        event(4, "inspection-intent", {"inspection_id": "i-2", "turn": 4, "private": []}),
    )
    assert inspection_records(events, "a-1") == (
        InspectionRecord("i-1", 2, finished),
        InspectionRecord("i-2", 4, None),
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
        cause="fix_request",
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


def test_workflow_skills_refusal_names_every_blocked_variant_and_skill() -> None:
    require_workflow_skills("Codex", {"luna": ("code-review",)}, ("code-review",))
    with pytest.raises(MissingSkillError) as raised:
        require_workflow_skills(
            "Codex",
            {
                "luna": ("code-review", "release-notes"),
                "terra": ("code-review",),
                "sol": ("simplify",),
            },
            ("code-review",),
        )
    assert str(raised.value) == (
        "Variants luna, sol cannot run workflow skills 'release-notes', 'simplify': "
        "the Codex config has no skills/release-notes/SKILL.md, skills/simplify/SKILL.md."
    )


def test_workflow_skills_refusal_for_one_variant_and_skill_names_the_agent_config() -> None:
    with pytest.raises(MissingSkillError) as raised:
        require_workflow_skills("Claude", {"terra": ("code-review",)}, ())
    assert str(raised.value) == (
        "Variant terra cannot run workflow skill 'code-review': "
        "the Claude config has no skills/code-review/SKILL.md."
    )
