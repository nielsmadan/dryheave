import json
import os
import signal
import sys
import time
import traceback
from collections.abc import Callable
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path
from typing import NamedTuple
from uuid import uuid4

import psutil
import pytest

from conftest import HOST
from dryheave.benches import create_bench
from dryheave.drivers.artifacts import ArtifactWriter
from dryheave.drivers.base import TerminalTimeoutError, TransportError
from dryheave.drivers.fake import FakeEventSource
from dryheave.drivers.models import DriverLimits, ProcessIdentity
from dryheave.drivers.terminal_protocol import Run
from dryheave.drivers.tui_test import TuiTestTerminal
from dryheave.errors import InputError, LimitError
from dryheave.fixture_agent import FixtureTerminal
from dryheave.models import AgentKind
from dryheave.process_ownership import ProcessOwner
from dryheave.runner import load_capture, run_bench
from dryheave.runner_models import RunBudget, RunOptions


@pytest.mark.integration
def test_native_wiring_builds_log_source_before_launch_and_preserves_plan(
    store, benchmark, monkeypatch
):
    source = FakeEventSource([])
    order = []
    launched = []
    runtimes = []

    class Owner:
        def publish(self, on_identities, *, force=False):
            return None

    class Terminal(FixtureTerminal):
        def __init__(self, runtime, *, limits):
            super().__init__(benchmark.fixture, source, AgentKind.CODEX)
            self.artifacts = ArtifactWriter(runtime, limits.max_artifact_bytes)
            self.owner = Owner()
            self.session = "synthetic-native"
            self.runtime = runtime
            runtimes.append(runtime)

        def start(self, plan, environment):
            order.append("launch")
            launched.append((plan, environment))
            observed = (
                super()
                .start(plan, environment)
                .model_copy(
                    update={
                        "transport": "synthetic-native",
                        "daemon": ProcessIdentity(pid=9999999, created=1.0),
                    }
                )
            )
            self.artifacts.record("launch-observed", observed)
            return observed

    def logs(root, agent, artifacts, *, limits):
        order.append("log-source")
        assert root.parent.is_dir()
        assert root.name == "sessions"
        assert agent == AgentKind.CODEX
        return source

    monkeypatch.setattr("dryheave.runner_attempt.TuiTestTerminal", Terminal)
    monkeypatch.setattr("dryheave.runner_attempt.NativeLogSource", logs)
    runtime = Path(".cache") / ("n" + uuid4().hex[:3])
    identifier = create_bench(store, benchmark)
    result = run_bench(
        store,
        identifier,
        options=RunOptions(mode="native", runtime_root=str(runtime)),
        host=HOST,
    )
    captured = load_capture(store, result.pending_grading[0])
    assert order == ["log-source", "launch"]
    assert (captured.mode, captured.launch.transport, captured.accepted_turns) == (
        "native",
        "synthetic-native",
        2,
    )
    plan, environment = launched[0]
    assert plan == captured.launch_plan
    assert environment["CODEX_HOME"] == plan.config_roots["config"]
    assert result.attempts[0].terminal_session == "synthetic-native"
    assert runtimes == [runtime.absolute() / (result.attempts[0].runtime or "")]


@pytest.mark.integration
@pytest.mark.parametrize("terminal_closed", [False, True])
def test_lost_launch_acknowledgement_requires_terminal_reconciliation(
    store, benchmark, monkeypatch, terminal_closed
):
    source = FakeEventSource([])
    launches = []

    class Owner:
        def publish(self, on_identities, *, force=False):
            return None

    class Terminal(FixtureTerminal):
        def __init__(self, runtime, *, limits):
            super().__init__(benchmark.fixture, source, AgentKind.CODEX)
            self.artifacts = ArtifactWriter(runtime, limits.max_artifact_bytes)
            self.owner = Owner()
            self.session = "unacknowledged-fixture"

        def start(self, plan, environment):
            launches.append(plan)
            raise TransportError("Launch acknowledgement lost before daemon identity.")

        def close(self):
            return (
                super()
                .close()
                .model_copy(
                    update={
                        "terminal_closed": terminal_closed,
                        "errors": () if terminal_closed else ("terminal_close_failed",),
                    }
                )
            )

    monkeypatch.setattr("dryheave.runner_attempt.TuiTestTerminal", Terminal)
    monkeypatch.setattr("dryheave.runner_attempt.NativeLogSource", lambda *args, **kwargs: source)
    result = run_bench(
        store,
        create_bench(store, benchmark.model_copy(update={"repetitions": 2})),
        options=RunOptions(
            mode="native",
            runtime_root=str(Path(".cache") / ("l" + uuid4().hex[:3])),
        ),
        host=HOST,
    )
    expected = 2 if terminal_closed else 1
    assert len(launches) == len(result.attempts) == expected
    assert len(result.unstarted_trials) == 2 - expected
    captured = load_capture(store, result.pending_grading[0])
    assert captured.launch is None
    assert captured.accepted_turns == 0
    assert captured.cleanup.known_writers_stopped
    assert captured.cleanup.terminal_closed is terminal_closed
    if terminal_closed:
        assert captured.workspace.complete
        assert run_bench(store, resume=result.run_id, host=HOST) == result
    else:
        assert captured.cleanup.errors == ("terminal_close_failed",)
        assert captured.workspace.complete is False
        assert captured.evidence_omissions == ("cleanup_unresolved",)
        with pytest.raises(InputError, match="reconciliation before another agent launch"):
            run_bench(store, resume=result.run_id, host=HOST)


@pytest.mark.integration
def test_terminal_owner_publishes_pending_identities_before_each_simulated_user_call(
    store, benchmark, monkeypatch
):
    source = FakeEventSource([])
    events: list[tuple[str, bool]] = []

    class Owner:
        def publish(self, on_identities, *, force=False):
            events.append(("publish", force))

    class Terminal(FixtureTerminal):
        def __init__(self, runtime, *, limits):
            super().__init__(benchmark.fixture, source, AgentKind.CODEX)
            self.artifacts = ArtifactWriter(runtime, limits.max_artifact_bytes)
            self.owner = Owner()
            self.session = "owner-publish-fixture"

    import dryheave.runner_attempt as runner_attempt_module

    real_invoke_role = runner_attempt_module.invoke_role

    def recording_invoke_role(*args, **kwargs):
        events.append(("invoke", False))
        return real_invoke_role(*args, **kwargs)

    monkeypatch.setattr("dryheave.runner_attempt.TuiTestTerminal", Terminal)
    monkeypatch.setattr("dryheave.runner_attempt.NativeLogSource", lambda *a, **k: source)
    monkeypatch.setattr("dryheave.runner_attempt.invoke_role", recording_invoke_role)
    identifier = create_bench(store, benchmark)
    result = run_bench(
        store,
        identifier,
        options=RunOptions(
            mode="native",
            runtime_root=str(Path(".cache") / ("o" + uuid4().hex[:3])),
        ),
        host=HOST,
    )
    captured = load_capture(store, result.pending_grading[0])
    assert captured.accepted_turns == 2
    invoked = [index for index, (name, _) in enumerate(events) if name == "invoke"]
    assert invoked
    for index in invoked:
        assert events[index - 1] == ("publish", True)


def real_terminal(monkeypatch, tmp_path, program, *, hang_after_run=False):
    script = tmp_path / "agent.py"
    script.write_text(program)

    class Terminal(TuiTestTerminal):
        def start(self, plan, environment):
            argv = (sys.executable, str(script))
            return super().start(plan.model_copy(update={"argv": argv}), environment)

        def _call(self, request, *, allowance=0):
            data = super()._call(request, allowance=allowance)
            if hang_after_run and isinstance(request, Run):
                time.sleep(60)
            return data

    monkeypatch.setattr("dryheave.runner_attempt.TuiTestTerminal", Terminal)


@pytest.mark.integration
def test_a_native_run_keeps_the_evidence_of_the_packaged_terminal(
    store, benchmark, monkeypatch, tmp_path, short_runtime
):
    real_terminal(monkeypatch, tmp_path, "print('made-up agent')")
    result = run_bench(
        store,
        create_bench(store, benchmark),
        options=RunOptions(runtime_root=str(short_runtime)),
        host=HOST,
    )
    identifier = result.pending_grading[0]
    captured = load_capture(store, identifier)
    assert (captured.stop_reason, captured.launch.transport_version) == (
        "exited",
        version("tui-test"),
    )
    assert (captured.cleanup.terminal_closed, captured.cleanup.known_writers_stopped) == (
        True,
        True,
    )
    assert captured.launch.daemon.pid in {item.pid for item in captured.cleanup.owned}
    kinds = {name.partition("-")[2] for name in captured.evidence_files if "/transport/" in name}
    assert {
        "launch-intent.json",
        "launch-observed.json",
        "command.json",
        "screen.json",
        "cleanup.json",
    } <= kinds
    assert [name for name in captured.evidence_files if name.endswith(".cast")]
    assert [name for name in captured.evidence_files if name.endswith("/trace.json")]


STUBBORN = """
import os, pathlib, signal, time
for name in (signal.SIGHUP, signal.SIGTERM):
    signal.signal(name, signal.SIG_IGN)
pid_file = pathlib.Path({pid_file!r})
pid_file.with_suffix(".partial").write_text(str(os.getpid()))
pid_file.with_suffix(".partial").rename(pid_file)
time.sleep(60)
"""


class Running(NamedTuple):
    pid: int
    kill: Callable[[], None]
    terminal: psutil.Process
    agent: psutil.Process


@pytest.fixture
def running_dryheave(store, benchmark, monkeypatch, tmp_path, short_runtime):
    @contextmanager
    def run(evidence, **options):
        pid_file = tmp_path / "pid"
        real_terminal(monkeypatch, tmp_path, STUBBORN.format(pid_file=str(pid_file)), **options)
        identifier = create_bench(store, benchmark)
        dryheave = os.fork()
        if dryheave == 0:
            try:
                run_bench(
                    store,
                    identifier,
                    options=RunOptions(runtime_root=str(short_runtime)),
                    host=HOST,
                )
            except Exception:  # noqa: BLE001
                traceback.print_exc()
            finally:
                os._exit(1)
        reaped = False

        def kill():
            nonlocal reaped
            if not reaped:
                os.kill(dryheave, signal.SIGKILL)
                os.waitpid(dryheave, 0)
                reaped = True

        try:
            deadline = time.monotonic() + 30
            while not list(short_runtime.glob(f"*/*-{evidence}.json")) or not pid_file.exists():
                reaped = os.waitpid(dryheave, os.WNOHANG) != (0, 0)
                assert not reaped, "the run ended early"
                assert time.monotonic() < deadline
                time.sleep(0.05)
            launch = json.loads(next(short_runtime.glob("*/*-launch-intent.json")).read_bytes())
            agent = psutil.Process(int(pid_file.read_text()))
            yield Running(dryheave, kill, psutil.Process(launch["daemon"]["pid"]), agent)
        finally:
            kill()

    return run


def assert_resume_reconciles(store, run, *, errors=()):
    run_id = next((store.root / "runs").iterdir()).name
    result = run_bench(store, resume=run_id, host=HOST)
    captured = load_capture(store, result.pending_grading[0])
    assert not run.agent.is_running()
    assert captured.stop_reason == "interrupted"
    assert (captured.cleanup.known_writers_stopped, captured.cleanup.errors) == (True, errors)
    assert captured.launch.daemon.pid == run.terminal.pid


@pytest.mark.integration
@pytest.mark.parametrize(
    ("evidence", "hang_after_run"),
    [("screen", False), ("launch-intent", True)],
    ids=["interacting", "launching"],
)
def test_the_terminal_process_ends_the_agent_after_dryheave_was_killed(
    store, running_dryheave, evidence, hang_after_run
):
    with running_dryheave(evidence, hang_after_run=hang_after_run) as run:
        run.kill()
        _, alive = psutil.wait_procs([run.terminal, run.agent], timeout=20)
        assert alive == []
        assert_resume_reconciles(store, run)


@pytest.mark.integration
def test_a_resume_ends_the_agent_when_dryheave_and_the_terminal_process_were_killed(
    store, running_dryheave
):
    with running_dryheave("screen") as run:
        os.kill(run.pid, signal.SIGSTOP)
        run.terminal.kill()
        run.kill()
        psutil.wait_procs([run.terminal], timeout=20)
        assert run.agent.is_running()
        assert_resume_reconciles(store, run, errors=("terminal_process_died",))


@pytest.mark.integration
def test_a_resume_refuses_to_go_on_when_both_were_killed_before_the_agent_was_recorded(
    store, running_dryheave
):
    with running_dryheave("launch-intent", hang_after_run=True) as run:
        os.kill(run.pid, signal.SIGSTOP)
        run.terminal.kill()
        run.kill()
        psutil.wait_procs([run.terminal], timeout=20)
        run_id = next((store.root / "runs").iterdir()).name
        with pytest.raises(InputError, match="reconciliation before another agent launch"):
            run_bench(store, resume=run_id, host=HOST)
        run.agent.kill()


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (TerminalTimeoutError("Terminal lifetime limit exceeded."), ("timeout", None)),
        (
            LimitError("Terminal artifact or process limit exceeded."),
            ("error", "Terminal artifact or process limit exceeded."),
        ),
    ],
    ids=["lifetime", "artifact"],
)
def test_terminal_limit_maps_to_expected_stop_reason(
    store, benchmark, monkeypatch, short_runtime, error, expected
):
    class StoppingTerminal(FixtureTerminal):
        def __init__(self, runtime, *, limits=None):
            super().__init__((), FakeEventSource([]), AgentKind.CODEX)
            self.session = "fake-session"
            self.artifacts = ArtifactWriter(runtime, 1024 * 1024)
            self.owner = ProcessOwner()

        def state(self):
            raise error

    monkeypatch.setattr("dryheave.runner_attempt.TuiTestTerminal", StoppingTerminal)
    result = run_bench(
        store,
        create_bench(store, benchmark),
        options=RunOptions(mode="native", runtime_root=str(short_runtime)),
        host=HOST,
    )
    captured = load_capture(store, result.pending_grading[0])
    expected_stop, expected_error = expected
    assert captured.stop_reason == expected_stop
    if expected_error is None:
        assert captured.errors == ()
    else:
        assert any(expected_error in item for item in captured.errors)


def test_done_check_longer_than_remaining_time_keeps_terminal_alive(
    store, benchmark, monkeypatch, short_runtime
):
    now = [100.0]
    monkeypatch.setattr("dryheave.drivers.tui_test.time.monotonic", lambda: now[0])
    monkeypatch.setattr("dryheave.drivers.session.time.monotonic", lambda: now[0])
    monkeypatch.setattr("dryheave.runner_attempt.time.monotonic", lambda: now[0])
    observed = {}

    class WatchedTerminal(TuiTestTerminal):
        def __init__(self, runtime, *, limits=None):
            super().__init__(
                runtime,
                limits=(limits or DriverLimits()).model_copy(
                    update={"duration_seconds": 10.0, "poll_seconds": 0.01, "cleanup_seconds": 0.1}
                ),
            )
            self.fixture = FixtureTerminal(benchmark.fixture, FakeEventSource([]), AgentKind.CODEX)
            observed["terminal"] = self
            observed["initial_deadline"] = self.deadline

        def start(self, plan, environment):
            return self.fixture.start(plan, environment)

        def state(self):
            self._check()
            return self.fixture.state()

        def paste(self, text):
            self._check()
            self.fixture.paste(text)

        def enter(self):
            self._check()
            self.fixture.enter()

        def close(self):
            self.watchdog_stop.set()
            self.watchdog.join(timeout=2)
            return self.fixture.close()

    def fake_check_once(self, done_check_id, inherited, private, judged, deadline):
        now[0] += 15.0
        time.sleep(0.05)
        observed["watchdog_error_during_check"] = observed["terminal"].watchdog_error
        from dryheave.done_checks import DoneCheckResult
        from dryheave.judges import DoneCheck

        return (
            DoneCheckResult(
                check=DoneCheck(
                    done_check_id=done_check_id,
                    turn=self.accepted,
                    snapshot_digest="0" * 64,
                    input_digest="0" * 64,
                    status="completed",
                    judgments=(),
                ),
                calls=(),
                seconds=15.0,
            ),
            0,
        )

    monkeypatch.setattr("dryheave.runner_attempt.TuiTestTerminal", WatchedTerminal)
    monkeypatch.setattr("dryheave.runner_attempt.TrialExecution._check_once", fake_check_once)
    monkeypatch.setattr(
        "dryheave.runner_attempt.NativeLogSource",
        lambda *_args, **_kwargs: observed["terminal"].fixture.source,
    )
    result = run_bench(
        store,
        create_bench(store, benchmark),
        options=RunOptions(
            mode="native",
            runtime_root=str(short_runtime),
            budget=RunBudget(max_done_checks=1),
        ),
        host=HOST,
    )
    captured = load_capture(store, result.pending_grading[0])
    assert captured.stop_reason == "done_check_passed"
    assert observed["watchdog_error_during_check"] is None
    assert observed["terminal"].deadline == pytest.approx(observed["initial_deadline"] + 15.0)


def test_runner_reports_stalled_call_to_progress_journal_capture_grading_and_report(
    store, benchmark, short_runtime, monkeypatch
):
    from dryheave.drivers.codex import CodexAdapter
    from dryheave.drivers.models import Screen
    from dryheave.grading import grade_run
    from dryheave.journals import RunStore
    from dryheave.report_html import render_report_html
    from dryheave.reports import report_run
    from dryheave.serialization import canonical_json

    now = [0.0]
    messages: list[str] = []
    source = FakeEventSource([])

    class ClockTerminal(FixtureTerminal):
        def __init__(self, runtime, *, limits):
            super().__init__([], source, AgentKind.CODEX)
            self.artifacts = ArtifactWriter(runtime, limits.max_artifact_bytes)
            self.session = "fake-stall"
            self.current = Screen(text="\u203a", exited=None)

            class Owner:
                def publish(self, on_identities, *, force=False):
                    return None

            self.owner = Owner()
            self.deadline = limits.duration_seconds
            self.wait_polls = 0
            self.adapter = CodexAdapter()
            self.finished_sent = False

        def paste(self, text):
            self.pastes.append(text)
            self.current = Screen(text="\u203a " + text, exited=None)

        def enter(self):
            self.enters += 1
            self.current = Screen(text="Working\n\u203a", exited=None)
            open_records = [
                {
                    "type": "session_meta",
                    "payload": {"id": "root", "cwd": self.plan.cwd},
                },
                {
                    "type": "event_msg",
                    "payload": {"type": "task_started", "turn_id": "t1"},
                },
                {
                    "type": "event_msg",
                    "payload": {"type": "user_message", "message": self.pastes[-1]},
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "id": "fc-1",
                        "call_id": "call-hang",
                        "name": "shell",
                        "status": "completed",
                        "arguments": json.dumps({"command": "pytest -q --slow"}),
                    },
                },
            ]
            source.batches.append(
                [event for record in open_records for event in self.adapter.feed(record)]
            )

        def state(self):
            if self.enters and not self.finished_sent:
                self.wait_polls += 1
                if self.wait_polls == 2:
                    now[0] += 600.0
                    self.current = Screen(text="Spinner /\n\u203a", exited=None)
                elif self.wait_polls == 4:
                    self.finished_sent = True
                    now[0] += 120.0
                    close_records = [
                        {
                            "type": "response_item",
                            "payload": {
                                "type": "function_call_output",
                                "id": "fco-1",
                                "call_id": "call-hang",
                                "output": "ok",
                            },
                        },
                        {
                            "type": "event_msg",
                            "payload": {"type": "agent_message", "message": "Done."},
                        },
                        {
                            "type": "event_msg",
                            "payload": {
                                "type": "task_complete",
                                "turn_id": "t1",
                                "last_agent_message": "Done.",
                            },
                        },
                    ]
                    source.batches.append(
                        [event for record in close_records for event in self.adapter.feed(record)]
                    )
            return self.current

    monkeypatch.setattr("dryheave.runner_attempt.time.monotonic", lambda: now[0])
    monkeypatch.setattr("dryheave.drivers.session.time.monotonic", lambda: now[0])
    for_duration = DriverLimits.for_duration
    monkeypatch.setattr(
        "dryheave.runner_attempt.DriverLimits.for_duration",
        lambda _seconds: for_duration(1200.0),
    )
    monkeypatch.setattr("dryheave.runner_attempt.TuiTestTerminal", ClockTerminal)
    monkeypatch.setattr(
        "dryheave.runner_attempt.NativeLogSource",
        lambda *_args, **_kwargs: source,
    )
    result = run_bench(
        store,
        create_bench(store, benchmark),
        options=RunOptions(
            mode="native",
            runtime_root=str(short_runtime),
            budget=RunBudget(max_turns=1, max_done_checks=0),
        ),
        host=HOST,
        progress=messages.append,
    )
    assert len(messages) == 1
    assert "still running after 10m 00s" in messages[0]
    assert "main agent running shell: pytest -q --slow" in messages[0]

    journal = RunStore(store.root).inspect(result.run_id)
    stall_events = [event for event in journal.events if event.event == "stalled-call"]
    assert len(stall_events) == 1
    assert stall_events[0].data["command"] == "pytest -q --slow"

    captured = load_capture(store, result.pending_grading[0])
    assert len(captured.stalled_calls) == 1
    assert (
        captured.stalled_calls[0].status,
        captured.stalled_calls[0].reported_after_seconds,
        captured.stalled_calls[0].duration_seconds,
    ) == ("finished", 600.0, 720.0)
    assert b"stalled_calls" in canonical_json(captured)

    grade_run(store, result.run_id)
    report = report_run(store, result.run_id)
    attempt = report.attempts[0]
    assert len(attempt.stalled_calls) == 1
    assert attempt.result is not None
    assert attempt.result.stalled_calls == captured.stalled_calls
    html = render_report_html([(report, None)], {})
    assert "<h2>Stalled or timed-out commands</h2>" in html
    assert "shell: pytest -q --slow" in html
    assert "12m 00s" in html


@pytest.mark.parametrize(
    ("elapsed", "expect_reported"),
    [(120.0, None), (700.0, 600.0)],
    ids=["under-10m", "over-10m"],
)
def test_timeout_freezes_open_calls_before_close_drains_aborted_or_error_result(
    store, benchmark, short_runtime, monkeypatch, elapsed, expect_reported
):
    from dryheave.drivers.codex import CodexAdapter
    from dryheave.drivers.models import Screen

    now = [0.0]
    source = FakeEventSource([])
    adapter = CodexAdapter()

    if expect_reported is not None:
        call_finished = {
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "id": "fc-early",
                "call_id": "call-early",
                "name": "shell",
                "status": "completed",
                "arguments": json.dumps({"command": "pytest -q early"}),
            },
        }
        call_finished_out = {
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "id": "fco-early",
                "call_id": "call-early",
                "output": "ok",
            },
        }
    else:
        call_finished = None
        call_finished_out = None

    class TimeoutTerminal(FixtureTerminal):
        def __init__(self, runtime, *, limits):
            super().__init__([], source, AgentKind.CODEX)
            self.artifacts = ArtifactWriter(runtime, limits.max_artifact_bytes)
            self.session = "fake-timeout"
            self.current = Screen(text="\u203a", exited=None)

            class Owner:
                def publish(self, on_identities, *, force=False):
                    return None

            self.owner = Owner()
            self.deadline = limits.duration_seconds
            self.wait_polls = 0

        def paste(self, text):
            self.pastes.append(text)
            self.current = Screen(text="\u203a " + text, exited=None)

        def enter(self):
            self.enters += 1
            self.current = Screen(text="Working\n\u203a", exited=None)
            open_records = [
                {"type": "session_meta", "payload": {"id": "root", "cwd": self.plan.cwd}},
                {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}},
                {
                    "type": "event_msg",
                    "payload": {"type": "user_message", "message": self.pastes[-1]},
                },
                *([] if call_finished is None else [call_finished]),
                {
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "id": "fc-open",
                        "call_id": "call-open",
                        "name": "shell",
                        "status": "completed",
                        "arguments": json.dumps({"command": "sleep 9999"}),
                    },
                },
            ]
            source.batches.append(
                [event for record in open_records for event in adapter.feed(record)]
            )

        def state(self):
            if self.enters:
                self.wait_polls += 1
                if expect_reported is not None and self.wait_polls == 2:
                    now[0] += expect_reported
                elif expect_reported is not None and self.wait_polls == 3:
                    now[0] += 30.0
                    source.batches.append(list(adapter.feed(call_finished_out)))
                elif self.wait_polls >= (4 if expect_reported is not None else 2):
                    now[0] = elapsed
            return self.current

        def close(self):
            now[0] += 5.0
            close_records = [
                {
                    "type": "response_item",
                    "payload": {
                        "type": "function_call_output",
                        "id": "fco-open",
                        "call_id": "call-open",
                        "output": "error: terminated",
                    },
                },
                {"type": "event_msg", "payload": {"type": "turn_aborted", "turn_id": "t1"}},
            ]
            source.batches.append(
                [event for record in close_records for event in adapter.feed(record)]
            )
            return super().close()

    monkeypatch.setattr("dryheave.runner_attempt.time.monotonic", lambda: now[0])
    monkeypatch.setattr("dryheave.drivers.session.time.monotonic", lambda: now[0])
    for_duration = DriverLimits.for_duration
    monkeypatch.setattr(
        "dryheave.runner_attempt.DriverLimits.for_duration",
        lambda _seconds: for_duration(elapsed),
    )
    monkeypatch.setattr("dryheave.runner_attempt.TuiTestTerminal", TimeoutTerminal)
    monkeypatch.setattr(
        "dryheave.runner_attempt.NativeLogSource",
        lambda *_args, **_kwargs: source,
    )
    result = run_bench(
        store,
        create_bench(store, benchmark),
        options=RunOptions(
            mode="native",
            runtime_root=str(short_runtime),
            budget=RunBudget(max_turns=1, max_done_checks=0),
        ),
        host=HOST,
        progress=lambda _msg: None,
    )
    captured = load_capture(store, result.pending_grading[0])
    assert captured.stop_reason == "timeout"
    by_id = {item.tool_call_id: item for item in captured.stalled_calls}
    assert set(by_id) == (
        {"call-early", "call-open"} if expect_reported is not None else {"call-open"}
    )
    call = by_id["call-open"]
    assert (
        call.command,
        call.status,
        call.reported_after_seconds,
        call.duration_seconds,
        call.at_timeout,
    ) == ("sleep 9999", "open", expect_reported, elapsed, True)
    if expect_reported is not None:
        early = by_id["call-early"]
        assert (
            early.command,
            early.status,
            early.reported_after_seconds,
            early.duration_seconds,
            early.at_timeout,
        ) == ("pytest -q early", "finished", 600.0, 630.0, False)


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(("met", False, 1, "done_check_passed"), id="met-passes"),
        pytest.param(("unmet", False, 1, "timeout"), id="unmet-times-out"),
        pytest.param(("met", True, 1, "timeout"), id="follow-up-times-out"),
        pytest.param(("met", False, 0, "timeout"), id="no-done-checks-times-out"),
    ],
)
def test_runner_runs_done_check_when_limit_hits_during_moved_command_hold(
    store, benchmark, monkeypatch, short_runtime, case
):
    from conftest import capture_profile
    from dryheave.bench_models import VariantSpec
    from dryheave.case_file import FollowUp
    from dryheave.cases import load_case, put_frozen_case
    from dryheave.done_checks import DoneCheckResult
    from dryheave.drivers.claude import ClaudeAdapter
    from dryheave.drivers.models import Screen
    from dryheave.journals import RunStore
    from dryheave.judges import CriterionJudgment, DoneCheck
    from dryheave.profile_models import NativeRecipe
    from dryheave.profiles import CaptureSpec

    verdict, follow_up, max_done_checks, expected_stop = case

    now = [100.0]
    monkeypatch.setattr("dryheave.drivers.tui_test.time.monotonic", lambda: now[0])
    monkeypatch.setattr("dryheave.drivers.session.time.monotonic", lambda: now[0])
    monkeypatch.setattr("dryheave.runner_attempt.time.monotonic", lambda: now[0])

    claude_profile = capture_profile(
        store,
        CaptureSpec(
            recipe=NativeRecipe(
                agent=AgentKind.CLAUDE, executable=sys.executable, version="2.1.355"
            )
        ),
    )
    store.set_alias("claude-agent", claude_profile)

    if follow_up:
        orig_case_id = store.resolve("task")
        loaded = load_case(store, orig_case_id)
        blobs = {
            name: store.read_blob_bounded(orig_case_id, name, limit=1024 * 1024)
            for name in loaded.frozen.files
        }
        phase = loaded.frozen.case.phase[0].model_copy(
            update={"follow_up": (FollowUp(prompt="Add a second greeting."),)}
        )
        updated = loaded.frozen.case.model_copy(update={"phase": (phase,)})
        case_id = put_frozen_case(
            store,
            loaded.frozen.model_copy(update={"case": updated}),
            blobs,
        )
        store.set_alias("task-followup", case_id)
        case_alias = "task-followup"
    else:
        case_alias = "task"

    bench = benchmark.model_copy(
        update={
            "name": f"Moved-{verdict}-{follow_up}",
            "cases": (case_alias,),
            "variants": (VariantSpec(name="base", profile="claude-agent"),),
        }
    )
    source = FakeEventSource([])
    adapter = ClaudeAdapter()
    observed = {"done_checks": 0, "sim_calls": 0}

    class WatchedClaudeTerminal(TuiTestTerminal):
        def __init__(self, runtime, *, limits=None):
            super().__init__(
                runtime,
                limits=(limits or DriverLimits()).model_copy(
                    update={"duration_seconds": 10.0, "poll_seconds": 0.01, "cleanup_seconds": 0.1}
                ),
            )
            self.current = Screen(text="\u276f", exited=None)
            self.pastes: list[str] = []
            self.enters = 0
            self.plan = None
            self.wait_polls = 0
            observed["terminal"] = self

        def start(self, plan, environment):
            self.plan = plan
            from dryheave.drivers.models import LaunchObservation

            return LaunchObservation(
                transport="synthetic-native",
                transport_version="0.1.2",
                session=self.session,
                runtime=str(self.runtime),
                requested_profile_id=plan.profile_id,
                requested_argv=plan.argv,
                requested_cwd=plan.cwd,
            )

        def state(self):
            self._check()
            if self.enters:
                self.wait_polls += 1
                if self.wait_polls == 2:
                    now[0] = 109.5
            return self.current

        def paste(self, text):
            self._check()
            self.pastes.append(text)
            self.current = Screen(text=f"\u276f {text}", exited=None)

        def enter(self):
            self._check()
            self.enters += 1
            self.current = Screen(text="Working\n\u276f", exited=None)
            records = [
                {
                    "type": "user",
                    "uuid": "h1",
                    "sessionId": "root",
                    "cwd": self.plan.cwd,
                    "message": {"role": "user", "content": self.pastes[-1]},
                },
                {
                    "type": "assistant",
                    "uuid": "a1",
                    "parentUuid": "h1",
                    "sessionId": "root",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "u1",
                                "name": "Bash",
                                "input": {"command": "python server.py"},
                            }
                        ],
                        "stop_reason": "tool_use",
                    },
                },
                {
                    "type": "user",
                    "uuid": "r1",
                    "parentUuid": "a1",
                    "sessionId": "root",
                    "message": {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": "u1", "content": "Moved."}
                        ],
                    },
                    "toolUseResult": {
                        "stdout": "",
                        "stderr": "",
                        "interrupted": False,
                        "backgroundTaskId": "b-srv",
                        "timedOutAfterMs": 180000,
                        "backgroundLimitMs": 1800000,
                    },
                },
                {
                    "type": "assistant",
                    "uuid": "a2",
                    "parentUuid": "r1",
                    "sessionId": "root",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Done."}],
                        "stop_reason": "end_turn",
                    },
                },
                {
                    "type": "system",
                    "subtype": "turn_duration",
                    "uuid": "d1",
                    "parentUuid": "a2",
                    "sessionId": "root",
                    "pendingBackgroundAgentCount": 0,
                },
            ]
            source.batches.append([event for record in records for event in adapter.feed(record)])

        def close(self):
            self.watchdog_stop.set()
            self.watchdog.join(timeout=2)
            from dryheave.drivers.models import CleanupReport

            return CleanupReport(
                terminal_closed=True, known_writers_stopped=True, coverage="fixture"
            )

    def fake_check_once(self, done_check_id, inherited, private, judged, deadline):
        observed["done_checks"] += 1
        observed["watchdog_error_during_check"] = observed["terminal"].watchdog_error
        return (
            DoneCheckResult(
                check=DoneCheck(
                    done_check_id=done_check_id,
                    turn=self.accepted,
                    snapshot_digest="0" * 64,
                    input_digest="0" * 64,
                    status="completed",
                    judgments=(
                        CriterionJudgment(
                            criterion_id="punctuation",
                            verdict=verdict,
                            observation="Checked.",
                            evidence="e1",
                        ),
                    ),
                ),
                calls=(),
                seconds=0.1,
            ),
            0,
        )

    import dryheave.runner_attempt as runner_attempt_module

    real_invoke_role = runner_attempt_module.invoke_role

    def counting_invoke_role(*args, **kwargs):
        observed["sim_calls"] += 1
        return real_invoke_role(*args, **kwargs)

    for_duration = DriverLimits.for_duration
    monkeypatch.setattr(
        "dryheave.runner_attempt.DriverLimits.for_duration",
        lambda _seconds: for_duration(10.0),
    )
    monkeypatch.setattr("dryheave.runner_attempt.TuiTestTerminal", WatchedClaudeTerminal)
    monkeypatch.setattr("dryheave.runner_attempt.NativeLogSource", lambda *_a, **_kw: source)
    monkeypatch.setattr("dryheave.runner_attempt.TrialExecution._check_once", fake_check_once)
    monkeypatch.setattr("dryheave.runner_attempt.invoke_role", counting_invoke_role)

    result = run_bench(
        store,
        create_bench(store, bench),
        options=RunOptions(
            mode="native",
            runtime_root=str(short_runtime),
            follow_ups=follow_up,
            budget=RunBudget(max_done_checks=max_done_checks),
        ),
        host=HOST,
    )
    captured = load_capture(store, result.pending_grading[0])
    assert captured.stop_reason == expected_stop
    assert observed["done_checks"] == max_done_checks
    if max_done_checks:
        assert observed["watchdog_error_during_check"] is None
    assert observed["sim_calls"] == 0
    assert captured.accepted_turns == 1
    journal = RunStore(store.root).inspect(result.run_id)
    assert [event for event in journal.events if event.event == "nudge"] == []
