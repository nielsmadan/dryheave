import pytest
from pydantic import ValidationError

from dryheave.runner_models import FeedbackEvent, RunBudget, RunOptions

BASE_KEYS = {"follow_up_id", "kind", "outcome", "turn", "failed_criteria", "call_ids", "seconds"}


def test_feedback_loop_event_drops_delivered_text_when_unset():
    event = FeedbackEvent(follow_up_id="dialog", kind="dialog", outcome="answered", turn=1)
    dumped = event.model_dump(mode="json")
    assert "delivered_text" not in dumped
    assert set(dumped) == BASE_KEYS


def test_feedback_loop_event_with_delivered_text_round_trips():
    event = FeedbackEvent(
        follow_up_id="review",
        kind="follow_up",
        outcome="sent",
        turn=2,
        delivered_text="$code-review --quick",
    )
    dumped = event.model_dump(mode="json")
    assert set(dumped) == BASE_KEYS | {"delivered_text"}
    assert dumped["delivered_text"] == "$code-review --quick"
    assert FeedbackEvent.model_validate_json(event.model_dump_json()) == event


def test_run_options_always_record_the_budget_defaults():
    dumped = RunOptions(mode="offline-fixture").model_dump(mode="json")
    assert dumped["budget"] == {"max_turns": 60, "max_user_replies": 40, "max_done_checks": 20}
    assert RunOptions.model_validate(dumped).budget == RunBudget()


@pytest.mark.parametrize(
    "figures",
    [{"max_turns": 0}, {"max_user_replies": 101}, {"max_done_checks": -1}, {"turns": 3}],
)
def test_run_budget_rejects_out_of_range_or_unknown_figures(figures):
    with pytest.raises(ValidationError):
        RunBudget.model_validate(figures)


def test_run_budget_accepts_zero_done_checks():
    assert RunBudget(max_done_checks=0).max_done_checks == 0
