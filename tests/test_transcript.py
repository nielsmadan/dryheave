import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from conftest import (
    FIX_REPLY,
    HOST,
    INTERFACE_CRITERION,
    add_criteria,
    broken_then_fixed,
    done_check_benchmark,
    put_changed,
    with_follow_ups,
    with_section,
)
from dryheave.benches import create_bench
from dryheave.cases import load_frozen_case
from dryheave.cli import main
from dryheave.journals import RunStore
from dryheave.judges import CriterionJudgment, DoneCheck, NudgeEvent
from dryheave.models import JournalEvent, ObjectKind
from dryheave.result_models import CriterionResult, Grading
from dryheave.role_models import RoleCall, SimulatedUserDecision
from dryheave.runner import run_bench
from dryheave.runner_models import (
    FeedbackEvent,
    FeedbackProgress,
    FeedbackRecord,
    RunOptions,
)
from dryheave.runner_state import ExecutionJournal
from dryheave.transcript import (
    AttemptMaterial,
    load_material,
    render_lanes,
    review_lanes,
    run_refs,
)

ATTEMPT = "a-recorded"
NOW = datetime(2026, 10, 23, tzinfo=UTC)


def recorded(*entries):
    return tuple(
        JournalEvent(
            sequence=index + 1,
            previous_hash=None,
            timestamp=NOW,
            event=name,
            trial_id="t-1",
            attempt_id=ATTEMPT,
            data=data,
        )
        for index, (name, data) in enumerate(entries)
    )


def interaction(prompt, text, accepted):
    return (
        "interaction",
        {
            "prompt": prompt,
            "observation": {"state": "completed", "text": text},
            "accepted_turns": accepted,
            "delivery_attempts": accepted,
        },
    )


def simulated_user(call_id, decision, *, status="completed", error=None):
    return (
        "role-result",
        RoleCall(call_id=call_id, status=status, decision=decision, error=error).model_dump(
            mode="json"
        ),
    )


def reply(text, *criterion_ids, reason="The user would say this."):
    return SimulatedUserDecision(
        action="reply", text=text, criterion_ids=criterion_ids, reason=reason
    )


def stop(reason):
    return SimulatedUserDecision(action="stop", reason=reason)


def step(event):
    return ("feedback", FeedbackRecord(event=event, position=0).model_dump(mode="json"))


def judged(key, verdict, observation):
    return CriterionJudgment(
        criterion_id=key, verdict=verdict, observation=observation, evidence="greet.py:2"
    )


def recorded_case(store, graded_benchmark):
    case = load_frozen_case(store, graded_benchmark.cases[0]).case
    return with_follow_ups(
        add_criteria(case, "fix", INTERFACE_CRITERION),
        "fix",
        {"prompt": "Please review your change."},
    )


def recorded_attempt():
    check = DoneCheck(
        done_check_id="d-first",
        turn=2,
        snapshot_digest="1" * 64,
        input_digest="2" * 64,
        status="completed",
        judgments=(
            judged("punctuation", "unmet", "Hello has no comma."),
            judged("interface", "met", "greet still takes a name."),
        ),
    )
    return recorded(
        ("submission-intent", {}),
        (
            "role-result",
            RoleCall(
                call_id="c-dialog",
                status="completed",
                decision=SimulatedUserDecision(
                    action="reply", choices=("Comma",), reason="The dialog asks for punctuation."
                ),
            ).model_dump(mode="json"),
        ),
        interaction("Fix the greeting; ask me which punctuation.", "Which punctuation?", 1),
        simulated_user("c-answer", reply("Use a comma after Hello.", "punctuation")),
        ("submission-intent", {}),
        interaction("Use a comma after Hello.", "Done.", 2),
        simulated_user("c-done", stop("The assistant reports the work done.")),
        ("role-intent", RoleCall(call_id="c-done", status="intent").model_dump(mode="json")),
        ("done-check-intent", {"done_check_id": "d-first", "turn": 2, "private": []}),
        ("done-check", check.model_dump(mode="json")),
        step(
            FeedbackEvent(
                follow_up_id="d-first",
                kind="done_check",
                outcome="failed",
                turn=2,
                failed_criteria=("punctuation",),
                call_ids=("j-first",),
            )
        ),
        simulated_user(
            "c-refused",
            stop("Looks done to me."),
            status="failed",
            error="stop_with_findings",
        ),
        simulated_user("c-fix", reply(FIX_REPLY, "interface", "punctuation")),
        ("submission-intent", {}),
        interaction(FIX_REPLY, "Fixed.", 3),
        (
            "nudge",
            NudgeEvent(
                call_id="c-fix",
                phase="fix",
                criterion_ids=("punctuation",),
                cited=("interface", "punctuation"),
                cause="simulated_user",
                turn=3,
            ).model_dump(mode="json"),
        ),
        ("submission-intent", {}),
        interaction("Please review your change.", "Reviewed.", 4),
        step(
            FeedbackEvent(follow_up_id="fix-follow-up-1", kind="follow_up", outcome="sent", turn=3)
        ),
        ("done-check-intent", {"done_check_id": "d-lost", "turn": 4, "private": []}),
        ("role-intent", RoleCall(call_id="c-lost", status="intent").model_dump(mode="json")),
    )


def graded(graded_result, *criteria, other_problems=()):
    return graded_result.model_copy(update={"criteria": criteria, "other_problems": other_problems})


def graded_result(store, graded_run):
    execution = ExecutionJournal(RunStore(store.root).inspect(graded_run.run_id))
    (state,) = execution.attempts.values()
    return store.read_payload(state.grading_id, Grading, kind=ObjectKind.RESULT)


def test_lanes_split_a_recorded_attempt_into_conversation_scenes_and_gaps(
    store, graded_run, graded_benchmark
):
    result = graded(
        graded_result(store, graded_run),
        CriterionResult(
            criterion_id="punctuation",
            must=True,
            outcome="fail",
            phase="fix",
            verdict="unmet",
            observation="Hello still has no comma.",
            evidence="greet.py:2",
            source="verifier",
        ),
        CriterionResult(
            criterion_id="interface",
            must=True,
            outcome="pass",
            phase="fix",
            verdict="met",
            observation="greet takes a name.",
            evidence="greet.py:1",
            source="judge",
        ),
        other_problems=("The greeting drops the trailing newline.",),
    )
    lanes = review_lanes(
        AttemptMaterial(
            run_id=graded_run.run_id,
            attempt_id=ATTEMPT,
            events=recorded_attempt(),
            case_id=graded_benchmark.cases[0],
            case=recorded_case(store, graded_benchmark),
            grading=result,
            stop_reason="done_check_unavailable",
        )
    )
    assert [(line.turn, line.role, line.author, line.origin) for line in lanes.conversation] == [
        (1, "user", "initial", None),
        (1, "assistant", None, None),
        (2, "user", "simulated_user", "c-answer"),
        (2, "assistant", None, None),
        (3, "user", "simulated_user", "c-fix"),
        (3, "assistant", None, None),
        (4, "user", "follow_up", "fix-follow-up-1"),
        (4, "assistant", None, None),
    ]
    scenes = lanes.behind_the_scenes
    assert [
        (scene.kind, scene.call_id or scene.done_check_id or scene.detail) for scene in scenes
    ] == [
        ("simulated_user", "c-dialog"),
        ("simulated_user", "c-answer"),
        ("simulated_user", "c-done"),
        ("done_check", "d-first"),
        ("simulated_user", "c-refused"),
        ("simulated_user", "c-fix"),
        ("nudge", "c-fix"),
        ("follow_up", "fix-follow-up-1"),
        ("done_check", "d-lost"),
        ("simulated_user", "c-lost"),
        ("stop", "done_check_unavailable"),
    ]
    dialog, answer, done, check, refused, fix, nudge, prompt, lost, interrupted, _ = scenes
    assert (dialog.purpose, dialog.text, dialog.turn) == ("dialog", "Comma", 0)
    assert (answer.purpose, answer.cited, answer.reason) == (
        "reply",
        ("punctuation",),
        "The user would say this.",
    )
    assert (done.action, done.purpose) == ("stop", "reply")
    assert [(item.criterion_id, item.verdict, item.observation) for item in check.criteria] == [
        ("punctuation", "unmet", "Hello has no comma."),
        ("interface", "met", "greet still takes a name."),
    ]
    assert (refused.purpose, refused.rejection, refused.handed) == (
        "nudge",
        "stop_with_findings",
        ("punctuation",),
    )
    assert (fix.purpose, fix.handed, fix.cited) == (
        "nudge",
        ("punctuation",),
        ("interface", "punctuation"),
    )
    assert (nudge.phase, nudge.handed, nudge.cited, nudge.detail) == (
        "fix",
        ("punctuation",),
        ("interface", "punctuation"),
        "simulated_user",
    )
    assert (prompt.text, prompt.turn) == ("Please review your change.", 3)
    assert (lost.status, lost.turn) == ("unknown", 4)
    assert (interrupted.status, interrupted.turn, interrupted.action) == ("unknown", 4, None)
    assert check.call_ids == ("j-first",)
    assert "      calls: j-first" in render_lanes(lanes)
    assert lanes.gaps.graded
    assert [(item.criterion_id, item.verdict, item.user_knows) for item in lanes.gaps.criteria] == [
        ("punctuation", "unmet", "Use a comma after Hello.")
    ]
    assert lanes.gaps.other_problems == ("The greeting drops the trailing newline.",)


def test_a_fallback_reply_carries_the_set_its_done_check_nudged(store, graded_benchmark):
    events = recorded(
        ("submission-intent", {}),
        interaction("Fix the greeting.", "Done.", 1),
        simulated_user("c-done", stop("Done.")),
        (
            "done-check",
            DoneCheck(
                done_check_id="d-one",
                turn=1,
                snapshot_digest="1" * 64,
                input_digest="2" * 64,
                status="completed",
                judgments=(judged("punctuation", "unmet", "No comma."),),
            ).model_dump(mode="json"),
        ),
        step(FeedbackEvent(follow_up_id="d-one", kind="done_check", outcome="failed", turn=1)),
        (
            "simulated-user-fallback",
            SimulatedUserDecision(
                action="reply", text="It still does not work.", reason="Fallback fix request."
            ).model_dump(mode="json"),
        ),
        ("submission-intent", {}),
        interaction("It still does not work.", "Fixed.", 2),
    )
    lanes = review_lanes(
        AttemptMaterial(
            run_id="0" * 32,
            attempt_id=ATTEMPT,
            events=events,
            case=load_frozen_case(store, graded_benchmark.cases[0]).case,
        )
    )
    fallback = next(scene for scene in lanes.behind_the_scenes if scene.kind == "fallback")
    assert (fallback.phase, fallback.handed, fallback.text) == (
        "fix",
        ("punctuation",),
        "It still does not work.",
    )
    assert lanes.conversation[-2].author == "fallback"
    assert not lanes.gaps.graded


def test_a_capture_without_a_journal_still_gives_conversation_and_simulated_user_calls(
    store, graded_run
):
    execution = ExecutionJournal(RunStore(store.root).inspect(graded_run.run_id))
    (attempt_id,) = execution.attempts
    material = load_material(store, run_refs(store, execution, attempt_id), None)
    lanes = review_lanes(material)
    assert [line.text for line in lanes.conversation] == [
        "Fix the greeting; ask me which punctuation.",
        "Which punctuation?",
        "Use a comma after Hello.",
        "Done.",
    ]
    assert lanes.conversation[2].author == "simulated_user"
    assert [(scene.kind, scene.action) for scene in lanes.behind_the_scenes] == [
        ("simulated_user", "reply"),
        ("simulated_user", "stop"),
        ("stop", None),
    ]
    assert "No run journal" in lanes.notes[0]


def test_capture_feedback_events_replace_journal_done_checks_and_nudges(
    store, graded_run, graded_benchmark
):
    execution = ExecutionJournal(RunStore(store.root).inspect(graded_run.run_id))
    (attempt_id,) = execution.attempts
    material = load_material(store, run_refs(store, execution, attempt_id), None)
    fix_call = material.capture.role_calls[0].call_id
    feedback = FeedbackProgress(
        follow_ups=("fix-follow-up-1",),
        position=1,
        events=(
            FeedbackEvent(
                follow_up_id="d-1",
                kind="done_check",
                outcome="failed",
                turn=2,
                failed_criteria=("punctuation",),
                call_ids=("j-one",),
            ),
            FeedbackEvent(
                follow_up_id="fix",
                kind="done_check",
                outcome="nudged",
                turn=2,
                failed_criteria=("punctuation",),
                call_ids=(fix_call,),
            ),
            FeedbackEvent(follow_up_id="fix-follow-up-1", kind="follow_up", outcome="sent", turn=3),
            FeedbackEvent(follow_up_id="dialog", kind="dialog", outcome="answered", turn=3),
        ),
    )
    lanes = review_lanes(
        replace(
            material,
            case=recorded_case(store, graded_benchmark),
            capture=material.capture.model_copy(update={"feedback": feedback}),
        )
    )
    check, nudge, prompt = lanes.behind_the_scenes[2:5]
    assert (check.kind, check.status, check.handed, check.turn) == (
        "done_check",
        "failed",
        ("punctuation",),
        2,
    )
    assert check.call_ids == ("j-one",)
    assert (nudge.kind, nudge.phase, nudge.call_id, nudge.handed) == (
        "nudge",
        "fix",
        fix_call,
        ("punctuation",),
    )
    assert (prompt.kind, prompt.detail, prompt.text) == (
        "follow_up",
        "fix-follow-up-1",
        "Please review your change.",
    )
    assert lanes.behind_the_scenes[5].kind == "stop"


def test_transcript_prints_the_three_lanes_as_text(store, graded_run, capsys):
    assert main(["--store", str(store.root), "transcript", graded_run.run_id]) == 0
    printed = capsys.readouterr().out
    attempt_id = graded_run.attempts[0].attempt_id
    assert printed.startswith(f"Attempt {attempt_id} of run {graded_run.run_id}\n")
    assert "Outcome: pass (all met) · stop: simulated_user_stop" in printed
    conversation = printed.split("== Conversation (what the agent saw) ==\n")[1].split("\n\n")[0]
    assert conversation.splitlines()[:2] == [
        "  turn 1 · user (initial):",
        "      Fix the greeting; ask me which punctuation.",
    ]
    assert "  turn 2 · agent:\n      Done." in conversation
    scenes = printed.split("== Behind the scenes ==\n")[1].split("\n\n")[0]
    assert "  turn 1 · simulated user reply c-" in scenes
    assert "      cites: punctuation" in scenes
    assert scenes.splitlines()[-1] == "  stopped: simulated_user_stop"
    assert printed.split("== Gaps ==\n")[1].strip() == (
        "(no gaps: every criterion was met and no other problems)"
    )


def test_transcript_json_carries_one_lane_set_per_attempt(store, graded_run, capsys):
    attempt_id = graded_run.attempts[0].attempt_id
    arguments = ["--store", str(store.root), "--json", "transcript", graded_run.run_id]
    assert main([*arguments, "--attempt", attempt_id]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    (lanes,) = data["attempts"]
    assert (data["run_id"], lanes["attempt_id"], lanes["outcome"]) == (
        graded_run.run_id,
        attempt_id,
        "pass",
    )
    assert [line["role"] for line in lanes["conversation"]] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]


def test_transcript_refuses_an_unknown_attempt(store, graded_run, capsys):
    arguments = ["--store", str(store.root), "transcript", graded_run.run_id, "--attempt", "a-none"]
    assert main(arguments) != 0
    assert "has no attempt a-none" in capsys.readouterr().err


@pytest.mark.integration
def test_a_real_nudge_round_shows_the_nudged_criterion_and_the_nudge(
    store, graded_benchmark, tmp_path
):
    draft, _ = done_check_benchmark(store, graded_benchmark, tmp_path)
    result = run_bench(
        store,
        create_bench(store, broken_then_fixed(draft)),
        options=RunOptions(mode="offline-fixture", follow_ups=True),
        host=HOST,
    )
    execution = ExecutionJournal(RunStore(store.root).inspect(result.run_id))
    (attempt_id,) = execution.attempts
    lanes = review_lanes(
        load_material(store, run_refs(store, execution, attempt_id), execution.journal.events)
    )
    kinds = [scene.kind for scene in lanes.behind_the_scenes]
    assert kinds == [
        "simulated_user",
        "simulated_user",
        "done_check",
        "simulated_user",
        "nudge",
        "simulated_user",
        "done_check",
        "stop",
    ]
    first = lanes.behind_the_scenes[2]
    assert {item.criterion_id: item.verdict for item in first.criteria} == {
        "punctuation": "unmet",
        "interface": "met",
    }
    fix = lanes.behind_the_scenes[3]
    assert (fix.purpose, fix.handed, fix.text) == ("nudge", ("punctuation",), FIX_REPLY)
    nudge = lanes.behind_the_scenes[4]
    assert (nudge.call_id, nudge.handed) == (fix.call_id, ("punctuation",))
    assert lanes.conversation[4].text == FIX_REPLY
    assert (lanes.conversation[4].author, lanes.conversation[4].origin) == (
        "simulated_user",
        fix.call_id,
    )
    text = render_lanes(lanes)
    assert f"simulated user nudge {fix.call_id}: reply\n      handed: punctuation" in text
    assert "nudge in phase fix via" in text
    portable = review_lanes(load_material(store, run_refs(store, execution, attempt_id), None))
    marks = {"done_check", "nudge", "follow_up"}
    assert [
        (scene.kind, scene.turn) for scene in portable.behind_the_scenes if scene.kind in marks
    ] == [(scene.kind, scene.turn) for scene in lanes.behind_the_scenes if scene.kind in marks]
    assert nudge.turn == fix.turn


def test_a_report_review_loads_the_case_the_attempt_was_graded_against(
    store, graded_benchmark, graded_run
):
    regraded = put_changed(
        store,
        graded_benchmark.cases[0],
        lambda case: with_section(case, "start", opening_prompt="Regraded prompt."),
    )
    result = graded_result(store, graded_run).model_copy(update={"graded_case_id": regraded})
    execution = ExecutionJournal(RunStore(store.root).inspect(graded_run.run_id))
    (attempt_id,) = execution.attempts
    refs = replace(run_refs(store, execution, attempt_id), grading_id=None)
    material = load_material(store, refs, None, grading=result)
    assert (material.grading, material.graded_case.start.opening_prompt) == (
        result,
        "Regraded prompt.",
    )


def test_rendered_lanes_print_report_words_for_outcomes_and_verdicts():
    from dryheave.transcript_models import (
        CheckedCriterion,
        GapCriterion,
        Gaps,
        ReviewLanes,
        SceneEntry,
    )

    lanes = ReviewLanes(
        run_id="a" * 32,
        attempt_id=ATTEMPT,
        case_id=None,
        outcome="indeterminate",
        outcome_reason="disputed",
        stop_reason="done_check_passed",
        conversation=(),
        behind_the_scenes=(
            SceneEntry(
                kind="done_check",
                turn=2,
                done_check_id="d1",
                status="completed",
                criteria=(
                    CheckedCriterion(
                        criterion_id="interface", verdict="unmet", observation="two", evidence=""
                    ),
                ),
            ),
        ),
        gaps=Gaps(
            graded=True,
            criteria=(
                GapCriterion(
                    criterion_id="interface",
                    must=True,
                    phase="fix",
                    verdict="disputed",
                    user_knows=None,
                    observation="judges differ",
                    evidence="",
                    source="judge",
                ),
            ),
        ),
    )
    text = render_lanes(lanes)
    assert "Outcome: no verdict (conflicting) · stop: done_check_passed" in text
    assert "      interface: not met — two" in text
    assert "  interface (must, phase fix): conflicting [judge]" in text
