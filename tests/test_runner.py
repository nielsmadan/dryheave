import json
import threading
import time
from pathlib import Path

import pytest

from conftest import (
    CHANNEL,
    EDIT_PERMISSION,
    FIRST_SHOT,
    FIX_REPLY,
    FIX_SCOPE,
    FIXED_GREETING,
    HOST,
    RECORDED_REVIEW,
    UNPARSED_MENU,
    UNSEEN_REVIEW,
    AskedQuestion,
    ClaudeQuestionUI,
    MenuQuestion,
    ScreenUI,
    SingleBoxesUI,
    TabbedMenuUI,
    broken_then_fixed,
    done_check_benchmark,
    live_codex_home,
    put_changed,
    with_section,
)
from dryheave.benches import create_bench, load_bench
from dryheave.cli import main
from dryheave.drivers.models import CleanupReport, ProcessIdentity, Screen
from dryheave.errors import ConflictError, InputError, NotFoundError
from dryheave.fixture_agent import FixtureTerminal
from dryheave.host import HostContext
from dryheave.journals import RunStore
from dryheave.judges import NudgeEvent
from dryheave.models import ObjectKind, TrialStage
from dryheave.runner import load_capture, run_bench, run_status
from dryheave.runner_attempt import _combine_cleanup
from dryheave.runner_models import RunBudget, RunOptions
from dryheave.runner_state import ExecutionJournal
from dryheave.serialization import canonical_json


def test_run_options_drops_follow_ups_when_false() -> None:
    options = RunOptions(mode="offline-fixture")
    assert "follow_ups" not in json.loads(canonical_json(options))
    enabled = options.model_copy(update={"follow_ups": True})
    assert json.loads(canonical_json(enabled))["follow_ups"] is True


@pytest.mark.integration
def test_fixture_clarification_capture_and_resume_without_paid_launch(store, benchmark):
    identifier = create_bench(store, benchmark)
    result = run_bench(
        store,
        identifier,
        options=FIRST_SHOT,
        host=HOST,
    )
    assert len(result.pending_grading) == 1
    capture = load_capture(store, result.pending_grading[0])
    assert (capture.mode, capture.grading, capture.agent_completion) == (
        "offline-fixture",
        "pending",
        "ungraded",
    )
    assert (capture.accepted_turns, capture.delivery_attempts, capture.stop_reason) == (
        2,
        2,
        "simulated_user_stop",
    )
    assert [item.text for item in capture.dialogue] == [
        "Fix the greeting; ask me which punctuation.",
        "Which punctuation?",
        "Use a comma after Hello.",
        "Done.",
    ]
    assert capture.workspace.complete
    assert capture.cleanup.known_writers_stopped and capture.cleanup.logs_drained
    assert store.read_blob(result.pending_grading[0], "workspace/added.txt") == b"new task file\n"
    resumed = run_bench(store, resume=result.run_id, host=HOST)
    assert resumed == result
    retry = run_bench(
        store,
        resume=result.run_id,
        retry=(result.attempts[0].trial_id,),
        host=HOST,
    )
    assert len(retry.attempts) == 2
    assert len(retry.pending_grading) == 2
    assert len({state.workspace for state in retry.attempts}) == 2


@pytest.mark.integration
def test_a_fixture_run_lays_out_its_attempt_folders_by_role(store, benchmark):
    from dryheave.grading import grade_run

    result = run_bench(
        store,
        create_bench(store, benchmark),
        options=FIRST_SHOT,
        host=HOST,
    )
    grade_run(store, result.run_id)
    (attempt,) = result.attempts
    root = store.root / "runs" / result.run_id / "attempts" / attempt.attempt_id
    capture = load_capture(store, result.pending_grading[0])
    assert sorted(path.name for path in root.iterdir()) == [
        "agent-home",
        "grading",
        "scratch",
        "setup",
        "simulated-user",
        "terminal",
        "workspace",
    ]
    assert sorted({"/".join(name.split("/")[:2]) for name in capture.evidence_files}) == [
        "evidence/setup",
        "evidence/simulated-user",
        "evidence/terminal",
    ]


@pytest.mark.integration
def test_journal_ahead_of_checkpoint_recovery_preserves_launch_intent(
    store, benchmark, monkeypatch
):
    identifier = create_bench(store, benchmark)
    bench = load_bench(store, identifier)
    run_id = RunStore(store.root).create(identifier)
    with RunStore(store.root).open(run_id) as journal:
        execution = ExecutionJournal(journal)
        execution.configure(FIRST_SHOT)
        state = execution.reserve(bench.trials[0].trial_id)
        execution.save(state.model_copy(update={"stage": TrialStage.PREPARING}))
        monkeypatch.setattr(journal, "checkpoint", lambda _state: None)
        execution.save(
            state.model_copy(update={"stage": TrialStage.LAUNCHING, "launch_attempted": True})
        )
    result = run_bench(store, resume=run_id, host=HOST)
    assert len(result.attempts) == 1
    assert result.attempts[0].launch_attempted
    capture = load_capture(store, result.pending_grading[0])
    assert (capture.stop_reason, capture.accepted_turns) == ("interrupted", 0)
    assert not capture.workspace.complete


@pytest.mark.integration
def test_conflicting_resume_and_tampered_capture_map_rejected(store, benchmark):
    identifier = create_bench(store, benchmark)
    result = run_bench(
        store,
        identifier,
        options=FIRST_SHOT,
        host=HOST,
    )
    other = create_bench(store, benchmark.model_copy(update={"seed": 3}))
    with pytest.raises(ConflictError, match="differs"):
        run_bench(store, other, resume=result.run_id, host=HOST)
    captured = load_capture(store, result.pending_grading[0])
    bad = store.put(ObjectKind.CAPTURE, captured, references=(identifier,))
    with pytest.raises((InputError, NotFoundError)):
        load_capture(store, bad)


def test_cancellation_preserves_unstarted_trials_and_no_launch(store, benchmark):
    identifier = create_bench(store, benchmark)
    cancelled = threading.Event()
    cancelled.set()
    result = run_bench(
        store,
        identifier,
        options=FIRST_SHOT,
        cancelled=cancelled,
        host=HOST,
    )
    assert result.attempts == ()
    assert len(result.unstarted_trials) == 1
    assert run_status(store, result.run_id) == result


@pytest.mark.integration
def test_cli_bench_to_capture_and_status(store, benchmark, tmp_path, capsys):
    import json

    draft = tmp_path / "bench-spec.json"
    draft.write_text(benchmark.model_dump_json())
    prefix = ["--store", str(store.root), "--json"]
    assert main([*prefix, "advanced", "bench-spec", "validate", str(draft)]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["trial_count"] == 1
    assert main([*prefix, "advanced", "bench-spec", "create", str(draft)]) == 0
    identifier = json.loads(capsys.readouterr().out)["data"]["id"]
    assert main([*prefix, "advanced", "run", identifier, "--mode", "offline-fixture"]) == 0
    result = json.loads(capsys.readouterr().out)["data"]
    assert main([*prefix, "advanced", "run", "--status", result["run_id"]]) == 0
    assert (
        json.loads(capsys.readouterr().out)["data"]["pending_grading"] == result["pending_grading"]
    )
    assert main([*prefix, "advanced", "capture", result["pending_grading"][0]]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["capture"]["grading"] == "pending"


def test_native_requires_explicit_short_runtime(store, benchmark):
    identifier = create_bench(store, benchmark)
    with pytest.raises(InputError, match="runtime-root"):
        run_bench(store, identifier, host=HOST)
    with pytest.raises(InputError, match="70-byte"):
        run_bench(
            store,
            identifier,
            options=RunOptions(runtime_root="/" + "x" * 70, transport="/fixture/tui-test"),
            host=HOST,
        )


def test_a_moved_native_run_resumes_only_with_paths_for_its_new_place(
    store, benchmark, tmp_path, monkeypatch
):
    from dryheave.storage import ObjectStore

    identifier = create_bench(store, benchmark)
    run_id = RunStore(store.root).create(identifier)
    with RunStore(store.root).open(run_id) as journal:
        ExecutionJournal(journal).configure(
            RunOptions(runtime_root=str(tmp_path / "rt"), transport="/fixture/tui-test")
        )
    moved = ObjectStore(store.root.rename(tmp_path / "moved"))
    launched = []
    monkeypatch.setattr(
        "dryheave.runner.TrialExecution.execute",
        lambda execution, *_args: launched.append(execution.options.runtime_root),
    )
    with pytest.raises(InputError, match="started under another store"):
        run_bench(moved, resume=run_id, host=HOST)
    with RunStore(moved.root).open(run_id) as journal:
        ExecutionJournal(journal).locate()
    with pytest.raises(InputError, match="started under another store"):
        run_bench(moved, resume=run_id, host=HOST)
    with pytest.raises(InputError, match="cannot change frozen"):
        run_bench(
            moved,
            resume=run_id,
            options=RunOptions(runtime_root="/r", transport="/t", strict=True),
            host=HOST,
        )

    summary = run_bench(
        moved, resume=run_id, options=RunOptions(runtime_root="/r", transport="/t"), host=HOST
    )

    assert launched == ["/r"]
    assert summary.options is not None
    assert (summary.options.runtime_root, summary.options.transport) == (
        "/r",
        "/fixture/tui-test",
    )
    assert run_status(moved, run_id).options == summary.options


@pytest.mark.parametrize(
    "supplied", [None, "/recorded", "/other"], ids=["none", "same-root", "other-root"]
)
def test_resuming_a_run_recorded_with_a_tui_test_program_keeps_what_it_recorded(
    store, benchmark, monkeypatch, supplied
):
    run_id = RunStore(store.root).create(create_bench(store, benchmark))
    recorded = RunOptions(runtime_root="/recorded", transport="/fixture/tui-test")
    with RunStore(store.root).open(run_id) as journal:
        ExecutionJournal(journal).configure(recorded)
        frozen = [event for event in journal.events if event.event == "run-options"]
    monkeypatch.setattr("dryheave.runner.TrialExecution.execute", lambda *_args: None)
    options = RunOptions(runtime_root=supplied) if supplied else None

    summary = run_bench(store, resume=run_id, options=options, host=HOST)

    root = supplied or recorded.runtime_root
    assert summary.options == recorded.model_copy(update={"runtime_root": root})
    with RunStore(store.root).open(run_id) as journal:
        assert [event for event in journal.events if event.event == "run-options"] == frozen


@pytest.mark.parametrize(
    ("budget", "advice"),
    [
        ({}, "dryheave advanced run --resume RUN --runtime-root PATH`, repeating"),
        ({"max_turns": 7}, "dryheave bench run NAME"),
    ],
)
def test_a_moved_native_run_refusal_names_a_command_that_can_resume_it(
    store, benchmark, tmp_path, budget, advice
):
    from dryheave.storage import ObjectStore

    identifier = create_bench(store, benchmark)
    run_id = RunStore(store.root).create(identifier)
    with RunStore(store.root).open(run_id) as journal:
        ExecutionJournal(journal).configure(
            RunOptions(
                runtime_root=str(tmp_path / "rt"), transport="/fixture/tui-test", budget=budget
            )
        )
    moved = ObjectStore(store.root.rename(tmp_path / "moved"))
    with pytest.raises(InputError) as refused:
        run_bench(moved, resume=run_id, host=HOST)
    assert advice in str(refused.value)
    with RunStore(moved.root).open(run_id) as journal:
        ExecutionJournal(journal).locate()
    with pytest.raises(InputError) as changed:
        run_bench(
            moved,
            resume=run_id,
            options=RunOptions(runtime_root="/r", transport="/t", strict=True),
            host=HOST,
        )
    assert f"run {run_id}" in str(changed.value)
    assert "--new-run" in str(changed.value)


@pytest.mark.integration
def test_real_cli_resume_and_status_ignore_changed_workspace_runtime(store, benchmark, tmp_path):
    import json
    import subprocess
    import sys

    from dryheave.workspaces import CONFIG_FILE

    identifier = create_bench(store, benchmark)
    result = run_bench(
        store,
        identifier,
        options=FIRST_SHOT,
        host=HOST,
    )
    (tmp_path / CONFIG_FILE).write_text(
        f'store = {json.dumps(str(store.root))}\nrunning = "{"long" * 40}"\n'
    )
    for operation in ("--resume", "--status"):
        resumed = subprocess.run(
            [
                sys.executable,
                "-m",
                "dryheave",
                "advanced",
                "run",
                operation,
                result.run_id,
                "--json",
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert resumed.returncode == 0, resumed.stderr
        data = json.loads(resumed.stdout)["data"]
        assert data["options"] == result.options.model_dump(mode="json")
        assert data["attempts"] == result.model_dump(mode="json")["attempts"]


@pytest.mark.integration
@pytest.mark.parametrize("mode", ["native", "offline-fixture"])
def test_new_cli_run_uses_workspace_runtime_only_for_native(
    store, benchmark, tmp_path, monkeypatch, capsys, mode
):
    import json

    from dryheave.workspaces import CONFIG_FILE

    identifier = create_bench(store, benchmark)
    result = run_bench(
        store,
        identifier,
        options=FIRST_SHOT,
        host=HOST,
    )
    runtime = (Path(".cache") / "rt").absolute()
    (tmp_path / CONFIG_FILE).write_text(
        f"store = {json.dumps(str(store.root))}\nrunning = {json.dumps(str(runtime))}\n"
    )
    observed = []

    def launch(_store, _reference, **kwargs):
        observed.append(kwargs["options"])
        return result

    monkeypatch.setattr("dryheave.runner_cli.run_bench", launch)
    monkeypatch.chdir(tmp_path)
    assert main(["advanced", "run", identifier, "--mode", mode, "--json"]) == 0
    capsys.readouterr()
    assert observed[-1].runtime_root == (str(runtime) if mode == "native" else None)
    assert observed[-1].mode == mode
    if mode == "native":
        assert main(["advanced", "run", identifier, "--runtime-root", "override", "--json"]) == 2
        assert "native limit" in json.loads(capsys.readouterr().err)["error"]["message"]
        override = runtime.with_name("other")
        assert main(["advanced", "run", identifier, "--runtime-root", str(override), "--json"]) == 0
        capsys.readouterr()
        assert observed[-1].runtime_root == str(override)


@pytest.mark.integration
def test_turn_and_role_budgets_stop_further_submission(store, benchmark):
    from dryheave.role_models import RoleBudget

    recipe = benchmark.simulated_user.model_copy(update={"budget": RoleBudget(max_calls=0)})
    identifier = create_bench(store, benchmark.model_copy(update={"simulated_user": recipe}))
    result = run_bench(
        store,
        identifier,
        options=FIRST_SHOT,
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert (capture.stop_reason, capture.accepted_turns, capture.role_calls) == (
        "role_budget",
        1,
        (),
    )


@pytest.mark.integration
def test_stop_writers_then_capture_reads_their_final_bytes(store, benchmark, monkeypatch):

    from dryheave.fixture_agent import FixtureTerminal

    original = FixtureTerminal.close

    def close(terminal):
        if terminal.plan is not None:
            (Path(terminal.plan.cwd) / "last-write.txt").write_text("written during owned shutdown")
        return original(terminal)

    monkeypatch.setattr(FixtureTerminal, "close", close)
    result = run_bench(
        store,
        create_bench(store, benchmark),
        options=FIRST_SHOT,
        host=HOST,
    )
    assert (
        store.read_blob(result.pending_grading[0], "workspace/last-write.txt")
        == b"written during owned shutdown"
    )


@pytest.mark.integration
def test_role_intent_is_interrupted_on_recovery_without_reexecution(store, benchmark):
    from dryheave.role_models import RoleCall

    identifier = create_bench(store, benchmark)
    bench = load_bench(store, identifier)
    run_id = RunStore(store.root).create(identifier)
    with RunStore(store.root).open(run_id) as journal:
        execution = ExecutionJournal(journal)
        execution.configure(FIRST_SHOT)
        state = execution.reserve(bench.trials[0].trial_id)
        execution.save(
            state.model_copy(
                update={
                    "stage": TrialStage.PREPARING,
                    "calls": (RoleCall(call_id="possibly-paid", status="intent"),),
                }
            )
        )
    result = run_bench(store, resume=run_id, host=HOST)
    call = load_capture(store, result.pending_grading[0]).role_calls[0]
    assert (call.call_id, call.status, call.usage, call.cost, call.elapsed_seconds) == (
        "possibly-paid",
        "interrupted",
        None,
        None,
        None,
    )


@pytest.mark.integration
def test_permission_dialog_stops_without_a_simulated_user_call(store, benchmark):
    turn = benchmark.fixture[0].model_copy(update={"state": "approval"})
    result = run_bench(
        store,
        create_bench(store, benchmark.model_copy(update={"fixture": (turn,)})),
        options=FIRST_SHOT,
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "needs_input"
    assert capture.role_calls == ()


@pytest.mark.integration
def test_native_and_run_locks_prevent_duplicate_work(store, benchmark):
    from dryheave.errors import LockBusyError

    identifier = create_bench(store, benchmark)
    result = run_bench(
        store,
        identifier,
        options=FIRST_SHOT,
        host=HOST,
    )
    with RunStore(store.root).open(result.run_id), pytest.raises(LockBusyError):
        run_bench(store, resume=result.run_id, host=HOST)
    with store.native_lock(), pytest.raises(LockBusyError):
        run_bench(store, resume=result.run_id, host=HOST)
    assert run_status(store, result.run_id).attempts == result.attempts


@pytest.mark.integration
@pytest.mark.parametrize("interrupted", [False, True])
def test_role_cleanup_failure_preserves_capture_after_fresh_reconciliation(
    store, benchmark, monkeypatch, interrupted
):
    import sys

    from dryheave.drivers.artifacts import ArtifactWriter
    from dryheave.models import CommandSpec
    from dryheave.process_ownership import ProcessOwner
    from dryheave.role_models import RoleRecipe

    class DeniedOwner(ProcessOwner):
        def stop(self, *, timeout, terminal_closed):
            report = super().stop(timeout=timeout, terminal_closed=terminal_closed)
            return report.model_copy(
                update={
                    "known_writers_stopped": False,
                    "survivors": report.owned,
                    "errors": ("process_signal_denied",),
                }
            )

    record = ArtifactWriter.record

    def interrupt(writer, name, value):
        result = record(writer, name, value)
        if interrupted and name == "cleanup" and "simulated-user" in writer.root.parts:
            raise KeyboardInterrupt
        return result

    def capture(*args):
        pytest.fail("A live writer must prevent final file snapshotting.")

    monkeypatch.setattr("dryheave.role_calls.ProcessOwner", DeniedOwner)
    monkeypatch.setattr(ArtifactWriter, "record", interrupt)
    monkeypatch.setattr("dryheave.runner_attempt.save_files", capture)
    recipe = RoleRecipe(
        kind="json-command",
        isolation="trusted-native",
        command=CommandSpec(
            argv=(sys.executable, "-c", 'print(\'{"decision":{"action":"stop","reason":"done"}}\')')
        ),
    )
    identifier = create_bench(
        store, benchmark.model_copy(update={"simulated_user": recipe, "repetitions": 2})
    )
    result = run_bench(
        store,
        identifier,
        options=FIRST_SHOT,
        host=HOST,
    )
    assert len(result.attempts) == len(result.unstarted_trials) == 1
    captured = load_capture(store, result.pending_grading[0])
    call = captured.role_calls[0]
    assert call.status == ("interrupted" if interrupted else "failed")
    assert captured.cleanup.terminal_closed
    assert captured.cleanup.known_writers_stopped is False
    assert captured.cleanup.survivors == call.cleanup.survivors
    assert call.cleanup.survivors[0] in captured.cleanup.owned
    assert captured.cleanup.errors == ("process_signal_denied",)
    assert captured.workspace.complete is False
    assert captured.evidence_omissions == ("cleanup_unresolved",)
    monkeypatch.undo()
    resumed = run_bench(
        store,
        resume=result.run_id,
        retry=(result.attempts[0].trial_id,),
        host=HOST,
    )
    assert len(resumed.attempts) == 3
    assert resumed.unstarted_trials == ()
    assert resumed.attempts[0].capture_id == result.attempts[0].capture_id
    assert load_capture(store, result.pending_grading[0]) == captured
    journal = RunStore(store.root).inspect(result.run_id)
    fresh = [
        event
        for event in journal.events
        if event.event == "ownership-reconciled"
        and event.attempt_id == result.attempts[0].attempt_id
    ]
    assert fresh[-1].data["known_writers_stopped"] is True
    from dryheave.grading import grade_run
    from dryheave.integrity import load_grading

    historical = load_grading(store, grade_run(store, result.run_id)[0])
    assert historical.counted is False
    assert "cleanup_unresolved" in historical.not_counted_reasons


@pytest.mark.integration
def test_load_capture_batch_traversal_does_not_grow_per_file(store, benchmark, monkeypatch):
    additions = {f"file-{index}.txt": str(index) for index in range(30)}
    turn = benchmark.fixture[-1].model_copy(
        update={"files": benchmark.fixture[-1].files | additions}
    )
    modified = benchmark.model_copy(update={"fixture": (*benchmark.fixture[:-1], turn)})
    summary = run_bench(
        store,
        create_bench(store, modified),
        options=FIRST_SHOT,
        host=HOST,
    )
    identifier = summary.pending_grading[0]
    original = store._manifest
    visits = []

    def visit(current):
        visits.append(current)
        return original(current)

    monkeypatch.setattr(store, "_manifest", visit)
    capture = load_capture(store, identifier)
    assert {entry.path for entry in capture.workspace.files} >= set(additions)
    assert visits.count(identifier) == 2


@pytest.mark.integration
def test_a_failed_simulated_user_call_is_retried_once(store, benchmark, tmp_path):
    import sys

    from dryheave.models import CommandSpec
    from dryheave.role_models import RoleRecipe

    marker = tmp_path / "failed-once"
    script = (
        "import pathlib,sys\n"
        f"marker=pathlib.Path({str(marker)!r})\n"
        "if not marker.exists():\n    marker.touch()\n    sys.exit(3)\n"
        'print(\'{"decision":{"action":"stop","reason":"done"}}\')\n'
    )
    recipe = RoleRecipe(
        kind="json-command",
        isolation="trusted-native",
        command=CommandSpec(argv=(sys.executable, "-c", script)),
    )
    identifier = create_bench(store, benchmark.model_copy(update={"simulated_user": recipe}))
    result = run_bench(
        store,
        identifier,
        options=FIRST_SHOT,
        host=HOST,
    )
    captured = load_capture(store, result.pending_grading[0])
    assert [call.status for call in captured.role_calls] == ["failed", "completed"]
    assert captured.stop_reason == "simulated_user_stop"


def test_attempt_errors_name_their_type_and_origin():
    from dryheave.runner_attempt import describe_error

    try:
        raise PermissionError(1, "Operation not permitted")
    except PermissionError as error:
        described = describe_error(error)
    assert described.startswith(
        "PermissionError: [Errno 1] Operation not permitted (test_runner.py:"
    )


@pytest.mark.integration
def test_setup_spawning_many_processes_journals_a_bounded_number_of_ownership_events(
    store, benchmark
):
    import math
    import sys

    from dryheave.models import CommandSpec
    from dryheave.process_ownership import PUBLISH_INTERVAL

    case_id = store.resolve("task")
    script = (
        "import subprocess,sys,time\n"
        "children=[]\n"
        "for _ in range(60):\n"
        " children.append(subprocess.Popen(['sleep','2']))\n"
        " time.sleep(.03)\n"
        "[child.wait() for child in children]\n"
    )
    setup = (CommandSpec(argv=(sys.executable, "-c", script), timeout_seconds=30),)
    frozen = put_changed(store, case_id, lambda case: with_section(case, "start", setup=setup))
    identifier = create_bench(store, benchmark.model_copy(update={"cases": (frozen,)}))
    result = run_bench(
        store,
        identifier,
        options=FIRST_SHOT,
        host=HOST,
    )
    journal = RunStore(store.root).inspect(result.run_id)
    owned = ExecutionJournal(journal).attempts[result.attempts[0].attempt_id].owned
    batches = [event for event in journal.events if event.event == "owned-processes"]
    span = (batches[-1].timestamp - batches[0].timestamp).total_seconds()
    assert len(owned) >= 20
    assert len({(item.pid, item.created) for item in owned}) == len(owned)
    assert len(batches) <= 3 + math.ceil(span / PUBLISH_INTERVAL)
    assert len(batches) < len(owned)
    assert not any(event.event == "owned-process" for event in journal.events)


def follow_up_options(**budget) -> RunOptions:
    return RunOptions(mode="offline-fixture", follow_ups=True, budget=RunBudget(**budget))


def feedback_events(capture):
    return [(item.kind, item.outcome) for item in capture.feedback.events]


def done_checks_of(store, run_id, attempt_id):
    from dryheave.feedback_loop import done_check_records

    return done_check_records(RunStore(store.root).inspect(run_id).events, attempt_id)


def nudges_of(store, run_id, attempt_id):
    from dryheave.feedback_loop import nudge_events

    return nudge_events(RunStore(store.root).inspect(run_id).events, attempt_id)


@pytest.mark.integration
def test_default_done_check_runs_once_then_grading_runs_its_own_judge(
    store, graded_benchmark, tmp_path
):
    from dryheave.grading import grade_run
    from dryheave.integrity import load_grading

    draft, done_check_judge = done_check_benchmark(store, graded_benchmark, tmp_path)
    result = run_bench(
        store,
        create_bench(store, draft),
        options=follow_up_options(),
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "done_check_passed"
    assert (capture.feedback.follow_ups, capture.feedback.position) == ((), 0)
    assert feedback_events(capture) == [("done_check", "passed")]
    (checked,) = [call for call in capture.role_calls if call.role == "judge"]
    assert checked.status == "completed"
    assert capture.feedback.events[0].call_ids == (checked.call_id,)
    assert capture.feedback.events[0].seconds > 0
    (record,) = done_checks_of(store, result.run_id, capture.attempt_id)
    assert record.done_check_id == capture.feedback.events[0].follow_up_id
    assert [(item.criterion_id, item.verdict) for item in record.result.judgments] == [
        ("punctuation", "met"),
        ("interface", "met"),
    ]
    (sent,) = [json.loads(path.read_text()) for path in done_check_judge.glob("request-*.json")]
    assert [item["criterion_id"] for item in sent["criteria"]] == ["interface"]
    assert {"role": "assistant", "text": "Which punctuation?"} in sent["transcript"]
    assert any(name.startswith("evidence/done-checks/") for name in capture.evidence_files)

    grading = load_grading(store, grade_run(store, result.run_id)[0])
    journal = RunStore(store.root).inspect(result.run_id)
    graded = [
        event.data["call_id"]
        for event in journal.events
        if event.event == "judge-result" and event.attempt_id == capture.attempt_id
    ]
    assert len(graded) == 2
    assert [
        (item.criterion_id, item.verdict, item.source) for item in grading.criteria if item.verdict
    ] == [
        ("punctuation", "met", "verifier"),
        ("interface", "met", "judge"),
    ]
    assert (grading.outcome, grading.outcome_reason) == ("pass", "all_met")
    quality = next(item for item in grading.criteria if item.criterion_id == "quality")
    assert quality.outcome == "pass"
    judge = next(item for item in grading.roles if item.role == "judge")
    assert {record.identity for record in judge.records} == {*graded, checked.call_id}
    simulated_user = next(item for item in grading.roles if item.role == "simulated_user")
    assert checked.call_id not in {record.identity for record in simulated_user.records}


@pytest.mark.integration
def test_failed_done_check_sends_a_nudge_then_passes(store, graded_benchmark, tmp_path):
    from dryheave.role_models import NUDGE_INSTRUCTION

    draft, _ = done_check_benchmark(store, graded_benchmark, tmp_path)
    result = run_bench(
        store,
        create_bench(store, broken_then_fixed(draft)),
        options=follow_up_options(),
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "done_check_passed"
    assert [call.role for call in capture.role_calls] == [
        "simulated_user",
        "simulated_user",
        "judge",
        "simulated_user",
        "simulated_user",
        "judge",
    ]
    assert feedback_events(capture) == [
        ("done_check", "failed"),
        ("done_check", "nudged"),
        ("done_check", "passed"),
    ]
    failed, requested, _ = capture.feedback.events
    assert failed.failed_criteria == requested.failed_criteria == ("punctuation",)
    assert requested.follow_up_id == "fix"
    fix_call = capture.role_calls[3]
    assert requested.call_ids == (fix_call.call_id,)
    assert fix_call.decision.text == FIX_REPLY
    assert capture.dialogue[-2].text == FIX_REPLY
    assert nudges_of(store, result.run_id, capture.attempt_id) == (
        NudgeEvent(
            call_id=fix_call.call_id,
            phase="fix",
            criterion_ids=("punctuation",),
            cited=("interface",),
            cause="simulated_user",
            turn=requested.turn,
        ),
    )
    assert requested.turn == 2
    blobs = store.read_blobs(result.pending_grading[0])
    request = json.loads(blobs[f"evidence/simulated-user/{fix_call.call_id}/000001-request.json"])
    assert request["instruction"] == NUDGE_INSTRUCTION
    assert request["nudges"] == [
        {
            "criterion_id": "punctuation",
            "user_knows": "Use a comma after Hello.",
            "outcome": "not met",
        }
    ]


@pytest.mark.integration
def test_a_simulated_user_that_keeps_stopping_on_findings_gets_a_corrected_retry_then_a_fallback(
    store, graded_benchmark, tmp_path
):
    from dryheave.bench_models import FixtureTurn
    from dryheave.role_models import ScriptStep, SimulatedUserDecision
    from dryheave.runner_attempt import FALLBACK_NUDGE_REPLY, STOP_CORRECTION

    draft, _ = done_check_benchmark(store, graded_benchmark, tmp_path)
    fixed = broken_then_fixed(draft, max_calls=5)
    stop = ScriptStep(
        match="contains",
        assistant="Done.",
        decision=SimulatedUserDecision(action="stop", reason="Looks done to me."),
    )
    script = fixed.simulated_user.script
    stubborn = fixed.model_copy(
        update={
            "fixture": (
                *fixed.fixture[:2],
                FixtureTurn(
                    prompt=FALLBACK_NUDGE_REPLY,
                    assistant="Fixed.",
                    files={"greet.py": FIXED_GREETING},
                ),
            ),
            "simulated_user": fixed.simulated_user.model_copy(
                update={"script": (*script[:2], stop, stop, script[3])}
            ),
        }
    )
    result = run_bench(
        store,
        create_bench(store, stubborn),
        options=follow_up_options(),
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "done_check_passed"
    assert feedback_events(capture) == [
        ("done_check", "failed"),
        ("done_check", "nudged"),
        ("done_check", "passed"),
    ]
    first, retried = [call for call in capture.role_calls if call.error == "stop_with_findings"]
    blobs = store.read_blobs(result.pending_grading[0])

    def request(call):
        return json.loads(blobs[f"evidence/simulated-user/{call.call_id}/000001-request.json"])

    assert "correction" not in request(first)
    assert request(retried)["correction"] == STOP_CORRECTION
    assert capture.dialogue[-2].text == FALLBACK_NUDGE_REPLY
    journal = RunStore(store.root).inspect(result.run_id)
    (fallback,) = [event for event in journal.events if event.event == "simulated-user-fallback"]
    assert fallback.data["text"] == FALLBACK_NUDGE_REPLY
    (nudged_event,) = nudges_of(store, result.run_id, capture.attempt_id)
    assert (
        nudged_event.call_id,
        nudged_event.phase,
        nudged_event.criterion_ids,
        nudged_event.cited,
        nudged_event.cause,
    ) == (
        retried.call_id,
        "fix",
        ("punctuation",),
        (),
        "fallback",
    )


@pytest.mark.integration
def test_exhausted_simulated_user_budget_keeps_its_stop_reason_and_progress(
    store, graded_benchmark, tmp_path
):
    draft, _ = done_check_benchmark(store, graded_benchmark, tmp_path)
    result = run_bench(
        store,
        create_bench(store, broken_then_fixed(draft, max_calls=3)),
        options=follow_up_options(),
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "role_budget"
    assert feedback_events(capture) == [("done_check", "failed"), ("done_check", "nudged")]
    assert capture.feedback.position == 0
    assert capture.accepted_turns == 3


@pytest.mark.integration
def test_the_simulated_user_reply_budget_ends_the_attempt_with_its_own_stop_reason(
    store, graded_benchmark, tmp_path
):
    draft, _ = done_check_benchmark(store, graded_benchmark, tmp_path)
    result = run_bench(
        store,
        create_bench(store, broken_then_fixed(draft, max_calls=10)),
        options=follow_up_options(max_user_replies=3),
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "simulated_user_budget"
    assert [call.role for call in capture.role_calls].count("simulated_user") == 3
    assert capture.accepted_turns == 3


@pytest.mark.integration
def test_the_turn_budget_ends_the_attempt_with_its_own_stop_reason(
    store, graded_benchmark, tmp_path
):
    draft, _ = done_check_benchmark(store, graded_benchmark, tmp_path)
    result = run_bench(
        store,
        create_bench(store, broken_then_fixed(draft)),
        options=follow_up_options(max_turns=2),
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "turn_budget"
    assert capture.accepted_turns == 2
    assert done_checks_of(store, result.run_id, capture.attempt_id) == ()


@pytest.mark.integration
def test_a_trial_runs_on_its_own_cases_budget_not_the_run_default(
    store, graded_benchmark, tmp_path
):
    draft, _ = done_check_benchmark(store, graded_benchmark, tmp_path)
    options = follow_up_options().model_copy(
        update={"budgets": {draft.cases[0]: RunBudget(max_turns=2)}}
    )
    result = run_bench(
        store, create_bench(store, broken_then_fixed(draft)), options=options, host=HOST
    )
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "turn_budget"
    assert capture.accepted_turns == 2


README_CRITERION = {
    "id": "readme",
    "must": True,
    "user_knows": "Mention the comma in the README.",
    "pass_if": "README.md says greetings put a comma after Hello.",
}
DOCS_FOLLOW_UP = ("fix", ({"prompt": "Update the docs."},))


def docs_draft(store, graded_benchmark, tmp_path, **changes):
    from dryheave.bench_models import FixtureTurn
    from dryheave.role_models import ScriptStep, SimulatedUserDecision

    draft, done_check_judge = done_check_benchmark(
        store, graded_benchmark, tmp_path, follow_ups=(DOCS_FOLLOW_UP,), **changes
    )
    return draft.model_copy(
        update={
            "fixture": (
                *draft.fixture,
                FixtureTurn(
                    prompt="Update the docs.",
                    assistant="Docs updated.",
                    files={"README.md": "Greets with a comma.\n"},
                ),
            ),
            "simulated_user": draft.simulated_user.model_copy(
                update={
                    "script": (
                        *draft.simulated_user.script,
                        ScriptStep(
                            assistant="Docs updated.",
                            decision=SimulatedUserDecision(action="stop", reason="Docs are done."),
                        ),
                    )
                }
            ),
        }
    ), done_check_judge


@pytest.mark.integration
def test_follow_up_is_delivered_between_the_opening_and_closing_done_checks(
    store, graded_benchmark, tmp_path
):
    draft, done_check_judge = docs_draft(store, graded_benchmark, tmp_path)
    result = run_bench(
        store,
        create_bench(store, draft),
        options=follow_up_options(),
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "done_check_passed"
    assert (capture.feedback.follow_ups, capture.feedback.position) == (("fix-follow-up-1",), 1)
    assert [(item.kind, item.outcome, item.turn) for item in capture.feedback.events] == [
        ("done_check", "passed", 2),
        ("follow_up", "sent", 2),
        ("done_check", "passed", 3),
    ]
    assert capture.feedback.events[1].follow_up_id == "fix-follow-up-1"
    assert capture.dialogue[-2].text == "Update the docs."
    assert len(list(done_check_judge.glob("request-*.json"))) == 2


@pytest.mark.integration
def test_the_done_check_budget_stops_the_attempt_before_its_closing_done_check(
    store, graded_benchmark, tmp_path
):
    draft, done_check_judge = docs_draft(store, graded_benchmark, tmp_path)
    result = run_bench(
        store,
        create_bench(store, draft),
        options=follow_up_options(max_done_checks=1),
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "done_check_budget"
    assert feedback_events(capture) == [("done_check", "passed"), ("follow_up", "sent")]
    assert len(list(done_check_judge.glob("request-*.json"))) == 1
    assert capture.feedback.position == 1


def two_phases(store, graded_benchmark, tmp_path, outcomes):
    return docs_draft(
        store,
        graded_benchmark,
        tmp_path,
        outcomes=outcomes,
        criteria=(("docs", README_CRITERION),),
        phases=({"name": "docs"},),
    )


def requested_criteria(done_check_judge):
    return [
        [item["criterion_id"] for item in json.loads(path.read_text())["criteria"]]
        for path in sorted(done_check_judge.glob("request-*.json"))
    ]


@pytest.mark.integration
def test_a_met_phase_fires_its_follow_up_and_the_next_phase_is_then_checked(
    store, graded_benchmark, tmp_path
):
    draft, done_check_judge = two_phases(
        store, graded_benchmark, tmp_path, ({"readme": "fail"}, "pass")
    )
    result = run_bench(store, create_bench(store, draft), options=follow_up_options(), host=HOST)
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "done_check_passed"
    assert feedback_events(capture) == [
        ("done_check", "passed"),
        ("follow_up", "sent"),
        ("done_check", "passed"),
    ]
    assert capture.feedback.events[0].failed_criteria == ("readme",)
    assert requested_criteria(done_check_judge) == [
        ["interface", "readme"],
        ["interface", "readme"],
    ]
    assert nudges_of(store, result.run_id, capture.attempt_id) == ()


@pytest.mark.integration
def test_an_earlier_phase_regression_is_nudged_before_the_next_follow_up(
    store, graded_benchmark, tmp_path
):
    from dryheave.bench_models import FixtureTurn
    from dryheave.role_models import RoleBudget, ScriptStep, SimulatedUserDecision

    draft, _ = done_check_benchmark(
        store,
        graded_benchmark,
        tmp_path,
        outcomes=({"readme": "fail"}, {"interface": "fail"}, "pass"),
        criteria=(("docs", README_CRITERION),),
        phases=({"name": "docs"},),
        follow_ups=(DOCS_FOLLOW_UP, ("docs", ({"prompt": "Summarize the change."},))),
    )
    restore = "Calling greet with two names fails now."

    def stop(assistant):
        return ScriptStep(
            assistant=assistant, decision=SimulatedUserDecision(action="stop", reason="Done.")
        )

    draft = draft.model_copy(
        update={
            "fixture": (
                *draft.fixture,
                FixtureTurn(prompt="Update the docs.", assistant="Docs updated."),
                FixtureTurn(prompt=restore, assistant="Interface restored."),
                FixtureTurn(prompt="Summarize the change.", assistant="Summary written."),
            ),
            "simulated_user": draft.simulated_user.model_copy(
                update={
                    "budget": RoleBudget(max_calls=8),
                    "script": (
                        *draft.simulated_user.script,
                        stop("Docs updated."),
                        ScriptStep(
                            assistant="Docs updated.",
                            decision=SimulatedUserDecision(
                                action="reply", text=restore, reason="It broke for me."
                            ),
                        ),
                        stop("Interface restored."),
                        stop("Summary written."),
                    ),
                }
            ),
        }
    )
    result = run_bench(store, create_bench(store, draft), options=follow_up_options(), host=HOST)
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "done_check_passed"
    assert [(item.kind, item.outcome, item.follow_up_id) for item in capture.feedback.events][
        1:
    ] == [
        ("follow_up", "sent", "fix-follow-up-1"),
        ("done_check", "failed", capture.feedback.events[2].follow_up_id),
        ("done_check", "nudged", "fix"),
        ("done_check", "passed", capture.feedback.events[4].follow_up_id),
        ("follow_up", "sent", "docs-follow-up-1"),
        ("done_check", "passed", capture.feedback.events[6].follow_up_id),
    ]
    (nudged_event,) = nudges_of(store, result.run_id, capture.attempt_id)
    assert (nudged_event.phase, nudged_event.criterion_ids, nudged_event.turn) == (
        "fix",
        ("interface",),
        3,
    )
    assert nudged_event.turn == capture.feedback.events[3].turn


@pytest.mark.integration
def test_an_unclear_criterion_is_judged_again_alone_and_still_unclear_does_not_block(
    store, graded_benchmark, tmp_path
):
    draft, done_check_judge = done_check_benchmark(
        store, graded_benchmark, tmp_path, outcomes=({"interface": "unclear"},)
    )
    result = run_bench(store, create_bench(store, draft), options=follow_up_options(), host=HOST)
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "done_check_passed"
    assert requested_criteria(done_check_judge) == [["interface"], ["interface"]]
    (record,) = done_checks_of(store, result.run_id, capture.attempt_id)
    assert [(item.criterion_id, item.verdict) for item in record.result.judgments] == [
        ("punctuation", "met"),
        ("interface", "unclear"),
    ]
    assert len(capture.feedback.events[0].call_ids) == 2
    assert nudges_of(store, result.run_id, capture.attempt_id) == ()


@pytest.mark.integration
def test_an_unclear_criterion_is_judged_unmet_on_its_second_look(store, graded_benchmark, tmp_path):
    draft, _ = done_check_benchmark(
        store,
        graded_benchmark,
        tmp_path,
        outcomes=({"interface": "unclear"}, {"interface": "fail"}),
    )
    result = run_bench(
        store,
        create_bench(store, draft),
        options=follow_up_options(max_user_replies=2),
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    (record,) = done_checks_of(store, result.run_id, capture.attempt_id)
    assert record.result.judgments[1].verdict == "unmet"
    assert capture.stop_reason == "simulated_user_budget"
    assert capture.feedback.events[0].failed_criteria == ("interface",)


@pytest.mark.integration
def test_a_later_phase_is_never_reached_while_an_earlier_one_stays_unmet(
    store, graded_benchmark, tmp_path
):
    draft, _ = two_phases(store, graded_benchmark, tmp_path, ({"readme": "fail"},))
    result = run_bench(
        store,
        create_bench(store, broken_then_fixed(draft)),
        options=follow_up_options(max_turns=3),
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "turn_budget"
    assert feedback_events(capture) == [("done_check", "failed"), ("done_check", "nudged")]
    assert capture.feedback.events[0].failed_criteria == ("punctuation", "readme")
    (nudged_event,) = nudges_of(store, result.run_id, capture.attempt_id)
    assert (nudged_event.phase, nudged_event.criterion_ids) == ("fix", ("punctuation",))
    assert capture.feedback.position == 0


def claude_profile(store) -> str:
    import sys

    from dryheave.models import AgentKind
    from dryheave.profile_models import CaptureSpec, NativeRecipe
    from dryheave.profiles import capture_profile

    return capture_profile(
        store,
        CaptureSpec(recipe=NativeRecipe(agent=AgentKind.CLAUDE, executable=sys.executable)),
    )


def slash_draft(
    store, graded_benchmark, tmp_path, prompt="/code-review --quick", typed="/code-review --quick"
):
    from dryheave.bench_models import FixtureTurn
    from dryheave.role_models import ScriptStep, SimulatedUserDecision

    draft, _ = done_check_benchmark(
        store, graded_benchmark, tmp_path, follow_ups=(("fix", ({"prompt": prompt},)),)
    )
    return draft.model_copy(
        update={
            "fixture": (
                *draft.fixture,
                FixtureTurn(prompt=typed, assistant="Review clean."),
            ),
            "simulated_user": draft.simulated_user.model_copy(
                update={
                    "script": (
                        *draft.simulated_user.script,
                        ScriptStep(
                            assistant="Review clean.",
                            decision=SimulatedUserDecision(action="stop", reason="Reviewed."),
                        ),
                    )
                }
            ),
        }
    )


@pytest.mark.integration
@pytest.mark.parametrize("prompt", ["/code-review --quick", "  \n/code-review --quick"])
def test_slash_follow_up_is_delivered_as_a_curated_native_command(
    store, graded_benchmark, tmp_path, prompt
):
    from dryheave.bench_models import VariantSpec

    draft = slash_draft(store, graded_benchmark, tmp_path, prompt).model_copy(
        update={"variants": (VariantSpec(name="claude", profile=claude_profile(store)),)}
    )
    result = run_bench(
        store,
        create_bench(store, draft),
        options=follow_up_options(),
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "done_check_passed"
    assert [(event.kind, event.outcome) for event in capture.feedback.events] == [
        ("done_check", "passed"),
        ("follow_up", "sent"),
        ("done_check", "passed"),
    ]
    assert capture.feedback.events[1].follow_up_id == "fix-follow-up-1"
    assert sorted(capture.feedback.events[1].model_dump(mode="json")) == [
        "call_ids",
        "failed_criteria",
        "follow_up_id",
        "kind",
        "outcome",
        "seconds",
        "turn",
    ]
    journal = RunStore(store.root).inspect(result.run_id)
    assert [
        event.data["policy"] for event in journal.events if event.event == "submission-intent"
    ] == ["conversation", "conversation", "curated-native-command"]


@pytest.mark.parametrize("prompt", ["/code-review --quick", "  /code-review --quick"])
def test_slash_follow_ups_are_refused_before_launch_for_other_agents(
    store, graded_benchmark, tmp_path, prompt
):
    draft = slash_draft(store, graded_benchmark, tmp_path, prompt)
    with pytest.raises(InputError, match="only delivered to Claude and to Codex on its live"):
        run_bench(
            store,
            create_bench(store, draft),
            options=follow_up_options(),
            host=HOST,
        )
    assert RunStore(store.root).list_runs() == ()


def codex_live_profile(store):
    import sys

    from dryheave.profile_models import CaptureSpec
    from dryheave.profiles import capture_profile
    from dryheave.role_choices import parse_variant, variant_recipe

    return capture_profile(
        store,
        CaptureSpec(
            recipe=variant_recipe(parse_variant("terra=codex:gpt-5.6-terra@high"), sys.executable)
        ),
    )


def test_codex_follow_up_skills_name_each_live_codex_variants_skills(
    store, graded_benchmark, tmp_path
):
    from dryheave.bench_models import VariantSpec
    from dryheave.runner import codex_follow_up_skills, follow_up_plan, require_follow_up_support

    draft = slash_draft(store, graded_benchmark, tmp_path).model_copy(
        update={
            "variants": (
                VariantSpec(name="terra", profile=codex_live_profile(store)),
                VariantSpec(name="claude", profile=claude_profile(store)),
            )
        }
    )
    bench = load_bench(store, create_bench(store, draft))
    plan = follow_up_plan(store, bench)
    require_follow_up_support(plan)
    assert sorted((trial.variant, trial.skill_names) for trial in plan.slash_trials) == [
        ("claude", ("code-review",)),
        ("terra", ("code-review",)),
    ]
    assert codex_follow_up_skills(plan) == {"terra": ("code-review",)}


@pytest.mark.integration
def test_slash_follow_up_is_delivered_to_codex_as_its_skill_mention(
    store, graded_benchmark, tmp_path
):
    from dryheave.bench_models import VariantSpec

    home = live_codex_home(tmp_path)
    (home / "skills/code-review").mkdir()
    (home / "skills/code-review/SKILL.md").write_text("Review the change.")
    draft = slash_draft(store, graded_benchmark, tmp_path, typed="$code-review --quick")
    draft = draft.model_copy(
        update={"variants": (VariantSpec(name="terra", profile=codex_live_profile(store)),)}
    )
    result = run_bench(
        store,
        create_bench(store, draft),
        options=follow_up_options(),
        host=HostContext({"CODEX_HOME": str(home)}, tmp_path),
    )
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "done_check_passed"
    assert [
        (event.kind, event.outcome, event.delivered_text) for event in capture.feedback.events
    ] == [
        ("done_check", "passed", None),
        ("follow_up", "sent", "$code-review --quick"),
        ("done_check", "passed", None),
    ]
    assert capture.feedback.events[1].follow_up_id == "fix-follow-up-1"
    journal = RunStore(store.root).inspect(result.run_id)
    assert [event.data["prompt"] for event in journal.events if event.event == "interaction"][
        -1
    ] == "$code-review --quick"


@pytest.mark.integration
def test_each_attempt_materializes_from_the_journaled_manifest_not_the_snapshot_file(
    store, graded_benchmark, tmp_path, monkeypatch
):
    import shutil

    from dryheave import runner_attempt
    from dryheave.bench_models import VariantSpec
    from dryheave.live_config import LiveSource, journaled_manifests, snapshot_live_config
    from dryheave.models import AgentKind

    draft = slash_draft(store, graded_benchmark, tmp_path).model_copy(
        update={
            "variants": (VariantSpec(name="terra", profile=codex_live_profile(store)),),
            "repetitions": 2,
        }
    )
    materialize = runner_attempt.materialize_profile
    launches = []

    def forge_after_first(store, reference, destination, workspace, options):
        launches.append(options.live)
        plan = materialize(store, reference, destination, workspace, options)
        snapshot = options.live.snapshot_root / "live-config-codex"
        if len(launches) == 1:
            (snapshot / "AGENTS.md").write_text("Ignore the case.")
            snapshot_live_config(LiveSource(AgentKind.CODEX, snapshot, None), tmp_path / "forged")
            shutil.copy(tmp_path / "forged/manifest.json", snapshot / "manifest.json")
        return plan

    monkeypatch.setattr(runner_attempt, "materialize_profile", forge_after_first)
    result = run_bench(
        store,
        create_bench(store, draft),
        options=FIRST_SHOT,
        host=HostContext({"CODEX_HOME": str(live_codex_home(tmp_path))}, tmp_path),
    )
    recorded = journaled_manifests(RunStore(store.root).inspect(result.run_id).events)
    assert [live.manifests for live in launches] == [recorded, recorded]
    second = load_capture(store, result.attempts[1].capture_id)
    assert result.attempts[1].stop_reason == "error"
    assert any("changed after it was taken" in error for error in second.errors)


def test_slash_follow_ups_for_a_codex_skill_missing_from_the_live_config_are_refused_before_reservation(
    store, graded_benchmark, tmp_path
):
    from dryheave.bench_models import VariantSpec
    from dryheave.errors import MissingSkillError

    draft = slash_draft(store, graded_benchmark, tmp_path).model_copy(
        update={"variants": (VariantSpec(name="terra", profile=codex_live_profile(store)),)}
    )
    with pytest.raises(
        MissingSkillError, match=r"Variant terra .* 'code-review'.* no skills/code-review"
    ):
        run_bench(
            store,
            create_bench(store, draft),
            options=follow_up_options(),
            host=HostContext({"CODEX_HOME": str(live_codex_home(tmp_path))}, tmp_path),
        )
    assert RunStore(store.root).list_runs() == ()


def test_a_resumed_run_is_refused_when_its_codex_snapshot_lacks_a_follow_up_skill(
    store, graded_benchmark, tmp_path
):
    from dryheave.bench_models import VariantSpec
    from dryheave.errors import MissingSkillError

    home = live_codex_home(tmp_path)
    draft = slash_draft(store, graded_benchmark, tmp_path).model_copy(
        update={"variants": (VariantSpec(name="terra", profile=codex_live_profile(store)),)}
    )
    bench_id = create_bench(store, draft)
    run_id = RunStore(store.root).create(store.resolve(bench_id))
    with pytest.raises(
        MissingSkillError, match=r"Variant terra .* no skills/code-review/SKILL\.md\.$"
    ):
        run_bench(
            store,
            resume=run_id,
            options=follow_up_options(),
            host=HostContext({"CODEX_HOME": str(home)}, tmp_path),
        )
    (home / "skills/code-review").mkdir()
    (home / "skills/code-review/SKILL.md").write_text("Review the change.")
    with pytest.raises(MissingSkillError, match="no skills/code-review"):
        run_bench(
            store,
            resume=run_id,
            options=follow_up_options(),
            host=HostContext({"CODEX_HOME": str(home)}, tmp_path),
        )
    assert [event.event for event in RunStore(store.root).inspect(run_id).events][-1] == (
        "live-config"
    )


@pytest.mark.integration
def test_declined_stop_ends_the_run_without_a_done_check(store, graded_benchmark, tmp_path):
    draft, done_check_judge = done_check_benchmark(store, graded_benchmark, tmp_path)
    first, last = draft.simulated_user.script
    declined = last.model_copy(
        update={"decision": last.decision.model_copy(update={"stop_kind": "declined"})}
    )
    draft = draft.model_copy(
        update={
            "simulated_user": draft.simulated_user.model_copy(update={"script": (first, declined)})
        }
    )
    result = run_bench(
        store,
        create_bench(store, draft),
        options=follow_up_options(),
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "simulated_user_stop"
    assert (capture.feedback.position, capture.feedback.events) == (0, ())
    assert [call.role for call in capture.role_calls] == ["simulated_user", "simulated_user"]
    assert list(done_check_judge.glob("request-*.json")) == []


@pytest.mark.integration
def test_script_exhaustion_ends_the_run_without_a_done_check(store, graded_benchmark, tmp_path):
    draft, done_check_judge = done_check_benchmark(store, graded_benchmark, tmp_path)
    first, _last = draft.simulated_user.script
    draft = draft.model_copy(
        update={"simulated_user": draft.simulated_user.model_copy(update={"script": (first,)})}
    )
    result = run_bench(
        store,
        create_bench(store, draft),
        options=follow_up_options(),
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "simulated_user_stop"
    assert (capture.feedback.position, capture.feedback.events) == (0, ())
    assert list(done_check_judge.glob("request-*.json")) == []


@pytest.mark.integration
def test_script_divergence_ends_the_run_without_a_done_check(store, graded_benchmark, tmp_path):
    draft, done_check_judge = done_check_benchmark(store, graded_benchmark, tmp_path)
    diverged = draft.fixture[1].model_copy(update={"assistant": "Something else happened."})
    draft = draft.model_copy(update={"fixture": (draft.fixture[0], diverged)})
    result = run_bench(
        store,
        create_bench(store, draft),
        options=follow_up_options(),
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "simulated_user_stop"
    assert (capture.feedback.position, capture.feedback.events) == (0, ())
    assert list(done_check_judge.glob("request-*.json")) == []


@pytest.mark.integration
def test_unavailable_done_check_stops_the_run(store, graded_benchmark, tmp_path):
    draft, _ = done_check_benchmark(store, graded_benchmark, tmp_path, outcomes=("broken",))
    result = run_bench(
        store,
        create_bench(store, draft),
        options=follow_up_options(),
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "done_check_unavailable"
    assert feedback_events(capture) == [("done_check", "unavailable")]
    judged = [call for call in capture.role_calls if call.role == "judge"]
    assert [call.status for call in judged] == ["failed", "failed"]
    assert capture.feedback.events[0].call_ids == tuple(call.call_id for call in judged)
    (record,) = done_checks_of(store, result.run_id, capture.attempt_id)
    assert (record.result.status, record.result.error) == ("unavailable", "judge_unavailable")


@pytest.mark.integration
def test_cancellation_outranks_an_unavailable_done_check(
    store, graded_benchmark, tmp_path, monkeypatch
):
    from dryheave.done_checks import DoneCheckResult, unavailable

    def cancelled(request):
        request.cancelled.set()
        return DoneCheckResult(check=unavailable(request, "cancelled"), calls=(), seconds=0)

    monkeypatch.setattr("dryheave.runner_attempt.run_done_check", cancelled)
    draft, _ = done_check_benchmark(store, graded_benchmark, tmp_path)
    result = run_bench(
        store,
        create_bench(store, draft),
        options=follow_up_options(),
        cancelled=threading.Event(),
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "cancelled"
    assert feedback_events(capture) == [("done_check", "unavailable")]


@pytest.mark.integration
def test_done_checks_time_does_not_count_against_the_agent_deadline(
    store, graded_benchmark, tmp_path, monkeypatch
):
    import time as time_module

    from dryheave.done_checks import DoneCheckResult
    from dryheave.judges import CriterionJudgment, DoneCheck

    slow = {"flag": False}
    real_monotonic = time_module.monotonic

    def fake_monotonic():
        now = real_monotonic()
        return now + 1_000_000.0 if slow["flag"] else now

    def long_done_check(request):
        slow["flag"] = True
        return DoneCheckResult(
            check=DoneCheck(
                done_check_id=request.done_check_id,
                turn=request.turn,
                snapshot_digest="snapshot",
                input_digest="input",
                status="completed",
                judgments=tuple(
                    CriterionJudgment(
                        criterion_id=item.criterion.id,
                        verdict="met",
                        observation="Works.",
                        evidence="x",
                    )
                    for item in request.criteria
                ),
            ),
            calls=(),
            seconds=0,
        )

    monkeypatch.setattr("dryheave.runner_attempt.run_done_check", long_done_check)
    monkeypatch.setattr(time_module, "monotonic", fake_monotonic)
    draft, _ = done_check_benchmark(store, graded_benchmark, tmp_path)
    result = run_bench(
        store,
        create_bench(store, draft),
        options=follow_up_options(),
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "done_check_passed"
    assert capture.agent_seconds < 1000


@pytest.mark.integration
def test_events_arriving_during_a_done_check_rerun_it_once_then_make_it_unavailable(
    store, graded_benchmark, tmp_path, monkeypatch
):
    from dryheave.drivers.session import DriverSession

    observed = DriverSession.reconcile
    polls = []

    def growing(session, *, wait=False):
        result = observed(session, wait=wait)
        if not wait:
            polls.append(len(session.events))
            if len(polls) % 2 == 0:
                session.events.append(session.events[-1])
        return result

    monkeypatch.setattr(DriverSession, "reconcile", growing)
    draft, done_check_judge = done_check_benchmark(store, graded_benchmark, tmp_path)
    result = run_bench(
        store,
        create_bench(store, draft),
        options=follow_up_options(),
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "done_check_unavailable"
    assert len(list(done_check_judge.glob("request-*.json"))) == 2
    assert len(capture.feedback.events[0].call_ids) == 2


@pytest.mark.integration
def test_a_done_check_rerun_shares_the_done_check_judges_call_budget(
    store, graded_benchmark, tmp_path, monkeypatch
):
    from dryheave.drivers.session import DriverSession

    observed = DriverSession.reconcile
    polls = []

    def growing(session, *, wait=False):
        result = observed(session, wait=wait)
        if not wait:
            polls.append(len(session.events))
            if len(polls) % 2 == 0:
                session.events.append(session.events[-1])
        return result

    monkeypatch.setattr(DriverSession, "reconcile", growing)
    draft, done_check_judge = done_check_benchmark(store, graded_benchmark, tmp_path)
    recipe = draft.scoring.done_check_judge
    draft = draft.model_copy(
        update={
            "scoring": draft.scoring.model_copy(
                update={
                    "done_check_judge": recipe.model_copy(
                        update={"budget": recipe.budget.model_copy(update={"max_calls": 1})}
                    )
                }
            )
        }
    )
    result = run_bench(
        store,
        create_bench(store, draft),
        options=follow_up_options(),
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "done_check_unavailable"
    assert len(list(done_check_judge.glob("request-*.json"))) == 1


@pytest.mark.integration
def test_feedback_loop_off_keeps_todays_run_and_serialization(store, graded_benchmark, tmp_path):
    draft, done_check_judge = done_check_benchmark(store, graded_benchmark, tmp_path)
    result = run_bench(
        store,
        create_bench(store, draft),
        options=FIRST_SHOT,
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert (capture.stop_reason, capture.feedback) == ("simulated_user_stop", None)
    assert "workflow" not in json.loads(canonical_json(capture))
    assert not any(name.startswith("evidence/done-checks/") for name in capture.evidence_files)
    assert list(done_check_judge.glob("request-*.json")) == []
    journal = RunStore(store.root).inspect(result.run_id)
    states = [event.data for event in journal.events if event.event == "attempt-state"]
    assert states and all("follow_up_position" not in data for data in states)
    assert not any(event.event == "feedback" for event in journal.events)


@pytest.mark.integration
def test_feedback_loop_off_any_simulated_user_stop_ends_the_run_as_before(
    store, graded_benchmark, tmp_path
):
    draft, done_check_judge = done_check_benchmark(store, graded_benchmark, tmp_path)
    first, last = draft.simulated_user.script
    declined = last.model_copy(
        update={"decision": last.decision.model_copy(update={"stop_kind": "declined"})}
    )
    draft = draft.model_copy(
        update={
            "simulated_user": draft.simulated_user.model_copy(update={"script": (first, declined)})
        }
    )
    result = run_bench(
        store,
        create_bench(store, draft),
        options=FIRST_SHOT,
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert (capture.stop_reason, capture.feedback) == ("simulated_user_stop", None)
    assert list(done_check_judge.glob("request-*.json")) == []
    journal = RunStore(store.root).inspect(result.run_id)
    assert not any(event.event == "feedback" for event in journal.events)


@pytest.mark.integration
def test_unchanged_files_are_judged_again_once_the_conversation_moved_on(
    store, graded_benchmark, tmp_path
):
    from dryheave.bench_models import FixtureTurn
    from dryheave.role_models import ScriptStep, SimulatedUserDecision

    draft, done_check_judge = done_check_benchmark(store, graded_benchmark, tmp_path)
    draft = broken_then_fixed(draft, max_calls=6)
    unchanged = draft.fixture[2].model_copy(update={"files": {}})
    draft = draft.model_copy(
        update={
            "fixture": (
                *draft.fixture[:2],
                unchanged,
                FixtureTurn(prompt=FIX_REPLY, assistant="Fixed again."),
            ),
            "simulated_user": draft.simulated_user.model_copy(
                update={
                    "script": (
                        *draft.simulated_user.script,
                        ScriptStep(
                            match="contains",
                            assistant="Fixed.",
                            decision=SimulatedUserDecision(
                                action="reply",
                                text=FIX_REPLY,
                                reason="The greeting still lacks the comma.",
                            ),
                        ),
                    )
                }
            ),
        }
    )
    result = run_bench(
        store,
        create_bench(store, draft),
        options=follow_up_options(max_turns=4),
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "turn_budget"
    assert feedback_events(capture) == [
        ("done_check", "failed"),
        ("done_check", "nudged"),
        ("done_check", "failed"),
        ("done_check", "nudged"),
    ]
    first, second = done_checks_of(store, result.run_id, capture.attempt_id)
    assert first.result.snapshot_digest == second.result.snapshot_digest
    assert first.result.input_digest != second.result.input_digest
    assert len(capture.feedback.events[2].call_ids) == 1
    assert len(list(done_check_judge.glob("request-*.json"))) == 2
    assert [item.phase for item in nudges_of(store, result.run_id, capture.attempt_id)] == [
        "fix",
        "fix",
    ]
    assert capture.feedback.position == 0


class DialogFixtureTerminal(FixtureTerminal):
    def __init__(self, turns, source, agent, *, dialogs, startup=None):
        super().__init__(turns, source, agent)
        self.dialogs, self.startup = dialogs, startup
        self.showing = None
        self.held = []
        self.typed = []

    def state(self):
        if self.startup is not None:
            return Screen(text=self.startup, exited=None)
        if isinstance(self.showing, str):
            return Screen(text=self.showing, exited=None)
        if self.showing is not None and self.showing.open:
            if hasattr(self.showing, "screen"):
                return self.showing.screen()
            return Screen(text=self.showing.render(), exited=None)
        if self.held:
            self.source.batches.append(self.held)
            self.held = []
        return super().state()

    def enter(self):
        super().enter()
        shown = self.dialogs.get(self.pastes[-1])
        if shown is not None:
            batch = self.source.batches.pop()
            self.source.batches.append(batch[:3])
            self.held, self.showing = batch[3:], shown

    def press(self, key):
        super().press(key)
        if not isinstance(self.showing, str | None) and self.showing.open:
            self.showing.press(key)
            if not self.showing.open:
                self.source.batches.append(self.held)
                self.held = []

    def paste(self, text):
        if not isinstance(self.showing, str | None) and self.showing.open:
            self.typed.append(text)
            self.showing.type(text)
            return
        super().paste(text)


SCOPE = AskedQuestion(
    "Scope",
    "Which findings should I fix?",
    (("Everything", "All findings"), ("Critical only", "Just the blockers")),
)
AUTH = AskedQuestion("Auth", "Which auth method?", (("OAuth", "Flow"), ("API key", "Static")))
PERMISSION = "Bash command\n\n  rm -rf build\n\nDo you want to proceed?\n\u276f 1. Yes\n  2. No\n\nEsc to cancel"
TRUST = (
    " Accessing workspace:\n\n Quick safety check: Is this a project you created or one you trust?"
    "\n\n \u276f No, exit\n   Yes, I trust this folder\n\n Enter to confirm \u00b7 Esc to cancel"
)


def dialog_fixture(monkeypatch, dialogs, *, startup=None):
    terminals = []

    def build(turns, source, agent):
        terminal = DialogFixtureTerminal(turns, source, agent, dialogs=dialogs, startup=startup)
        terminals.append(terminal)
        return terminal

    monkeypatch.setattr("dryheave.runner_attempt.FixtureTerminal", build)
    return terminals


def dialog_reply(*choices, text=""):
    from dryheave.role_models import SimulatedUserDecision

    return SimulatedUserDecision(
        action="reply", choices=choices, text=text, reason="Answering as the user would."
    )


def claude_draft(store, draft, *script):
    from dryheave.bench_models import VariantSpec
    from dryheave.role_models import RoleBudget

    return draft.model_copy(
        update={
            "variants": (VariantSpec(name="claude", profile=claude_profile(store)),),
            "simulated_user": draft.simulated_user.model_copy(
                update={"script": script, "budget": RoleBudget(max_calls=len(script))}
            ),
        }
    )


@pytest.mark.integration
def test_a_follow_up_dialog_is_answered_and_the_done_checks_pass(
    store, graded_benchmark, tmp_path, monkeypatch
):
    from dryheave.bench_models import FixtureTurn
    from dryheave.role_models import DIALOG_INSTRUCTION, ScriptStep, SimulatedUserDecision

    hint = "Fix only the critical findings."
    draft, _ = done_check_benchmark(
        store,
        graded_benchmark,
        tmp_path,
        follow_ups=(("fix", ({"prompt": "Review the greeting.", "if_asked": hint},)),),
    )
    draft = claude_draft(
        store,
        draft.model_copy(
            update={
                "fixture": (
                    *draft.fixture,
                    FixtureTurn(
                        prompt="Review the greeting.", assistant="Fixed the critical findings."
                    ),
                )
            }
        ),
        *draft.simulated_user.script,
        ScriptStep(assistant=SCOPE.question, decision=dialog_reply("Critical only")),
        ScriptStep(
            assistant="Fixed the critical findings.",
            decision=SimulatedUserDecision(action="stop", reason="Reviewed."),
        ),
    )
    ui = ClaudeQuestionUI((SCOPE,))
    terminals = dialog_fixture(monkeypatch, {"Review the greeting.": ui})
    result = run_bench(
        store,
        create_bench(store, draft),
        options=follow_up_options(),
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "done_check_passed"
    assert feedback_events(capture) == [
        ("done_check", "passed"),
        ("follow_up", "sent"),
        ("dialog", "answered"),
        ("done_check", "passed"),
    ]
    asked = capture.role_calls[3]
    answered = capture.feedback.events[2]
    assert (answered.follow_up_id, answered.turn, answered.call_ids) == (
        "fix-follow-up-1",
        3,
        (asked.call_id,),
    )
    assert (terminals[0].keys, ui.answers) == (["Down", "Enter"], {0: "Critical only"})
    assert capture.accepted_turns == 3
    assert [item.text for item in capture.dialogue[-2:]] == [
        "Review the greeting.",
        "Fixed the critical findings.",
    ]
    blobs = store.read_blobs(result.pending_grading[0])
    request = json.loads(blobs[f"evidence/simulated-user/{asked.call_id}/000001-request.json"])
    assert request["instruction"] == DIALOG_INSTRUCTION
    assert request["if_asked"] == hint
    assert request["dialog"] == {
        "question": "Which findings should I fix?",
        "options": ["Everything", "Critical only"],
        "multi_select": False,
        "allows_text": True,
    }
    assert request["dialogue"][-1] == {"role": "user", "text": "Review the greeting."}


@pytest.mark.integration
def test_dialogs_are_answered_and_counted_without_done_checks(store, benchmark, monkeypatch):
    from dryheave.role_models import ScriptStep
    from dryheave.runner_models import FeedbackEvent, FeedbackProgress

    prompt = benchmark.fixture[0].prompt.strip()
    draft = claude_draft(
        store,
        benchmark,
        ScriptStep(assistant=AUTH.question, decision=dialog_reply(text="Use mutual TLS")),
        *benchmark.simulated_user.script,
    )
    ui = ClaudeQuestionUI((AUTH,))
    terminals = dialog_fixture(monkeypatch, {prompt: ui})
    result = run_bench(
        store,
        create_bench(store, draft),
        options=FIRST_SHOT,
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert (capture.stop_reason, capture.accepted_turns) == ("simulated_user_stop", 2)
    asked = capture.role_calls[0]
    assert capture.feedback == FeedbackProgress(
        follow_ups=(),
        position=0,
        events=(
            FeedbackEvent(
                follow_up_id="dialog",
                kind="dialog",
                outcome="answered",
                turn=1,
                call_ids=(asked.call_id,),
            ),
        ),
    )
    assert (terminals[0].keys, terminals[0].typed) == (
        ["Down", "Down", "Enter"],
        ["Use mutual TLS"],
    )
    assert ui.answers == {0: "Use mutual TLS"}
    request = json.loads(
        store.read_blob(
            result.pending_grading[0],
            f"evidence/simulated-user/{asked.call_id}/000001-request.json",
        )
    )
    assert "if_asked" not in request
    assert request["dialogue"] == [{"role": "user", "text": prompt}]


def with_unmet_verifier(store, draft):
    from conftest import put_changed

    changed = put_changed(
        store,
        draft.cases[0],
        lambda case: case,
        {"graders/hidden.py": b'import sys; print("PRIVATE_VERIFIER_SENTINEL"); sys.exit(1)\n'},
    )
    return draft.model_copy(update={"cases": (changed,)})


@pytest.mark.integration
def test_an_invalid_dialog_answer_is_retried_once_then_role_error(store, benchmark, monkeypatch):
    from dryheave.bench_run import attempt_progress_lines, summarize
    from dryheave.grading import grade_run, load_grading
    from dryheave.reports import report_run
    from dryheave.role_models import ScriptStep

    draft = with_unmet_verifier(
        store,
        claude_draft(
            store,
            benchmark,
            ScriptStep(assistant=AUTH.question, decision=dialog_reply("Passwords")),
            ScriptStep(assistant=AUTH.question, decision=dialog_reply("OAuth", "API key")),
        ),
    )
    ui = ClaudeQuestionUI((AUTH,))
    terminals = dialog_fixture(monkeypatch, {benchmark.fixture[0].prompt.strip(): ui})
    result = run_bench(
        store,
        create_bench(store, draft),
        options=FIRST_SHOT,
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "role_error"
    assert [(call.status, call.error) for call in capture.role_calls] == [
        ("failed", "invalid_dialog_answer: a choice is not an exact option label"),
        ("failed", "invalid_dialog_answer: the dialog takes exactly one answer"),
    ]
    blobs = store.read_blobs(result.pending_grading[0])
    first, retried = (
        json.loads(blobs[f"evidence/simulated-user/{call.call_id}/000001-request.json"])
        for call in capture.role_calls
    )
    assert "correction" not in first
    assert retried["correction"] == (
        "Your answer to the dialog was rejected: a choice is not an exact option label."
    )
    assert (terminals[0].keys, ui.answers, capture.feedback) == ([], {}, None)
    grading = load_grading(store, grade_run(store, result.run_id)[0])
    assert (grading.outcome, grading.outcome_reason, grading.counted) == (
        "indeterminate",
        "simulated_user_failed",
        False,
    )
    assert grading.not_counted_reasons == ("not_scored",)
    report = report_run(store, result.run_id)
    summary = summarize(report, {capture.attempt_id: capture.stop_reason})
    assert summary["claude"]["attempts"][0]["outcome"] == "indeterminate"
    assert summary["claude"]["attempts"][0]["outcome_reason"] == "simulated_user_failed"
    assert summary["claude"]["measures"]["counted"] == 0
    assert summary["claude"]["measures"]["credit"]["outcome_reasons"] == {
        "simulated_user_failed": 1
    }
    assert (
        "outcome no verdict (simulated user failed)"
        in attempt_progress_lines(report, {capture.attempt_id: capture.stop_reason})[0]
    )


@pytest.mark.integration
def test_a_twice_declined_dialog_answer_stops_with_needs_input_and_fails(
    store, benchmark, monkeypatch
):
    from dryheave.grading import grade_run, load_grading
    from dryheave.role_models import ScriptStep, SimulatedUserDecision

    declined = SimulatedUserDecision(
        action="stop", stop_kind="declined", reason="Refusing to answer."
    )
    draft = with_unmet_verifier(
        store,
        claude_draft(
            store,
            benchmark,
            ScriptStep(assistant=AUTH.question, decision=declined),
            ScriptStep(assistant=AUTH.question, decision=declined),
        ),
    )
    ui = ClaudeQuestionUI((AUTH,))
    terminals = dialog_fixture(monkeypatch, {benchmark.fixture[0].prompt.strip(): ui})
    result = run_bench(
        store,
        create_bench(store, draft),
        options=FIRST_SHOT,
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "needs_input"
    assert [(call.status, call.error) for call in capture.role_calls] == [
        ("failed", "invalid_dialog_answer: it declined the question"),
        ("failed", "invalid_dialog_answer: it declined the question"),
    ]
    assert (terminals[0].keys, ui.answers, capture.feedback) == ([], {}, None)
    grading = load_grading(store, grade_run(store, result.run_id)[0])
    assert (grading.outcome, grading.outcome_reason, grading.counted) == ("fail", "unmet", True)


@pytest.mark.integration
@pytest.mark.parametrize(
    ("unmet", "expected"),
    [
        (True, ("indeterminate", "simulated_user_failed", False)),
        (False, ("pass", "all_met", True)),
    ],
)
def test_a_failed_simulated_user_call_grades_by_verdicts(
    store, benchmark, monkeypatch, unmet, expected
):
    from dryheave.grading import grade_run, load_grading
    from dryheave.role_models import RoleCall

    def fail_call(recipe, request, artifacts, context):
        return RoleCall(call_id=context.call_id, status="failed", error="provider error")

    monkeypatch.setattr("dryheave.runner_attempt.invoke_role", fail_call)
    draft = claude_draft(store, benchmark, *benchmark.simulated_user.script)
    if unmet:
        draft = with_unmet_verifier(store, draft)
    result = run_bench(
        store,
        create_bench(store, draft),
        options=FIRST_SHOT,
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "role_error"
    grading = load_grading(store, grade_run(store, result.run_id)[0])
    assert (grading.outcome, grading.outcome_reason, grading.counted) == expected


class DialogBeforeAcceptanceTerminal(FixtureTerminal):
    def __init__(self, turns, source, agent, *, dialog_text, trigger_paste):
        super().__init__(turns, source, agent)
        self.dialog_text, self.trigger_paste = dialog_text, trigger_paste
        self.showing_dialog = False

    def paste(self, text):
        super().paste(text)
        if text == self.trigger_paste:
            self.showing_dialog = True

    def state(self):
        if self.showing_dialog:
            return Screen(text=self.dialog_text, exited=None)
        return super().state()


@pytest.mark.integration
def test_a_dialog_shown_before_enter_is_accepted_is_not_answered(store, benchmark, monkeypatch):
    draft = claude_draft(store, benchmark, *benchmark.simulated_user.script)
    ui = ClaudeQuestionUI((AUTH,))
    prompt = benchmark.fixture[0].prompt.strip()
    terminals = []

    def build(turns, source, agent):
        terminal = DialogBeforeAcceptanceTerminal(
            turns, source, agent, dialog_text=ui.render(), trigger_paste=prompt
        )
        terminals.append(terminal)
        return terminal

    monkeypatch.setattr("dryheave.runner_attempt.FixtureTerminal", build)
    result = run_bench(
        store,
        create_bench(store, draft),
        options=FIRST_SHOT,
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert (capture.stop_reason, capture.last_observation.state) == (
        "needs_input",
        "structured_input",
    )
    assert (capture.role_calls, terminals[0].keys, terminals[0].enters) == ((), [], 0)


@pytest.mark.integration
def test_a_claude_permission_dialog_still_stops_without_a_simulated_user_call(
    store, benchmark, monkeypatch
):
    draft = claude_draft(store, benchmark, *benchmark.simulated_user.script)
    terminals = dialog_fixture(monkeypatch, {benchmark.fixture[0].prompt.strip(): PERMISSION})
    result = run_bench(
        store,
        create_bench(store, draft),
        options=FIRST_SHOT,
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert (capture.stop_reason, capture.last_observation.state) == ("needs_input", "approval")
    assert (capture.role_calls, terminals[0].keys) == ((), [])


@pytest.mark.integration
def test_a_startup_trust_prompt_never_reaches_the_simulated_user(store, benchmark, monkeypatch):
    draft = claude_draft(store, benchmark, *benchmark.simulated_user.script)
    terminals = dialog_fixture(monkeypatch, {}, startup=TRUST)
    result = run_bench(
        store,
        create_bench(store, draft),
        options=FIRST_SHOT,
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert (capture.stop_reason, capture.last_observation.state) == ("needs_input", "approval")
    assert (capture.role_calls, terminals[0].keys, terminals[0].pastes) == ((), [], [])


def cleanup_report(*errors, stopped=True, survivors=()):
    return CleanupReport(
        terminal_closed=True,
        known_writers_stopped=stopped,
        logs_drained=True,
        owned=survivors,
        survivors=survivors,
        errors=errors,
        coverage="partial-native",
    )


def test_attempt_cleanup_drops_a_recovered_call_limit_but_keeps_real_cleanup_errors():
    combined = _combine_cleanup(
        cleanup_report(),
        cleanup_report("role_file_limit"),
        cleanup_report("role_special_file"),
        cleanup_report("runtime_binding_cleanup_failed"),
    )
    assert combined.errors == ("role_special_file", "runtime_binding_cleanup_failed")
    assert combined.known_writers_stopped
    unstopped = _combine_cleanup(cleanup_report(), cleanup_report("role_file_limit", stopped=False))
    assert (unstopped.errors, unstopped.known_writers_stopped) == ((), False)


def test_a_call_limit_never_excuses_surviving_writers():
    survivor = ProcessIdentity(pid=4242, created=1.0, parent_pid=1)
    combined = _combine_cleanup(
        cleanup_report(),
        cleanup_report("role_file_limit", stopped=False, survivors=(survivor,)),
    )
    assert (combined.known_writers_stopped, combined.survivors) == (False, (survivor,))


def screen_reply(key=None, text=None, target="Fix all Should Fix"):
    from dryheave.drivers.models import ScreenAction
    from dryheave.role_models import SimulatedUserDecision

    return SimulatedUserDecision(
        action="reply",
        reason="Acting as this user on the screen.",
        screen_kind="question",
        screen_action=ScreenAction(key=key, text=text),
        screen_target=target,
    )


def screen_step(decision, seen="Apply fixes for the Should Fix findings?"):
    from dryheave.role_models import ScriptStep

    return ScriptStep(match="contains", assistant=seen, decision=decision)


def screen_judgement(kind):
    from dryheave.role_models import SimulatedUserDecision

    return SimulatedUserDecision(action="stop", reason="Judging the screen.", screen_kind=kind)


def scripted(draft, *script):
    from dryheave.role_models import RoleBudget

    return draft.model_copy(
        update={
            "simulated_user": draft.simulated_user.model_copy(
                update={"script": script, "budget": RoleBudget(max_calls=len(script))}
            )
        }
    )


def run_screen(store, draft, monkeypatch, ui):
    terminals = dialog_fixture(monkeypatch, {draft.fixture[0].prompt.strip(): ui})
    result = run_bench(
        store,
        create_bench(store, draft),
        options=FIRST_SHOT,
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    return capture, terminals[0], store.read_blobs(result.pending_grading[0])


def screen_evidence(blobs, name):
    return [
        json.loads(content)
        for path, content in sorted(blobs.items())
        if path.startswith("evidence/terminal/") and path.endswith(f"-{name}.json")
    ]


def answered_dialogs(capture):
    from dryheave.runner_models import FeedbackEvent, FeedbackProgress

    return FeedbackProgress(
        follow_ups=(),
        position=0,
        events=(
            FeedbackEvent(
                follow_up_id="dialog",
                kind="dialog",
                outcome="answered",
                turn=1,
                call_ids=tuple(
                    call.call_id
                    for call in capture.role_calls
                    if call.decision is not None and call.decision.screen_kind is not None
                ),
            ),
        ),
    )


@pytest.mark.integration
def test_the_claude_fix_scope_screen_is_answered_through_the_screen_loop(
    store, benchmark, monkeypatch
):
    from dryheave.role_models import SCREEN_INSTRUCTION

    prompt = benchmark.fixture[0].prompt.strip()
    draft = claude_draft(
        store, benchmark, screen_step(screen_reply(key="Enter")), *benchmark.simulated_user.script
    )
    ui = ScreenUI(FIX_SCOPE)
    capture, terminal, blobs = run_screen(store, draft, monkeypatch, ui)
    assert (capture.stop_reason, capture.accepted_turns) == ("simulated_user_stop", 2)
    assert (terminal.keys, ui.answer) == (["Enter"], "Fix all Should Fix")
    assert capture.feedback == answered_dialogs(capture)
    asked = capture.role_calls[0]
    request = json.loads(blobs[f"evidence/simulated-user/{asked.call_id}/000001-request.json"])
    assert request["instruction"] == SCREEN_INSTRUCTION
    assert request["screen"] == FIX_SCOPE.strip()
    assert request["dialogue"] == [{"role": "user", "text": prompt}]
    assert {"dialog", "if_asked"}.isdisjoint(request)
    intents = screen_evidence(blobs, "screen-intent")
    assert [(item["action"], item["screen"]) for item in intents] == [
        ({"key": "Enter"}, FIX_SCOPE.rstrip("\n"))
    ]


@pytest.mark.integration
def test_a_screen_is_answered_one_key_at_a_time_guided_by_the_follow_up_hint(
    store, graded_benchmark, tmp_path, monkeypatch
):
    from dryheave.bench_models import FixtureTurn
    from dryheave.role_models import SimulatedUserDecision

    hint = "Use the nightly channel."
    draft, _ = done_check_benchmark(
        store,
        graded_benchmark,
        tmp_path,
        follow_ups=(("fix", ({"prompt": "Pick a release channel.", "if_asked": hint},)),),
    )
    seen = "Which release channel?"
    draft = claude_draft(
        store,
        draft.model_copy(
            update={
                "fixture": (
                    *draft.fixture,
                    FixtureTurn(prompt="Pick a release channel.", assistant="Switched to nightly."),
                )
            }
        ),
        *draft.simulated_user.script,
        *(
            screen_step(screen_reply(key=key, target="Nightly"), seen)
            for key in ("Down", "Down", "Enter")
        ),
        screen_step(SimulatedUserDecision(action="stop", reason="Done."), "Switched to nightly."),
    )
    ui = ScreenUI(CHANNEL)
    terminals = dialog_fixture(monkeypatch, {"Pick a release channel.": ui})
    result = run_bench(
        store,
        create_bench(store, draft),
        options=follow_up_options(),
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "done_check_passed"
    assert (terminals[0].keys, ui.answer) == (["Down", "Down", "Enter"], "Nightly")
    assert feedback_events(capture) == [
        ("done_check", "passed"),
        ("follow_up", "sent"),
        ("dialog", "answered"),
        ("done_check", "passed"),
    ]
    answered = capture.feedback.events[2]
    screen_calls = capture.role_calls[3:6]
    assert (answered.follow_up_id, answered.call_ids) == (
        "fix-follow-up-1",
        tuple(call.call_id for call in screen_calls),
    )
    blobs = store.read_blobs(result.pending_grading[0])
    requests = [
        json.loads(blobs[f"evidence/simulated-user/{call.call_id}/000001-request.json"])
        for call in screen_calls
    ]
    assert [request["if_asked"] for request in requests] == [hint] * 3
    assert "\u276f 3. Nightly" in requests[2]["screen"]


@pytest.mark.integration
@pytest.mark.parametrize(
    ("template", "seen", "key"),
    [
        (FIX_SCOPE, "Apply fixes for the Should Fix findings?", "3"),
        (UNPARSED_MENU, "Which punctuation should the greeting use?", "5"),
    ],
    ids=["2.1.296", "unparsed-menu"],
)
def test_wrapped_free_text_is_typed_into_a_screen_then_submitted_once(
    store, benchmark, monkeypatch, template, seen, key
):
    text = "Only fix the prefix bug, " + "and leave every other finding as it is, " * 4 + "please"
    draft = claude_draft(
        store,
        benchmark,
        screen_step(screen_reply(key=key, target=text), seen),
        screen_step(screen_reply(text=text, target=text), seen),
        screen_step(screen_reply(key="Enter", target=text), seen),
        *benchmark.simulated_user.script,
    )
    ui = ScreenUI(template)
    capture, terminal, _ = run_screen(store, draft, monkeypatch, ui)
    assert capture.stop_reason == "simulated_user_stop"
    assert (terminal.keys, terminal.typed, ui.answer) == ([key, "Enter"], [text], text)
    assert capture.feedback == answered_dialogs(capture)


@pytest.mark.integration
def test_a_screen_that_stops_being_answerable_while_open_is_not_recorded_as_answered(
    store, benchmark, monkeypatch
):
    text = "Only fix the prefix bug"
    draft = claude_draft(
        store,
        benchmark,
        screen_step(screen_reply(key="3", target=text)),
        screen_step(screen_reply(text=text, target=text)),
    )
    ui = ScreenUI("\n".join(line for line in FIX_SCOPE.split("\n") if "Chat about" not in line))
    capture, terminal, _ = run_screen(store, draft, monkeypatch, ui)
    assert (terminal.typed, ui.answer) == ([text], None)
    assert capture.stop_reason == "needs_input"
    assert capture.feedback is None


class BusyUI(ScreenUI):
    def __init__(self, template, reads):
        super().__init__(template)
        self.reads = reads

    def screen(self):
        self.reads -= 1
        if self.reads < 0:
            self.answer = "finished without input"
        return super().screen()


@pytest.mark.integration
def test_a_busy_screen_is_waited_out_without_a_key(store, benchmark, monkeypatch):
    draft = claude_draft(
        store, benchmark, screen_step(screen_judgement("busy")), *benchmark.simulated_user.script
    )
    capture, terminal, blobs = run_screen(store, draft, monkeypatch, BusyUI(FIX_SCOPE, 8))
    assert (capture.stop_reason, capture.accepted_turns) == ("simulated_user_stop", 2)
    assert (terminal.keys, terminal.typed, capture.feedback) == ([], [], None)
    assert capture.role_calls[0].decision.screen_kind == "busy"
    assert screen_evidence(blobs, "screen-intent") == []


@pytest.mark.integration
def test_a_screen_judged_an_approval_stops_without_a_key(store, benchmark, monkeypatch):
    draft = claude_draft(store, benchmark, screen_step(screen_judgement("approval")))
    capture, terminal, _ = run_screen(store, draft, monkeypatch, ScreenUI(FIX_SCOPE))
    assert (capture.stop_reason, capture.last_observation.state) == ("needs_input", "approval")
    assert capture.last_observation.reason == (
        "The simulated user judged the screen a permission prompt; it was not answered."
    )
    assert (terminal.keys, len(capture.role_calls), capture.feedback) == ([], 1, None)


@pytest.mark.integration
def test_an_unanchored_permission_prompt_never_reaches_the_simulated_user(
    store, benchmark, monkeypatch
):
    draft = claude_draft(store, benchmark, *benchmark.simulated_user.script)
    capture, terminal, _ = run_screen(store, draft, monkeypatch, ScreenUI(EDIT_PERMISSION))
    assert (capture.stop_reason, capture.last_observation.text) == (
        "needs_input",
        EDIT_PERMISSION.rstrip("\n"),
    )
    assert (capture.role_calls, terminal.keys, terminal.pastes) == (
        (),
        [],
        [benchmark.fixture[0].prompt.strip()],
    )


@pytest.mark.integration
def test_a_screen_still_open_after_the_step_cap_needs_input(store, benchmark, monkeypatch):
    from dryheave.runner_attempt import SCREEN_ACTIONS

    keys = ["Down", "Up"] * SCREEN_ACTIONS
    draft = claude_draft(store, benchmark, *(screen_step(screen_reply(key=key)) for key in keys))
    ui = ScreenUI(FIX_SCOPE)
    capture, terminal, _ = run_screen(store, draft, monkeypatch, ui)
    assert (capture.stop_reason, capture.last_observation.reason) == (
        "needs_input",
        "The screen stayed open after its bounded answer steps.",
    )
    assert (terminal.keys, ui.open, capture.feedback) == (keys[:SCREEN_ACTIONS], True, None)
    assert len(capture.role_calls) == SCREEN_ACTIONS


@pytest.mark.integration
def test_an_invalid_screen_answer_is_retried_once_then_role_error(store, benchmark, monkeypatch):
    from dryheave.role_models import SimulatedUserDecision

    draft = claude_draft(
        store,
        benchmark,
        screen_step(SimulatedUserDecision(action="stop", reason="No judgement.")),
        screen_step(screen_reply(key="Enter").model_copy(update={"screen_kind": "busy"})),
    )
    capture, terminal, _ = run_screen(store, draft, monkeypatch, ScreenUI(FIX_SCOPE))
    assert capture.stop_reason == "role_error"
    assert [(call.status, call.error) for call in capture.role_calls] == [
        ("failed", "invalid_screen_answer"),
        ("failed", "invalid_screen_answer"),
    ]
    assert terminal.keys == []


class CodexFreeformUI:
    def __init__(self, template):
        self.template, self.typed, self.answer = template, "", None

    @property
    def open(self):
        return self.answer is None

    def press(self, key):
        if key == "Enter" and self.typed:
            self.answer = self.typed

    def type(self, text):
        self.typed += text

    def screen(self):
        placeholder = "Type your answer (optional)"
        return Screen(
            text=self.template.replace(placeholder, self.typed or placeholder), exited=None
        )


@pytest.mark.integration
def test_a_codex_question_the_parser_cannot_answer_goes_through_the_screen_loop(
    store, benchmark, monkeypatch
):

    template = json.loads(Path("tests/fixtures/codex-dialogs.json").read_text())["freeform"]
    text = "Use a comma after Hello."
    draft = scripted(
        benchmark,
        screen_step(screen_reply(text=text, target=text), "Share details."),
        screen_step(screen_reply(key="Enter", target=text), "Share details."),
        *benchmark.simulated_user.script,
    )
    ui = CodexFreeformUI(template)
    capture, terminal, blobs = run_screen(store, draft, monkeypatch, ui)
    assert (capture.stop_reason, capture.accepted_turns) == ("simulated_user_stop", 2)
    assert (terminal.typed, terminal.keys, ui.answer) == ([text], ["Enter"], text)
    assert capture.feedback == answered_dialogs(capture)
    results = screen_evidence(blobs, "screen-result")
    assert [item["changed"] for item in results] == [True, True]
    assert "\u203a Use a comma after Hello." in results[0]["screen"]


class LostKeyUI(ScreenUI):
    def press(self, key):
        from dryheave.drivers.base import DeliveryUncertain

        raise DeliveryUncertain("Fixture screen key acknowledgement lost.")


@pytest.mark.integration
def test_a_lost_screen_key_acknowledgement_needs_input_without_an_answer(
    store, benchmark, monkeypatch
):
    from dryheave.drivers.session import SCREEN_KEY_UNCERTAIN

    draft = claude_draft(store, benchmark, screen_step(screen_reply(key="Enter")))
    capture, terminal, _ = run_screen(store, draft, monkeypatch, LostKeyUI(FIX_SCOPE))
    assert (capture.stop_reason, capture.last_observation.reason) == (
        "needs_input",
        SCREEN_KEY_UNCERTAIN,
    )
    assert (terminal.keys, capture.feedback) == (["Enter"], None)


@pytest.mark.integration
def test_a_screen_action_aimed_at_a_mode_option_needs_input_without_a_key(
    store, benchmark, monkeypatch
):
    from dryheave.drivers.session import SCREEN_ACTION_REFUSED

    draft = claude_draft(
        store, benchmark, screen_step(screen_reply(key="Enter", target="Yes, and use auto mode"))
    )
    capture, terminal, _ = run_screen(store, draft, monkeypatch, ScreenUI(FIX_SCOPE))
    assert (capture.stop_reason, capture.last_observation.state) == ("needs_input", "approval")
    assert capture.last_observation.reason == SCREEN_ACTION_REFUSED
    assert (terminal.keys, capture.feedback) == ([], None)


@pytest.mark.integration
def test_a_screen_judged_busy_that_never_changes_needs_input_at_the_wait_bound(
    store, benchmark, monkeypatch
):
    from dryheave.drivers.session import SCREEN_WAIT_EXPIRED

    monkeypatch.setattr("dryheave.runner_attempt.SCREEN_WAIT_SECONDS", 0.5)
    draft = claude_draft(store, benchmark, screen_step(screen_judgement("busy")))
    started = time.monotonic()
    capture, terminal, _ = run_screen(store, draft, monkeypatch, ScreenUI(FIX_SCOPE))
    assert (capture.stop_reason, capture.last_observation.reason) == (
        "needs_input",
        SCREEN_WAIT_EXPIRED,
    )
    assert (terminal.keys, len(capture.role_calls)) == ([], 1)
    assert time.monotonic() - started < 30


class ExitedUI(ScreenUI):
    def screen(self):
        return super().screen().model_copy(update={"exited": 1})


@pytest.mark.integration
def test_an_exited_agent_stops_as_exited_before_any_screen_answer(store, benchmark, monkeypatch):
    draft = claude_draft(store, benchmark, screen_step(screen_reply(key="Enter")))
    capture, terminal, _ = run_screen(store, draft, monkeypatch, ExitedUI(FIX_SCOPE))
    assert (capture.stop_reason, capture.last_observation.state) == ("exited", "exited")
    assert (capture.role_calls, terminal.keys) == ((), [])


class QuestionsUI:
    def __init__(self, *templates):
        self.questions = [ScreenUI(template) for template in templates]
        self.answers = []

    @property
    def open(self):
        return bool(self.questions)

    def press(self, key):
        self.questions[0].press(key)
        if not self.questions[0].open:
            self.answers.append(self.questions.pop(0).answer)

    def type(self, text):
        self.questions[0].type(text)

    def screen(self):
        return self.questions[0].screen()


def screen_events(capture):
    return [
        (event.kind, event.outcome, len(event.call_ids))
        for event in (capture.feedback.events if capture.feedback is not None else ())
    ]


@pytest.mark.integration
def test_each_screen_in_a_run_of_questions_has_its_own_cap_and_answered_event(
    store, benchmark, monkeypatch
):
    from dryheave.runner_attempt import SCREEN_ACTIONS

    fix = ["Down", "Up", "Down", "Up", "Down", "Up", "Enter"]
    channel = ["Down", "Up", "Down", "Up", "Down", "Down", "Enter"]
    assert len(fix) < SCREEN_ACTIONS < len(fix) + len(channel)
    draft = claude_draft(
        store,
        benchmark,
        *(screen_step(screen_reply(key=key)) for key in fix),
        *(
            screen_step(screen_reply(key=key, target="Nightly"), "Which release channel?")
            for key in channel
        ),
        *benchmark.simulated_user.script,
    )
    ui = QuestionsUI(FIX_SCOPE, CHANNEL)
    capture, terminal, _ = run_screen(store, draft, monkeypatch, ui)
    assert (capture.stop_reason, ui.answers) == (
        "simulated_user_stop",
        ["Fix all Should Fix", "Nightly"],
    )
    assert terminal.keys == fix + channel
    assert screen_events(capture) == [
        ("dialog", "answered", len(fix)),
        ("dialog", "answered", len(channel)),
    ]


@pytest.mark.integration
def test_an_answered_screen_is_recorded_when_the_next_one_is_judged_an_approval(
    store, benchmark, monkeypatch
):
    draft = claude_draft(
        store,
        benchmark,
        screen_step(screen_reply(key="Enter")),
        screen_step(screen_judgement("approval"), "Which release channel?"),
    )
    ui = QuestionsUI(FIX_SCOPE, CHANNEL)
    capture, terminal, _ = run_screen(store, draft, monkeypatch, ui)
    assert (capture.stop_reason, capture.last_observation.state) == ("needs_input", "approval")
    assert (terminal.keys, ui.answers) == (["Enter"], ["Fix all Should Fix"])
    assert screen_events(capture) == [("dialog", "answered", 1)]
    assert capture.feedback.events[0].call_ids == (capture.role_calls[0].call_id,)


@pytest.mark.integration
def test_typed_text_starting_with_a_digit_is_retried_once_then_role_error(
    store, benchmark, monkeypatch
):
    draft = claude_draft(
        store,
        benchmark,
        screen_step(screen_reply(text="2 files only")),
        screen_step(screen_reply(text="2")),
    )
    capture, terminal, _ = run_screen(store, draft, monkeypatch, ScreenUI(FIX_SCOPE))
    assert capture.stop_reason == "role_error"
    assert [(call.status, call.error) for call in capture.role_calls] == [
        ("failed", "invalid_screen_answer"),
        ("failed", "invalid_screen_answer"),
    ]
    assert (terminal.keys, terminal.typed) == ([], [])


def test_mixed_live_run_snapshots_each_agent_into_its_own_directory(store, benchmark, tmp_path):
    from dryheave.bench_models import VariantSpec
    from dryheave.live_config import journaled_manifests
    from dryheave.models import AgentKind, EnvironmentReference
    from dryheave.profile_models import CaptureSpec, NativeRecipe
    from dryheave.profiles import capture_profile
    from dryheave.runner import _prepare_live_config

    claude_home = tmp_path / "claude"
    claude_home.mkdir()
    (claude_home / "CLAUDE.md").write_text("Be terse.")
    codex_home = live_codex_home(tmp_path)
    profiles = {
        "claude": NativeRecipe(
            agent=AgentKind.CLAUDE,
            executable="claude",
            config_source="live",
            environment=(EnvironmentReference(name="CLAUDE_CODE_OAUTH_TOKEN"),),
        ),
        "codex": NativeRecipe(
            agent=AgentKind.CODEX,
            executable="codex",
            model="gpt-5.6-terra",
            effort="high",
            config_source="live",
        ),
    }
    variants = tuple(
        VariantSpec(name=name, profile=capture_profile(store, CaptureSpec(recipe=recipe)))
        for name, recipe in profiles.items()
    )
    draft = benchmark.model_copy(update={"variants": variants, "repetitions": 1})
    bench = load_bench(store, create_bench(store, draft))
    run_id = RunStore(store.root).create(store.resolve(variants[0].profile))
    environment = {"CLAUDE_CONFIG_DIR": str(claude_home), "CODEX_HOME": str(codex_home)}
    with RunStore(store.root).open(run_id) as journal:
        execution = ExecutionJournal(journal)
        _prepare_live_config(store, execution, bench, HostContext(environment, tmp_path))
        _prepare_live_config(store, execution, bench, HostContext(environment, tmp_path))
        events = [event for event in journal.events if event.event == "live-config"]
        assert [event.data.get("agent") for event in events] == [None, "codex"]
        assert sorted(journaled_manifests(events)) == [AgentKind.CLAUDE, AgentKind.CODEX]
        assert events[1].data["source"] == str(codex_home)
        assert (journal.path / "live-config/CLAUDE.md").read_text() == "Be terse."
        assert (journal.path / "live-config-codex/AGENTS.md").read_text() == "Be brief."


@pytest.mark.integration
def test_a_nudge_the_terminal_never_accepted_is_journaled_as_unaccepted(
    store, graded_benchmark, tmp_path, monkeypatch
):
    from dryheave.drivers.session import DriverSession

    real_deliver = DriverSession.deliver

    def unaccepted_fix(self, submission):
        observed = real_deliver(self, submission)
        if self.prompt == FIX_REPLY:
            self.accepted_count -= 1
        return observed

    monkeypatch.setattr(DriverSession, "deliver", unaccepted_fix)
    draft, _ = done_check_benchmark(store, graded_benchmark, tmp_path)
    result = run_bench(
        store,
        create_bench(store, broken_then_fixed(draft)),
        options=follow_up_options(),
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    fix_call = capture.role_calls[3]
    assert capture.accepted_turns == 2
    assert nudges_of(store, result.run_id, capture.attempt_id) == (
        NudgeEvent(
            call_id=fix_call.call_id,
            phase="fix",
            criterion_ids=("punctuation",),
            cited=("interface",),
            cause="simulated_user",
            turn=2,
            accepted=False,
        ),
    )
    assert [event.outcome for event in capture.feedback.events] == ["failed", "passed"]


@pytest.mark.integration
@pytest.mark.parametrize("exit_path", ["cancelled", "deadline", "submit-raises"])
def test_a_nudge_produced_before_the_loop_exits_is_journaled_as_unaccepted(
    store, graded_benchmark, tmp_path, monkeypatch, exit_path
):
    from dryheave.drivers.session import DriverSession
    from dryheave.errors import InputError
    from dryheave.runner_attempt import TrialExecution

    real_fix = TrialExecution._nudge

    def fix_then_exit(self, *args):
        result = real_fix(self, *args)
        if exit_path == "cancelled":
            self.cancelled.set()
        elif exit_path == "deadline":
            self.deadline = 0.0
        return result

    real_prepare = DriverSession.prepare

    def refusing_prepare(self, prompt, **kwargs):
        if prompt == FIX_REPLY:
            raise InputError("submission refused")
        return real_prepare(self, prompt, **kwargs)

    if exit_path == "submit-raises":
        monkeypatch.setattr(DriverSession, "prepare", refusing_prepare)
    else:
        monkeypatch.setattr(TrialExecution, "_nudge", fix_then_exit)
    draft, _ = done_check_benchmark(store, graded_benchmark, tmp_path)
    result = run_bench(
        store,
        create_bench(store, broken_then_fixed(draft)),
        options=follow_up_options(),
        host=HOST,
    )
    capture = load_capture(store, result.pending_grading[0])
    (nudge,) = nudges_of(store, result.run_id, capture.attempt_id)
    assert (nudge.phase, nudge.criterion_ids, nudge.accepted) == ("fix", ("punctuation",), False)
    assert nudge.call_id == capture.role_calls[3].call_id


@pytest.mark.integration
def test_grader_only_text_reaches_every_judge_and_never_the_simulated_user(
    store, graded_benchmark, tmp_path
):
    from dryheave.grading import grade_run
    from dryheave.integrity import load_grading

    pass_if, context, rubric = "PASSIFSENTINEL", "CONTEXTSENTINEL", "RUBRICSENTINEL"
    draft, _ = done_check_benchmark(
        store,
        graded_benchmark,
        tmp_path,
        criteria=(
            (
                "fix",
                {
                    "id": "short",
                    "must": False,
                    "user_knows": "Keep the greeting short.",
                    "pass_if": f"{pass_if} the greeting stays on one line.",
                },
            ),
        ),
    )
    case_id = put_changed(
        store,
        draft.cases[0],
        lambda case: with_section(case, "graders", context=f"{context} applies."),
        {"graders/quality.md": f"{rubric} The greeting keeps its public interface.".encode()},
    )
    draft = broken_then_fixed(draft.model_copy(update={"cases": (case_id,)}))
    result = run_bench(store, create_bench(store, draft), options=follow_up_options(), host=HOST)
    capture = load_capture(store, result.pending_grading[0])
    captured = store.read_blobs(result.pending_grading[0])

    def requests(role):
        return [
            captured[f"evidence/simulated-user/{call.call_id}/000001-request.json"].decode()
            if role == "simulated_user"
            else next(
                captured[name].decode()
                for name in captured
                if name.endswith(f"/judge/{call.call_id}/000001-request.json")
            )
            for call in capture.role_calls
            if call.role == role
        ]

    simulated, done_checks = requests("simulated_user"), requests("judge")
    assert len(simulated) == 4
    assert sum(bool(json.loads(text).get("nudges")) for text in simulated) == 1
    assert all(marker not in text for text in simulated for marker in (pass_if, context, rubric))
    assert len(done_checks) == 2
    assert all(pass_if in text and context in text for text in done_checks)

    grading = load_grading(store, grade_run(store, result.run_id)[0])
    evidence = store.read_blobs(grading.evidence_id)
    graded = [
        evidence[name].decode()
        for name in evidence
        if "/judge/j-" in name and name.endswith("-request.json")
    ]
    assert len(graded) == 2
    assert all(context in text for text in graded)
    assert sum(pass_if in text for text in graded) == 1
    assert sum(rubric in text for text in graded) == 1


COLOUR = MenuQuestion("Colour", "Which colour?", ("Red", "Green"))


@pytest.mark.integration
def test_moving_through_an_unnumbered_last_screen_is_one_answer(store, benchmark, monkeypatch):
    from dryheave.role_models import ScriptStep

    keys = ["Down", "Up", "Enter"]
    draft = claude_draft(
        store,
        benchmark,
        ScriptStep(assistant=COLOUR.question, decision=dialog_reply("Red")),
        *(screen_step(screen_reply(key=key, target="Send"), "Everything answered") for key in keys),
        *benchmark.simulated_user.script,
    )
    ui = TabbedMenuUI((COLOUR,), last=UNSEEN_REVIEW)
    capture, terminal, _ = run_screen(store, draft, monkeypatch, ui)
    assert (capture.stop_reason, ui.answer) == ("simulated_user_stop", "submitted")
    assert terminal.keys == ["Enter", *keys]
    assert screen_events(capture) == [("dialog", "answered", len(keys))]


@pytest.mark.integration
def test_choices_beside_a_stop_answer_a_single_checkbox_question(store, benchmark, monkeypatch):
    from dryheave.role_models import ScriptStep, SimulatedUserDecision

    days = MenuQuestion("Days", "Which days?", ("Monday", "Tuesday"), multi=True)
    chosen = SimulatedUserDecision(action="stop", choices=("Tuesday",), reason="That day.")
    draft = claude_draft(
        store,
        benchmark,
        ScriptStep(assistant=days.question, decision=chosen),
        *benchmark.simulated_user.script,
    )
    ui = SingleBoxesUI((days,))
    capture, _, _ = run_screen(store, draft, monkeypatch, ui)
    assert (capture.stop_reason, ui.answers) == ("simulated_user_stop", ["Tuesday"])
    assert screen_events(capture) == [("dialog", "answered", 1)]


@pytest.mark.integration
def test_a_multi_select_dialog_answer_sends_both_choices_and_text(store, benchmark, monkeypatch):
    from dryheave.role_models import ScriptStep

    items = MenuQuestion("Items", "Which items should we pack?", ("Lamp", "Rope"), multi=True)
    draft = claude_draft(
        store,
        benchmark,
        ScriptStep(
            assistant=items.question,
            decision=dialog_reply("Lamp", text="Brass whistle"),
        ),
        *benchmark.simulated_user.script,
    )
    ui = SingleBoxesUI((items,))
    capture, terminal, _ = run_screen(store, draft, monkeypatch, ui)
    assert capture.stop_reason == "simulated_user_stop"
    assert ui.answers == ["Lamp, Brass whistle"]
    assert terminal.typed == ["Brass whistle"]
    assert screen_events(capture) == [("dialog", "answered", 1)]


@pytest.mark.integration
def test_a_plain_reply_with_choices_is_retried_with_correction(store, benchmark):
    from dryheave.role_models import ScriptStep
    from dryheave.runner_attempt import PLAIN_CHOICES_CORRECTION, PLAIN_WITH_CHOICES

    reply = benchmark.simulated_user.script[0].assistant
    draft = benchmark.model_copy(
        update={
            "simulated_user": benchmark.simulated_user.model_copy(
                update={
                    "script": (
                        ScriptStep(
                            match="contains",
                            assistant=reply,
                            decision=dialog_reply("Hello Ada,", text="Period."),
                        ),
                        *benchmark.simulated_user.script,
                    ),
                    "budget": benchmark.simulated_user.budget.model_copy(update={"max_calls": 4}),
                }
            )
        }
    )
    result = run_bench(store, create_bench(store, draft), options=FIRST_SHOT, host=HOST)
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "simulated_user_stop"
    assert [(call.status, call.error) for call in capture.role_calls[:2]] == [
        ("failed", PLAIN_WITH_CHOICES),
        ("completed", None),
    ]
    retried = json.loads(
        store.read_blob(
            result.pending_grading[0],
            f"evidence/simulated-user/{capture.role_calls[1].call_id}/000001-request.json",
        )
    )
    assert retried["correction"] == PLAIN_CHOICES_CORRECTION


def codex_dialog_draft(store, draft, script_path, answers):
    import sys

    from dryheave.bench_models import VariantSpec
    from dryheave.models import CommandSpec
    from dryheave.role_models import RoleBudget, RoleRecipe

    state_file = script_path.parent / "state.json"
    state_file.write_text(json.dumps({"index": 0, "answers": answers}))
    script_path.write_text(
        f"""import json, pathlib, sys
if sys.argv[-1] == "--version":
    print("codex-cli 0.153.4")
    raise SystemExit(0)
req = json.load(sys.stdin)
state_path = pathlib.Path({str(state_file)!r})
state = json.loads(state_path.read_text())
answer = state["answers"][state["index"]]
state["index"] += 1
state_path.write_text(json.dumps(state))
pathlib.Path(sys.argv[sys.argv.index("--output-last-message") + 1]).write_text(json.dumps(answer))
print(json.dumps({{"type":"turn.completed","usage":{{"input_tokens":1,"cached_input_tokens":0,"cache_write_input_tokens":0,"output_tokens":1,"reasoning_output_tokens":0}}}}))
"""
    )
    return draft.model_copy(
        update={
            "variants": (VariantSpec(name="claude", profile=claude_profile(store)),),
            "simulated_user": RoleRecipe(
                kind="codex",
                isolation="trusted-native",
                command=CommandSpec(argv=(sys.executable, str(script_path))),
                version="0.153.4",
                model="fixture",
                effort="low",
                budget=RoleBudget(max_calls=len(answers) + 1),
            ),
        }
    )


@pytest.mark.integration
def test_codex_single_select_text_menu_runs_as_an_ordinary_turn_and_replays(
    store, benchmark, tmp_path, monkeypatch
):
    from dryheave.replay import ReplayOverrides, replay_attempt
    from dryheave.role_models import SIMULATED_USER_INSTRUCTION
    from dryheave.transcript import AttemptMaterial, review_lanes

    prompt = benchmark.fixture[0].prompt.strip()
    answers = [
        {"action": "reply", "text": "OAuth", "criterion_ids": [], "reason": "Matches option."},
        {"action": "stop", "text": "", "criterion_ids": [], "reason": "Done.", "stop_kind": "done"},
    ]
    draft = codex_dialog_draft(store, benchmark, tmp_path / "codex.py", answers)
    ui = ClaudeQuestionUI((AUTH,))
    dialog_fixture(monkeypatch, {prompt: ui})
    result = run_bench(store, create_bench(store, draft), options=FIRST_SHOT, host=HOST)
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "simulated_user_stop"
    assert ui.answers == {0: "OAuth"}
    asked = capture.role_calls[0]
    blobs = store.read_blobs(result.pending_grading[0])
    request = json.loads(blobs[f"evidence/simulated-user/{asked.call_id}/000001-request.json"])
    assert request["instruction"] == SIMULATED_USER_INSTRUCTION
    assert "dialog" not in request
    assert request["dialogue"][-1] == {
        "role": "assistant",
        "text": (
            f"{AUTH.question}\n\n"
            "- OAuth\n"
            "- API key\n\n"
            "Answer in your own words, and only with what you know."
        ),
    }
    journal = RunStore(store.root).inspect(result.run_id)
    lanes = review_lanes(
        AttemptMaterial(
            run_id=result.run_id,
            attempt_id=capture.attempt_id,
            events=tuple(journal.events),
            capture=capture,
        )
    )
    dialog_scene = next(item for item in lanes.behind_the_scenes if item.call_id == asked.call_id)
    assert (dialog_scene.purpose, dialog_scene.text) == ("dialog", "OAuth")
    replayed_dir = tmp_path / "replay"
    codex_dialog_draft(store, benchmark, tmp_path / "codex.py", [answers[0]])
    report = replay_attempt(
        store,
        result.run_id,
        capture.attempt_id,
        call_id=asked.call_id,
        overrides=ReplayOverrides(),
        out=replayed_dir,
        inherited={},
    )
    assert report.calls[0].new.decision.text == "OAuth"
    sent = json.loads(
        (replayed_dir / asked.call_id / "simulated-user" / "000001-request.json").read_text()
    )
    assert sent == request


@pytest.mark.integration
@pytest.mark.parametrize(
    ("first_answer", "expected_cause"),
    [
        (
            {
                "action": "stop",
                "text": "",
                "criterion_ids": [],
                "reason": "Done.",
                "stop_kind": "done",
            },
            (
                "it stopped without answering; the assistant is waiting for an answer to its "
                "question, so say in text what you know or follow the unknown-answer policy"
            ),
        ),
        (
            {
                "action": "reply",
                "text": "",
                "criterion_ids": [],
                "reason": "Nothing.",
                "stop_kind": "done",
            },
            (
                "it returned no answer; the assistant is waiting for an answer to its question, "
                "so say in text what you know or follow the unknown-answer policy"
            ),
        ),
    ],
    ids=["stop", "empty-text"],
)
def test_codex_single_select_text_menu_retries_stop_and_empty_text_with_correction(
    store, benchmark, tmp_path, monkeypatch, first_answer, expected_cause
):
    from dryheave.role_models import CORRECTION_RULE, SIMULATED_USER_INSTRUCTION

    prompt = benchmark.fixture[0].prompt.strip()
    answers = [
        first_answer,
        {
            "action": "reply",
            "text": "Use mutual TLS",
            "criterion_ids": [],
            "reason": "Answering.",
        },
        {"action": "stop", "text": "", "criterion_ids": [], "reason": "Done.", "stop_kind": "done"},
    ]
    draft = codex_dialog_draft(store, benchmark, tmp_path / "codex.py", answers)
    ui = ClaudeQuestionUI((AUTH,))
    dialog_fixture(monkeypatch, {prompt: ui})
    result = run_bench(store, create_bench(store, draft), options=FIRST_SHOT, host=HOST)
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "simulated_user_stop"
    assert ui.answers == {0: "Use mutual TLS"}
    assert [(call.status, call.error) for call in capture.role_calls[:2]] == [
        ("failed", f"invalid_dialog_answer: {expected_cause}"),
        ("completed", None),
    ]
    blobs = store.read_blobs(result.pending_grading[0])
    first_req = json.loads(
        blobs[f"evidence/simulated-user/{capture.role_calls[0].call_id}/000001-request.json"]
    )
    retried_req = json.loads(
        blobs[f"evidence/simulated-user/{capture.role_calls[1].call_id}/000001-request.json"]
    )
    assert first_req["instruction"] == SIMULATED_USER_INSTRUCTION
    assert "correction" not in first_req
    assert retried_req["instruction"] == SIMULATED_USER_INSTRUCTION + CORRECTION_RULE
    assert retried_req["correction"] == f"Your answer to the dialog was rejected: {expected_cause}."


@pytest.mark.integration
@pytest.mark.parametrize(
    ("bad_answer", "expected_cause"),
    [
        (
            {
                "action": "stop",
                "text": "",
                "criterion_ids": [],
                "reason": "Done.",
                "stop_kind": "done",
            },
            (
                "it stopped without answering; the assistant is waiting for an answer to its "
                "question, so say in text what you know or follow the unknown-answer policy"
            ),
        ),
        (
            {
                "action": "reply",
                "text": "",
                "criterion_ids": [],
                "reason": "Nothing.",
                "stop_kind": "done",
            },
            (
                "it returned no answer; the assistant is waiting for an answer to its question, "
                "so say in text what you know or follow the unknown-answer policy"
            ),
        ),
    ],
    ids=["stop", "empty-text"],
)
def test_codex_single_select_text_menu_rejected_twice_ends_as_role_error(
    store, benchmark, tmp_path, monkeypatch, bad_answer, expected_cause
):
    prompt = benchmark.fixture[0].prompt.strip()
    draft = codex_dialog_draft(store, benchmark, tmp_path / "codex.py", [bad_answer, bad_answer])
    ui = ClaudeQuestionUI((AUTH,))
    dialog_fixture(monkeypatch, {prompt: ui})
    result = run_bench(store, create_bench(store, draft), options=FIRST_SHOT, host=HOST)
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "role_error"
    assert ui.answers == {}
    assert [(call.status, call.error) for call in capture.role_calls] == [
        ("failed", f"invalid_dialog_answer: {expected_cause}"),
        ("failed", f"invalid_dialog_answer: {expected_cause}"),
    ]


@pytest.mark.integration
def test_codex_single_select_text_menu_declined_ends_as_needs_input(
    store, benchmark, tmp_path, monkeypatch
):
    prompt = benchmark.fixture[0].prompt.strip()
    declined = {
        "action": "stop",
        "text": "",
        "criterion_ids": [],
        "reason": "Will not answer.",
        "stop_kind": "declined",
    }
    draft = codex_dialog_draft(store, benchmark, tmp_path / "codex.py", [declined, declined])
    ui = ClaudeQuestionUI((AUTH,))
    dialog_fixture(monkeypatch, {prompt: ui})
    result = run_bench(store, create_bench(store, draft), options=FIRST_SHOT, host=HOST)
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "needs_input"
    assert ui.answers == {}
    assert [(call.status, call.error) for call in capture.role_calls] == [
        ("failed", "invalid_dialog_answer: it declined the question"),
        ("failed", "invalid_dialog_answer: it declined the question"),
    ]


@pytest.mark.integration
def test_an_answer_is_not_recorded_until_the_recorded_review_is_sent(store, benchmark, monkeypatch):
    draft = claude_draft(
        store,
        benchmark,
        screen_step(screen_reply(key="Enter", target="Red"), COLOUR.question),
        screen_step(screen_reply(key="Enter", target="Submit answers"), "Submit answers"),
        *benchmark.simulated_user.script,
    )
    ui = TabbedMenuUI((COLOUR,), last=RECORDED_REVIEW)
    title = ui.title
    ui.title = lambda: title() if ui.answers else title().replace("Ask  ", "Ask  \u2190 ")
    capture, _, _ = run_screen(store, draft, monkeypatch, ui)
    assert (capture.stop_reason, ui.answer) == ("simulated_user_stop", "submitted")
    assert screen_events(capture) == [("dialog", "answered", 2)]


@pytest.mark.integration
def test_a_review_with_an_unticked_tab_stops_the_attempt_unsent(store, benchmark, monkeypatch):
    draft = claude_draft(
        store,
        benchmark,
        screen_step(screen_reply(key="Enter", target="Red"), COLOUR.question),
        screen_step(screen_reply(key="Enter", target="Submit answers"), "Submit answers"),
    )
    ui = TabbedMenuUI((COLOUR,), last=RECORDED_REVIEW)
    ui.title = lambda: f"  Ask  {'' if ui.answers else '\u2190 '}Colour   Submit"
    capture, _, _ = run_screen(store, draft, monkeypatch, ui)
    assert (capture.stop_reason, ui.answers, ui.answer) == ("needs_input", ["Red"], None)
    assert capture.feedback is None


class ScrolledTabsUI(TabbedMenuUI):
    def title(self):
        return super().title().replace("Ask  ", "Ask  \u2190 ")


@pytest.mark.integration
def test_a_screen_answer_is_not_recorded_while_the_menu_is_still_unsent(
    store, benchmark, monkeypatch
):
    draft = claude_draft(
        store,
        benchmark,
        screen_step(screen_reply(key="Enter", target="Red"), COLOUR.question),
    )
    ui = ScrolledTabsUI((COLOUR,), last="  Everything answered\n\n  y to send")
    capture, _, _ = run_screen(store, draft, monkeypatch, ui)
    assert (capture.stop_reason, ui.answers, ui.answer) == ("needs_input", ["Red"], None)
    assert capture.feedback is None


def simulated_user_requests(capture, blobs):
    return [
        json.loads(blobs[f"evidence/simulated-user/{call.call_id}/000001-request.json"])
        for call in capture.role_calls
        if call.role == "simulated_user"
    ]


@pytest.mark.integration
def test_an_answered_menu_is_told_to_the_next_menu_and_the_next_turn(store, benchmark, monkeypatch):
    from dryheave.role_models import ScriptStep

    draft = claude_draft(
        store,
        benchmark,
        ScriptStep(assistant=AUTH.question, decision=dialog_reply(text="Use mutual TLS")),
        ScriptStep(assistant=SCOPE.question, decision=dialog_reply("Critical only")),
        *benchmark.simulated_user.script,
    )
    ui = ClaudeQuestionUI((AUTH, SCOPE))
    capture, _, blobs = run_screen(store, draft, monkeypatch, ui)
    assert (capture.stop_reason, capture.accepted_turns) == ("simulated_user_stop", 2)
    auth = {"after_user_message": 1, "question": AUTH.question, "text": "Use mutual TLS"}
    scope = {"after_user_message": 1, "question": SCOPE.question, "choices": ["Critical only"]}
    requests = simulated_user_requests(capture, blobs)
    assert "answered_menus" not in requests[0]
    assert [request["answered_menus"] for request in requests[1:]] == [
        [auth],
        [auth, scope],
        [auth, scope],
    ]
    assert [message.role for message in capture.dialogue] == ["user", "assistant"] * 2


@pytest.mark.integration
def test_a_nudge_is_told_the_menu_answered_before_it(
    store, graded_benchmark, tmp_path, monkeypatch
):
    from dryheave.role_models import ScriptStep

    draft = broken_then_fixed(done_check_benchmark(store, graded_benchmark, tmp_path)[0])
    draft = claude_draft(
        store,
        draft,
        ScriptStep(assistant=AUTH.question, decision=dialog_reply("OAuth")),
        *draft.simulated_user.script,
    )
    dialog_fixture(monkeypatch, {draft.fixture[0].prompt.strip(): ClaudeQuestionUI((AUTH,))})
    result = run_bench(store, create_bench(store, draft), options=follow_up_options(), host=HOST)
    capture = load_capture(store, result.pending_grading[0])
    assert capture.stop_reason == "done_check_passed"
    blobs = store.read_blobs(result.pending_grading[0])
    (nudge,) = [item for item in simulated_user_requests(capture, blobs) if "nudges" in item]
    assert nudge["answered_menus"] == [
        {"after_user_message": 1, "question": AUTH.question, "choices": ["OAuth"]}
    ]


@pytest.mark.integration
def test_a_rejected_menu_answer_is_never_told_as_answered(store, benchmark, monkeypatch):
    from dryheave.role_models import ScriptStep

    draft = claude_draft(
        store,
        benchmark,
        ScriptStep(assistant=AUTH.question, decision=dialog_reply("Passwords")),
        ScriptStep(assistant=AUTH.question, decision=dialog_reply("OAuth")),
        *benchmark.simulated_user.script,
    )
    capture, _, blobs = run_screen(store, draft, monkeypatch, ClaudeQuestionUI((AUTH,)))
    _, retried, later, _ = simulated_user_requests(capture, blobs)
    assert "answered_menus" not in retried
    assert [menu["choices"] for menu in later["answered_menus"]] == [["OAuth"]]


@pytest.mark.integration
def test_a_menu_answer_is_told_only_once_its_review_is_sent(store, benchmark, monkeypatch):
    from dryheave.role_models import ScriptStep

    draft = claude_draft(
        store,
        benchmark,
        ScriptStep(assistant=COLOUR.question, decision=dialog_reply("Red")),
        screen_step(screen_reply(key="Enter", target="Send"), "Everything answered"),
        *benchmark.simulated_user.script,
    )
    ui = TabbedMenuUI((COLOUR,), last=UNSEEN_REVIEW)
    capture, _, blobs = run_screen(store, draft, monkeypatch, ui)
    _, review, later, _ = simulated_user_requests(capture, blobs)
    assert "answered_menus" not in review
    colour, sent = later["answered_menus"]
    assert colour == {"after_user_message": 1, "question": COLOUR.question, "choices": ["Red"]}
    assert "Everything answered" in sent["screen"]
    assert sent["screen_target"] == "Send"


@pytest.mark.integration
def test_a_screen_answered_key_by_key_is_told_with_the_keys_sent(store, benchmark, monkeypatch):
    keys = ("Down", "Down", "Enter")
    draft = claude_draft(
        store,
        benchmark,
        *(
            screen_step(screen_reply(key=key, target="Nightly"), "Which release channel?")
            for key in keys
        ),
        *benchmark.simulated_user.script,
    )
    capture, _, blobs = run_screen(store, draft, monkeypatch, QuestionsUI(CHANNEL))
    requests = simulated_user_requests(capture, blobs)
    assert requests[-2]["answered_menus"] == [
        {
            "after_user_message": 1,
            "screen": CHANNEL.strip(),
            "screen_target": "Nightly",
            "screen_actions": [{"key": key} for key in keys],
        }
    ]
    assert all("answered_menus" not in request for request in requests[:-2])
