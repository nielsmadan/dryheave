import subprocess
import sys
import time

import psutil
import pytest

from conftest import HOST, judged_case_benchmark
from dryheave.benches import create_bench, load_bench
from dryheave.cases import load_frozen_case
from dryheave.drivers.models import ProcessIdentity
from dryheave.journals import RunStore
from dryheave.models import TrialStage
from dryheave.repositories import materialize_repository
from dryheave.runner import load_capture, run_bench
from dryheave.runner_models import RunOptions
from dryheave.runner_state import ExecutionJournal


@pytest.mark.parametrize("present", [True, False])
def test_recovered_attempt_takes_transport_evidence_from_the_runtime_it_launched_under(
    store, benchmark, tmp_path, present
):
    identifier = create_bench(store, benchmark)
    bench = load_bench(store, identifier)
    run_id = RunStore(store.root).create(identifier)
    launched_under = tmp_path / "launched-rt"
    runtime = launched_under / "abc1234567"
    if present:
        runtime.mkdir(parents=True)
        (runtime / "transport.log").write_bytes(b"transport evidence")
    with RunStore(store.root).open(run_id) as journal:
        execution = ExecutionJournal(journal)
        execution.configure(RunOptions(mode="offline-fixture"))
        state = execution.reserve(bench.trials[0].trial_id)
        materialize_repository(
            store,
            load_frozen_case(store, "task").source.repository,
            execution.attempt_root(state) / "workspace",
        )
        execution.save(
            state.model_copy(
                update={
                    "stage": TrialStage.PREPARING,
                    "runtime": runtime.name,
                    "runtime_parent": str(launched_under),
                }
            )
        )

    result = run_bench(store, resume=run_id, host=HOST)

    capture = load_capture(store, result.pending_grading[0])
    if present:
        assert (
            store.read_blob(result.pending_grading[0], "evidence/transport/transport.log")
            == b"transport evidence"
        )
    else:
        assert "transport:evidence_unavailable" in capture.evidence_omissions


@pytest.mark.integration
def test_recovery_stops_only_recorded_process_identity_before_capture(store, benchmark):
    identifier = create_bench(store, benchmark)
    bench = load_bench(store, identifier)
    run_id = RunStore(store.root).create(identifier)
    with RunStore(store.root).open(run_id) as journal:
        execution = ExecutionJournal(journal)
        execution.configure(RunOptions(mode="offline-fixture"))
        state = execution.reserve(bench.trials[0].trial_id)
        root = execution.attempt_root(state) / "workspace"
        materialize_repository(store, load_frozen_case(store, "task").source.repository, root)
        writer = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import pathlib,time; p=pathlib.Path('writer.txt');\nwhile True:\n p.write_text(str(time.monotonic())); time.sleep(.02)",
            ],
            cwd=root,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 3
            while not (root / "writer.txt").exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert (root / "writer.txt").exists()
            state = execution.own(
                state,
                (
                    ProcessIdentity(
                        pid=writer.pid, created=psutil.Process(writer.pid).create_time()
                    ),
                ),
            )
            execution.save(state.model_copy(update={"stage": TrialStage.PREPARING}))
        except BaseException:
            writer.kill()
            writer.wait()
            raise
    try:
        result = run_bench(store, resume=run_id, host=HOST)
        writer.wait(timeout=3)
        capture = load_capture(store, result.pending_grading[0])
        assert capture.cleanup.known_writers_stopped
        assert capture.stop_reason == "interrupted"
        assert (
            store.read_blob(result.pending_grading[0], "workspace/writer.txt")
            == (root / "writer.txt").read_bytes()
        )
        assert capture.agent_seconds is None
        assert capture.interaction_coverage == "partial"
    finally:
        if writer.poll() is None:
            writer.kill()
        writer.wait()


@pytest.mark.integration
def test_recovered_interrupted_attempt_carries_its_feedback_progress(
    store, graded_benchmark, tmp_path
):
    from dryheave.runner_models import FeedbackEvent, FeedbackRecord

    benchmark, _ = judged_case_benchmark(store, graded_benchmark, tmp_path)
    identifier = create_bench(store, benchmark)
    bench = load_bench(store, identifier)
    run_id = RunStore(store.root).create(identifier)
    event = FeedbackEvent(
        follow_up_id="i-1",
        kind="done_check",
        outcome="failed",
        turn=2,
        failed_criteria=("punctuation",),
        seconds=1.5,
    )
    with RunStore(store.root).open(run_id) as journal:
        execution = ExecutionJournal(journal)
        execution.configure(RunOptions(mode="offline-fixture", follow_ups=True))
        state = execution.reserve(bench.trials[0].trial_id)
        execution.save(state.model_copy(update={"stage": TrialStage.PREPARING}))
        execution.record(
            state,
            "feedback",
            FeedbackRecord(event=event, position=0).model_dump(mode="json"),
        )
        execution.save(
            execution.attempts[state.attempt_id].model_copy(update={"follow_up_position": 0})
        )
    result = run_bench(store, resume=run_id, host=HOST)
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "interrupted"
    assert capture.interaction_coverage == "partial"
    assert capture.feedback.follow_ups == ()
    assert (capture.feedback.position, capture.feedback.events) == (0, (event,))


@pytest.mark.integration
def test_a_done_check_intent_without_a_result_is_recovered_as_unknown(
    store, graded_benchmark, tmp_path
):
    from dryheave.feedback_loop import done_check_records
    from dryheave.judges import CriterionJudgment, DoneCheck

    benchmark, _ = judged_case_benchmark(store, graded_benchmark, tmp_path)
    identifier = create_bench(store, benchmark)
    bench = load_bench(store, identifier)
    run_id = RunStore(store.root).create(identifier)
    private = store.root / "scratch" / f"done-check-{'d' * 32}"
    finished = DoneCheck(
        done_check_id="i-1",
        turn=2,
        snapshot_digest="a" * 64,
        input_digest="b" * 64,
        status="completed",
        judgments=(
            CriterionJudgment(
                criterion_id="punctuation", verdict="unmet", observation="No comma.", evidence="x"
            ),
        ),
    )
    with RunStore(store.root).open(run_id) as journal:
        execution = ExecutionJournal(journal)
        execution.configure(RunOptions(mode="offline-fixture", follow_ups=True))
        state = execution.reserve(bench.trials[0].trial_id)
        execution.save(state.model_copy(update={"stage": TrialStage.PREPARING}))
        for done_check_id, turn in (("i-1", 2), ("i-2", 3)):
            execution.record(
                state,
                "done-check-intent",
                {
                    "done_check_id": done_check_id,
                    "turn": turn,
                    "private": [f"scratch/{private.name}"],
                },
            )
            if done_check_id == "i-1":
                execution.record(state, "done-check", finished.model_dump(mode="json"))
    result = run_bench(store, resume=run_id, host=HOST)
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "interrupted"
    records = done_check_records(RunStore(store.root).inspect(run_id).events, capture.attempt_id)
    assert [(item.done_check_id, item.turn, item.result) for item in records] == [
        ("i-1", 2, finished),
        ("i-2", 3, None),
    ]
