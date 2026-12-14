from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Literal

from dryheave.case_file import CaseFile
from dryheave.cases import (
    FollowUpStep,
    GradedCriterion,
    follow_ups,
    phase_criteria,
    phase_names,
    verifier_criteria,
)
from dryheave.errors import MissingSkillError
from dryheave.judges import CriterionVerdict, DoneCheck, NudgeEvent
from dryheave.models import JournalEvent
from dryheave.runner_models import RunOptions
from dryheave.serialization import canonical_json, parse_model

type FeedbackAction = Literal["deliver_prompt", "nudge", "complete"]
DONE_CHECK_INTENT_EVENT = "done-check-intent"
DONE_CHECK_EVENT = "done-check"
NUDGE_EVENT = "nudge"


@dataclass(frozen=True)
class DoneCheckRecord:
    done_check_id: str
    turn: int
    result: DoneCheck | None


def done_checks_enabled(options: RunOptions) -> bool:
    return options.budget.max_done_checks > 0


def follow_ups_enabled(options: RunOptions) -> bool:
    return options.follow_ups and done_checks_enabled(options)


def follow_up_steps(case: CaseFile, options: RunOptions) -> tuple[FollowUpStep, ...]:
    return follow_ups(case) if follow_ups_enabled(options) else ()


def blocking_phase(case: CaseFile, verdicts: Mapping[str, CriterionVerdict]) -> str | None:
    unmet = {
        item.phase
        for item in phase_criteria(case)
        if item.criterion.must and verdicts.get(item.criterion.id) == "unmet"
    }
    return next((phase for phase in phase_names(case) if phase in unmet), None)


def nudged_criteria(
    case: CaseFile, phase: str, verdicts: Mapping[str, CriterionVerdict]
) -> tuple[GradedCriterion, ...]:
    return tuple(
        item
        for item in phase_criteria(case)
        if item.phase == phase
        and item.criterion.user_knows is not None
        and verdicts.get(item.criterion.id) == "unmet"
    )


def next_feedback_action(
    case: CaseFile,
    steps: tuple[FollowUpStep, ...],
    position: int,
    verdicts: Mapping[str, CriterionVerdict],
) -> FeedbackAction:
    if position < 0:
        raise ValueError(f"follow-up position must not be negative: {position}")
    phases = phase_names(case)
    blocker = blocking_phase(case, verdicts)
    pending = steps[position] if position < len(steps) else None
    if pending is not None and (
        blocker is None or phases.index(pending.phase) < phases.index(blocker)
    ):
        return "deliver_prompt"
    return "complete" if blocker is None else "nudge"


def done_check_verdict(
    case: CaseFile, steps: tuple[FollowUpStep, ...], position: int, check: DoneCheck
) -> Literal["passed", "failed", "unavailable"]:
    if check.status == "unavailable":
        return "unavailable"
    verdicts = {item.criterion_id: item.verdict for item in check.judgments}
    if next_feedback_action(case, steps, position, verdicts) == "nudge":
        return "failed"
    unchecked = any(
        item.criterion.must and verdicts.get(item.criterion.id) == "unclear"
        for item in verifier_criteria(case)
    )
    return "unavailable" if unchecked else "passed"


def dialog_source(steps: tuple[FollowUpStep, ...], end: int) -> FollowUpStep | None:
    return steps[min(end, len(steps)) - 1] if end > 0 and steps else None


def slash_steps(steps: Iterable[FollowUpStep]) -> tuple[FollowUpStep, ...]:
    return tuple(step for step in steps if step.slash)


def done_check_records(
    events: Iterable[JournalEvent], attempt_id: str
) -> tuple[DoneCheckRecord, ...]:
    intents: dict[str, DoneCheckRecord] = {}
    for event in events:
        if event.attempt_id != attempt_id:
            continue
        if event.event == DONE_CHECK_INTENT_EVENT:
            identifier, turn = event.data.get("done_check_id"), event.data.get("turn")
            if isinstance(identifier, str) and type(turn) is int:
                intents[identifier] = DoneCheckRecord(identifier, turn, None)
        elif event.event == DONE_CHECK_EVENT:
            result = parse_model(canonical_json(event.data), DoneCheck)
            intents[result.done_check_id] = DoneCheckRecord(
                result.done_check_id, result.turn, result
            )
    return tuple(intents.values())


def nudge_events(events: Iterable[JournalEvent], attempt_id: str) -> tuple[NudgeEvent, ...]:
    latest = {
        nudge.call_id: nudge
        for nudge in (
            parse_model(canonical_json(event.data), NudgeEvent)
            for event in events
            if event.attempt_id == attempt_id and event.event == NUDGE_EVENT
        )
    }
    return tuple(latest.values())


def missing_skills(skill_names: Iterable[str], available: Collection[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(name for name in skill_names if name not in available))


def skill_refusal(agent: str, variants: tuple[str, ...], skills: tuple[str, ...]) -> str:
    label = "Variant" if len(variants) == 1 else "Variants"
    noun = "skill" if len(skills) == 1 else "skills"
    return (
        f"{label} {', '.join(variants)} cannot run follow-up {noun} "
        f"{', '.join(map(repr, skills))}: the {agent} config has no "
        f"{', '.join(f'skills/{skill}/SKILL.md' for skill in skills)}."
    )


def require_follow_up_skills(
    agent: str, skill_names: Mapping[str, tuple[str, ...]], available: Collection[str]
) -> None:
    gaps = {variant: missing_skills(names, available) for variant, names in skill_names.items()}
    blocked = tuple(variant for variant, missing in gaps.items() if missing)
    if blocked:
        raise MissingSkillError(
            skill_refusal(
                agent,
                blocked,
                tuple(dict.fromkeys(name for missing in gaps.values() for name in missing)),
            )
        )
