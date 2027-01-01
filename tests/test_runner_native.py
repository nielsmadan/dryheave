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
