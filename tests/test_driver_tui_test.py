import json
import os
import re
import signal
import subprocess
import sys
import time

import psutil
import pytest

from conftest import wait_until
from dryheave.drivers.base import DeliveryUncertain, TerminalTimeoutError, TransportError
from dryheave.drivers.models import DriverLimits, ProcessIdentity
from dryheave.drivers.terminal_link import Reply
from dryheave.drivers.terminal_protocol import LAUNCHING_MARKER
from dryheave.drivers.tui_test import TuiTestTerminal
from dryheave.errors import InputError, LimitError
from dryheave.models import AgentKind

LOST = Reply("timeout")


def answered(**data):
    return Reply("answered", data)


class Link:
    def __init__(self, *replies, exit_code=0):
        self.replies = list(replies)
        self.exit_code = exit_code
        self.asked_to_end = False
        self.owner = None
        self.stopped_before_exit = []
        self.requests = []
        self.seconds = []
        self.shared = []

    def request(self, request, *, seconds):
        given = request.model_dump()
        self.shared += given.pop("owned", ())
        self.requests.append((request.operation, *given.values()))
        self.seconds.append((request.operation, round(seconds)))
        return self.replies.pop(0) if self.replies else answered()

    def hang_up(self):
        self.requests.append(("hang_up",))
        self.asked_to_end = True

    def terminate(self):
        self.requests.append(("terminate",))
        self.asked_to_end = True

    def wait_exit(self, *, within):
        if self.asked_to_end:
            self.stopped_before_exit.append(self.owner.stopping.is_set())
        return self.exit_code if self.asked_to_end else None

    def release(self, *, within):
        return None


@pytest.fixture(autouse=True)
def long_runtime(monkeypatch):
    monkeypatch.setattr("dryheave.drivers.tui_test.MAX_RUNTIME_PATH_BYTES", 1000)


def terminal(tmp_path, *replies, limits=None, exit_code=0):
    transport = TuiTestTerminal(tmp_path / "terminal", limits=limits)
    link = Link(*replies, exit_code=exit_code)
    link.owner = transport.owner
    transport.link = link
    return transport


def test_a_codex_prompt_is_one_bracketed_paste(tmp_path):
    with terminal(tmp_path) as transport:
        transport.paste("-literal\nsecond")
        assert transport.link.requests == [("type", "\x1b[200~-literal\nsecond\x1b[201~")]


@pytest.mark.parametrize("agent", [AgentKind.CODEX, AgentKind.PI])
def test_clear_line_sends_ctrl_u_for_codex_and_pi(tmp_path, agent):
    transport = TuiTestTerminal(tmp_path / "terminal")
    transport.agent = agent
    link = Link()
    link.owner = transport.owner
    transport.link = link
    with transport:
        transport.clear_line()
        assert link.requests == [("press", "Ctrl+U")]


def test_exit_code_zero_is_an_exit(tmp_path):
    with terminal(tmp_path, answered(text="Done", exited=0)) as transport:
        screen = transport.state()
    assert (screen.exited, screen.text) == (0, "Done")


@pytest.mark.parametrize(
    "send",
    [
        lambda transport: transport.enter(),
        lambda transport: transport.press("Down"),
        lambda transport: transport.clear_line(),
        lambda transport: transport.paste("text"),
    ],
    ids=["enter", "press", "clear_line", "paste"],
)
def test_input_that_loses_its_acknowledgement_is_delivery_uncertain(tmp_path, send):
    with terminal(tmp_path, LOST) as transport, pytest.raises(DeliveryUncertain):
        send(transport)


def test_input_for_a_terminal_process_that_is_gone_is_an_error_not_an_uncertainty(tmp_path):
    with terminal(tmp_path, Reply("unsent", {"after": "ended"})) as transport:
        with pytest.raises(TransportError, match="no longer be reached") as raised:
            transport.paste("text")
        assert raised.type is TransportError


def test_processes_seen_by_dryheave_are_shared_once_with_the_terminal_process(
    tmp_path, monkeypatch
):
    seen = [ProcessIdentity(pid=1, created=1.0), ProcessIdentity(pid=2, created=2.0)]
    screen = answered(text="", exited=None)
    with terminal(tmp_path, screen, screen, screen) as transport:
        monkeypatch.setattr(transport.owner, "snapshot", lambda: tuple(seen[:1]))
        transport.state()
        transport.state()
        monkeypatch.setattr(transport.owner, "snapshot", lambda: tuple(seen))
        transport.state()
        assert [item["pid"] for item in transport.link.shared] == [1, 2]


def test_processes_are_shared_again_when_the_read_was_not_acknowledged(tmp_path, monkeypatch):
    seen = (ProcessIdentity(pid=1, created=1.0),)
    with terminal(tmp_path, LOST, answered(text="", exited=None)) as transport:
        monkeypatch.setattr(transport.owner, "snapshot", lambda: seen)
        transport.state()
        assert [item["pid"] for item in transport.link.shared] == [1, 1]


def test_a_terminal_process_that_refuses_to_prepare_names_the_reason_and_the_log(tmp_path):
    with (
        terminal(tmp_path, Reply("refused", {"kind": "InternalError"})) as transport,
        pytest.raises(TransportError, match=r"did not start: .*rejected.*terminal-stderr\.log"),
    ):
        transport._prepare()


def test_a_timed_out_state_read_is_retried_once(tmp_path):
    with terminal(tmp_path, LOST, answered(text="ready", exited=None)) as transport:
        assert transport.state().text == "ready"
        assert transport.link.requests == [("state",), ("state",)]


def test_two_timed_out_state_reads_are_delivery_uncertain(tmp_path):
    with terminal(tmp_path, LOST, LOST) as transport, pytest.raises(DeliveryUncertain):
        transport.state()


def test_a_state_with_a_wrong_exit_status_is_refused(tmp_path):
    with (
        terminal(tmp_path, answered(text="x", exited=False)) as transport,
        pytest.raises(TransportError, match="nullable"),
    ):
        transport.state()


def test_control_characters_are_refused_as_input(tmp_path):
    with terminal(tmp_path) as transport, pytest.raises(InputError, match="control"):
        transport.paste("\x1b[A")


def test_the_runtime_path_must_be_short(tmp_path, monkeypatch):
    monkeypatch.setattr("dryheave.drivers.tui_test.MAX_RUNTIME_PATH_BYTES", 70)
    with pytest.raises(InputError, match="70 bytes"):
        TuiTestTerminal(tmp_path / ("x" * 100))


def test_only_the_owning_process_may_use_the_terminal(tmp_path):
    with terminal(tmp_path) as transport:
        transport.owner_pid = -1
        with pytest.raises(TransportError, match="original persistent"):
            transport.state()


def expire(transport):
    transport.deadline = time.monotonic()


def outgrow(transport):
    (transport.runtime / "recording").write_text("too much")


@pytest.mark.parametrize(
    ("exceed", "expected_error", "timed_out"),
    [
        (expire, "Terminal lifetime limit exceeded.", True),
        (outgrow, "Terminal artifact or process limit exceeded.", False),
    ],
    ids=["lifetime", "artifact"],
)
def test_watchdog_stops_known_processes_without_caller_polling(
    tmp_path, exceed, expected_error, timed_out
):
    limits = DriverLimits(max_artifact_bytes=5, poll_seconds=0.01, cleanup_seconds=0.1)
    with terminal(tmp_path, limits=limits) as transport:
        exceed(transport)
        transport.watchdog.join(timeout=5)
        assert transport.watchdog_error == expected_error
        assert transport.watchdog_timed_out is timed_out
        assert transport.owner.stopping.is_set()
        assert transport.link.requests == [("terminate",)]
        assert transport.link.stopped_before_exit == [False]
        if timed_out:
            with pytest.raises(TerminalTimeoutError, match="lifetime"):
                transport.state()
        else:
            with pytest.raises(LimitError, match="artifact") as info:
                transport.state()
            assert not isinstance(info.value, TerminalTimeoutError)


def test_extend_deadline_keeps_terminal_alive_until_extended_limit(tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr("dryheave.drivers.tui_test.time.monotonic", lambda: now[0])
    limits = DriverLimits(duration_seconds=10, poll_seconds=0.01, cleanup_seconds=0.1)
    with terminal(tmp_path, answered(text="ok", exited=None), limits=limits) as transport:
        transport.extend_deadline(5.0)
        now[0] = 112.0
        assert transport.state().text == "ok"
        now[0] = 115.0
        with pytest.raises(TerminalTimeoutError, match="lifetime"):
            transport.state()


@pytest.mark.parametrize("action", ["enter", "press", "paste", "clear_line"])
def test_watchdog_timeout_during_call_raises_terminal_timeout(tmp_path, action):
    class TimedOutLink(Link):
        def request(self, request, *, seconds):
            transport.watchdog_timed_out = True
            transport.watchdog_error = "Terminal lifetime limit exceeded."
            return Reply("ended")

    with terminal(tmp_path) as transport:
        link = TimedOutLink()
        link.owner = transport.owner
        transport.link = link
        with pytest.raises(TerminalTimeoutError, match="lifetime"):
            if action == "enter":
                transport.enter()
            elif action == "press":
                transport.press("Enter")
            elif action == "paste":
                transport.paste("hello")
            else:
                transport.clear_line()


def test_artifact_limit_during_enter_is_delivery_uncertain(tmp_path):
    class ArtifactLimitLink(Link):
        def request(self, request, *, seconds):
            transport.watchdog_error = "Terminal artifact or process limit exceeded."
            return Reply("ended")

    with terminal(tmp_path) as transport:
        link = ArtifactLimitLink()
        link.owner = transport.owner
        transport.link = link
        with pytest.raises(DeliveryUncertain, match="Enter delivery"):
            transport.enter()


@pytest.mark.parametrize(
    ("exit_code", "closed", "errors"),
    [(0, True, ()), (None, False, ("terminal_close_failed",))],
    ids=["ended", "hung"],
)
def test_the_report_after_a_limit_says_whether_the_terminal_process_ended(
    tmp_path, exit_code, closed, errors
):
    limits = DriverLimits(poll_seconds=0.01, cleanup_seconds=0.1)
    transport = terminal(tmp_path, LOST, limits=limits, exit_code=exit_code)
    expire(transport)
    transport.watchdog.join(timeout=5)
    transport.link.exit_code = -9 if exit_code is None else exit_code
    report = transport.close()
    assert (report.terminal_closed, report.errors) == (closed, errors)


def test_the_number_of_terminal_commands_is_limited(tmp_path):
    with terminal(tmp_path, limits=DriverLimits(max_polls=1)) as transport:
        transport.paste("one")
        with pytest.raises(LimitError, match="polling limit"):
            transport.paste("two")
        assert len(transport.link.requests) == 1


def test_text_over_the_input_limit_is_not_sent(tmp_path):
    with terminal(tmp_path, limits=DriverLimits(max_input_bytes=3)) as transport:
        with pytest.raises(LimitError, match="input byte limit"):
            transport.paste("\u03bb\u03bb")
        assert transport.link.requests == []


def test_a_rejected_request_keeps_its_reason_as_evidence(tmp_path):
    error = {"kind": "InternalError", "message": "no such program"}
    refused = Reply("refused", error)
    with terminal(tmp_path, refused) as transport:
        with pytest.raises(TransportError, match="retained command evidence"):
            transport.state()
        evidence = json.loads(next(transport.runtime.glob("*-command.json")).read_bytes())
    assert (evidence["operation"], evidence["outcome"]) == ("state", "refused")
    assert evidence["response"] == error


def test_claude_input_is_typed_with_shift_enter_newlines(tmp_path):
    with terminal(tmp_path) as transport:
        transport.agent = AgentKind.CLAUDE
        transport.paste("Add settings:\n\nshow branch")
        assert transport.link.requests == [
            ("type", "Add settings:"),
            ("press", "Shift+Enter"),
            ("press", "Shift+Enter"),
            ("type", "show branch"),
        ]


@pytest.mark.parametrize(("agent", "long"), [(AgentKind.CLAUDE, 25), (AgentKind.CODEX, 26)])
def test_typing_time_grows_with_the_text_while_keys_keep_the_command_bound(tmp_path, agent, long):
    with terminal(tmp_path) as transport:
        transport.agent = agent
        transport.paste("x" * 400)
        transport.enter()
        assert transport.link.seconds == [("type", long), ("press", 5)]


def test_typing_time_stops_at_the_terminal_lifetime(tmp_path):
    with terminal(tmp_path, limits=DriverLimits(duration_seconds=8)) as transport:
        transport.agent = AgentKind.CLAUDE
        transport.paste("x" * 4000)
        assert transport.link.seconds == [("type", 8)]


@pytest.mark.parametrize("key", ["Down", "Up", "Space", "Enter", "1", "9"])
def test_dialog_keys_are_pressed_by_name(tmp_path, key):
    with terminal(tmp_path) as transport:
        transport.press(key)
        assert transport.link.requests == [("press", key)]


@pytest.mark.parametrize("key", ["Escape", "0", "Tab"])
def test_other_keys_are_refused(tmp_path, key):
    with (
        terminal(tmp_path) as transport,
        pytest.raises(InputError, match="not an allowed dialog key"),
    ):
        transport.press(key)


@pytest.mark.parametrize(("seconds", "polls"), [(180, 4000), (2400, 25000), (86400, 100000)])
def test_poll_budget_scales_with_the_agent_time_budget(seconds, polls):
    assert DriverLimits.for_duration(seconds).max_polls == polls


@pytest.mark.parametrize(
    ("exit_code", "closed", "errors"),
    [
        pytest.param(0, True, (), id="ended"),
        pytest.param(-9, True, ("terminal_process_died",), id="died"),
        pytest.param(3, True, ("terminal_close_unfinished",), id="unfinished"),
        pytest.param(None, False, ("terminal_close_failed",), id="hung"),
    ],
)
def test_an_unacknowledged_close_counts_only_once_the_terminal_process_is_gone(
    tmp_path, exit_code, closed, errors
):
    transport = terminal(tmp_path, LOST, exit_code=exit_code)
    report = transport.close()
    assert (report.terminal_closed, report.errors) == (closed, errors)
    assert transport.link.requests == [("close",), ("hang_up",)]


def test_a_terminal_process_that_died_with_an_unknown_agent_leaves_cleanup_unresolved(tmp_path):
    transport = terminal(tmp_path, LOST, exit_code=-9)
    transport.terminal = ProcessIdentity(pid=9999998, created=1.0)
    (transport.runtime / LAUNCHING_MARKER).touch()
    report = transport.close()
    assert report.errors == ("terminal_process_died", "launch_ownership_unobserved")
    assert (report.terminal_closed, report.known_writers_stopped) == (False, False)


def test_a_refused_close_ends_the_terminal_process_instead(tmp_path):
    transport = terminal(tmp_path, Reply("refused", {"kind": "InternalError"}))
    assert transport.close().terminal_closed
    assert transport.link.requests == [("close",), ("hang_up",)]


STUBBORN = """
import os, pathlib, signal, sys, time
os.setsid()
for name in (signal.SIGHUP, signal.SIGTERM):
    signal.signal(name, signal.SIG_IGN)
pathlib.Path(sys.argv[1]).touch()
time.sleep(60)
"""
AGENT = """
import os, pathlib, subprocess, sys, time
stubborn, ready, pids = map(pathlib.Path, sys.argv[1:])
child = subprocess.Popen([sys.executable, stubborn, ready])
while not ready.exists():
    time.sleep(0.02)
partial = pids.with_suffix(".partial")
partial.write_text(f"{os.getpid()} {child.pid}")
partial.rename(pids)
time.sleep(60)
"""
KILLED_OWNER = """
import os, pathlib, sys, time
from dryheave.drivers import tui_test
from dryheave.profile_models import LaunchPlan
tui_test.MAX_RUNTIME_PATH_BYTES = 1000
plan = LaunchPlan.model_validate_json(pathlib.Path(sys.argv[1]).read_bytes())
terminal = tui_test.TuiTestTerminal(pathlib.Path(sys.argv[2]))
print(terminal.start(plan, {"PATH": os.defpath}).daemon.pid, flush=True)
time.sleep(60)
"""


def gone(process):
    try:
        return not process.is_running() or process.status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


@pytest.fixture
def tree_plan(tmp_path, driver_plan):
    agent, stubborn = tmp_path / "agent.py", tmp_path / "stubborn.py"
    agent.write_text(AGENT)
    stubborn.write_text(STUBBORN)
    argv = (sys.executable, *map(str, (agent, stubborn, tmp_path / "ready", tmp_path / "pids")))
    return driver_plan.model_copy(update={"argv": argv})


def started_tree(tmp_path):
    wait_until((tmp_path / "pids").exists)
    return [psutil.Process(int(pid)) for pid in (tmp_path / "pids").read_text().split()]


@pytest.mark.integration
def test_a_normal_close_ends_the_whole_tree(tmp_path, tree_plan):
    with TuiTestTerminal(tmp_path / "terminal") as transport:
        observed = transport.start(tree_plan, {"PATH": os.defpath})
        tree = started_tree(tmp_path)
        report = transport.close()
    assert [gone(process) for process in tree] == [True, True]
    assert (report.terminal_closed, report.known_writers_stopped, report.errors) == (True, True, ())
    owned = {identity.pid for identity in report.owned}
    assert owned >= {observed.daemon.pid, *(process.pid for process in tree)}


@pytest.mark.integration
def test_the_lifetime_limit_ends_the_whole_tree_without_a_caller(tmp_path, tree_plan):
    with TuiTestTerminal(tmp_path / "terminal") as transport:
        transport.start(tree_plan, {"PATH": os.defpath})
        tree = started_tree(tmp_path)
        transport.deadline = time.monotonic()
        wait_until(lambda: all(gone(process) for process in tree))
        with pytest.raises(LimitError, match="lifetime limit"):
            transport.state()
        report = transport.close()
    assert (report.terminal_closed, report.survivors, report.errors) == (True, (), ())
    assert list((tmp_path / "terminal" / "traces").rglob("trace.json"))


@pytest.mark.integration
def test_a_trace_that_cannot_be_written_is_reported(tmp_path, tree_plan):
    with TuiTestTerminal(tmp_path / "terminal") as transport:
        transport.start(tree_plan, {"PATH": os.defpath})
        tree = started_tree(tmp_path)
        (transport.runtime / "traces").rename(tmp_path / "moved") if (
            transport.runtime / "traces"
        ).exists() else None
        (transport.runtime / "traces").write_text("in the way")
        report = transport.close()
    assert [gone(process) for process in tree] == [True, True]
    assert (report.terminal_closed, report.errors) == (True, ("terminal_close_unfinished",))
    assert "trace directory" in (tmp_path / "terminal" / "terminal-stderr.log").read_text()


@pytest.mark.integration
def test_a_hung_terminal_process_is_killed_with_the_tree_and_fails_the_close(tmp_path, tree_plan):
    with TuiTestTerminal(tmp_path / "terminal") as transport:
        observed = transport.start(tree_plan, {"PATH": os.defpath})
        tree = started_tree(tmp_path)
        transport.limits = DriverLimits(command_seconds=1, cleanup_seconds=1)
        os.kill(observed.daemon.pid, signal.SIGSTOP)
        report = transport.close()
    assert [gone(process) for process in tree] == [True, True]
    assert (report.terminal_closed, report.survivors) == (False, ())
    assert "terminal_close_failed" in report.errors


@pytest.mark.integration
def test_a_killed_terminal_process_ends_the_tree_and_is_reported(tmp_path, tree_plan):
    with TuiTestTerminal(tmp_path / "terminal") as transport:
        observed = transport.start(tree_plan, {"PATH": os.defpath})
        tree = started_tree(tmp_path)
        wait_until(
            lambda: (
                {item.pid for item in transport.owner.snapshot()}
                >= {process.pid for process in tree}
            )
        )
        os.kill(observed.daemon.pid, signal.SIGKILL)
        wait_until(lambda: all(gone(process) for process in tree))
        with pytest.raises(DeliveryUncertain):
            transport.enter()
        report = transport.close()
    assert [gone(process) for process in tree] == [True, True]
    assert (report.terminal_closed, report.survivors) == (True, ())
    assert report.errors == ("terminal_process_died",)


@pytest.mark.integration
def test_killing_dryheave_ends_the_whole_tree(tmp_path, tree_plan):
    (tmp_path / "plan.json").write_text(tree_plan.model_dump_json())
    argv = [sys.executable, "-c", KILLED_OWNER, tmp_path / "plan.json", tmp_path / "terminal"]
    with subprocess.Popen(argv, stdout=subprocess.PIPE, text=True) as owner:
        try:
            held = psutil.Process(int(owner.stdout.readline()))
            tree = started_tree(tmp_path)
        finally:
            owner.kill()
    wait_until(lambda: all(gone(process) for process in (*tree, held)))
    assert list((tmp_path / "terminal" / "traces").rglob("trace.json"))


SCRIPTED = """
import json, pathlib, sys
log, data = pathlib.Path(sys.argv[1]), json.loads(sys.argv[2])
for line in sys.stdin:
    request = json.loads(line)
    log.write_text(log.read_text() + request["operation"] + " ")
    print(json.dumps({"id": request["id"], "ok": True, "data": data}), flush=True)
"""


@pytest.mark.integration
@pytest.mark.parametrize("data", [{"version": "0.2.0"}, {}], ids=["unsupported", "missing"])
def test_a_terminal_process_with_another_tui_test_is_refused_before_launch(
    tmp_path, monkeypatch, driver_plan, data
):
    log = tmp_path / "log"
    log.touch()
    command = (sys.executable, "-c", SCRIPTED, str(log), json.dumps(data))
    monkeypatch.setattr("dryheave.drivers.tui_test.child_command", lambda *_arguments: command)
    with (
        TuiTestTerminal(tmp_path / "terminal") as transport,
        pytest.raises(TransportError, match=r"not supported \(0\.1\.x, from 0\.1\.0\)"),
    ):
        transport.start(driver_plan, {})
    assert log.read_text().split() == ["prepare", "close"]


@pytest.mark.integration
def test_a_terminal_process_that_cannot_start_names_its_log(tmp_path, monkeypatch, driver_plan):
    command = (sys.executable, "-c", "raise SystemExit('no native library')")
    monkeypatch.setattr("dryheave.drivers.tui_test.child_command", lambda *_arguments: command)
    log = tmp_path / "terminal" / "terminal-stderr.log"
    with (
        TuiTestTerminal(tmp_path / "terminal") as transport,
        pytest.raises(TransportError, match=rf"did not start: .*\(ended\).*{re.escape(str(log))}"),
    ):
        transport.start(driver_plan, {})
    assert "no native library" in log.read_text()


def test_a_missing_tui_test_package_is_named_before_anything_starts(
    tmp_path, monkeypatch, driver_plan
):
    monkeypatch.setattr("dryheave.drivers.tui_test.packaged_tui_test_version", lambda: None)
    with (
        TuiTestTerminal(tmp_path / "terminal") as transport,
        pytest.raises(TransportError, match="tui-test package is missing"),
    ):
        transport.start(driver_plan, {})
    assert transport.link is None


RECEIVER = """
import os, pathlib, sys, tty
tty.setraw(0)
# Agents ask for the extended keyboard protocol; without it Shift+Enter is a plain Enter.
print("\\x1b[>1uREADY", flush=True)
received = b""
while not received.endswith(b"9"):
    received += os.read(0, 4096)
pathlib.Path(sys.argv[1]).write_bytes(received)
"""


@pytest.mark.integration
def test_every_key_reaches_the_agent_as_its_terminal_bytes(tmp_path, driver_plan):
    out = tmp_path / "out"
    argv = (sys.executable, "-c", RECEIVER, str(out))
    plan = driver_plan.model_copy(update={"argv": argv, "agent": AgentKind.CLAUDE})
    with TuiTestTerminal(tmp_path / "terminal") as transport:
        transport.start(plan, {"PATH": os.defpath, "TERM": "xterm-256color"})
        wait_until(lambda: "READY" in transport.state().text)
        transport.paste("a\nb")
        transport.clear_line()
        for key in ("Up", "Down", "Space", "Enter", *"123456789"):
            transport.press(key)
        wait_until(lambda: transport.state().exited == 0)
    assert out.read_bytes() == b"a\x1b[13;2ub\x1b[117;5u\x1b[A\x1b[B \r123456789"


@pytest.mark.integration
def test_the_agent_gets_the_plan_argv_and_only_the_plan_environment(
    tmp_path, monkeypatch, driver_plan
):
    monkeypatch.setenv("DRYHEAVE_ONLY", "leaked")
    script = tmp_path / "agent"
    script.write_text('#!/bin/sh\nenv > "$OUT"\nfor item; do echo "arg $item" >> "$OUT"; done\n')
    script.chmod(0o700)
    flags = ("--config", 'first="caf\u00e9 path"', "--config", "-literal")
    plan = driver_plan.model_copy(update={"argv": (str(script), *flags)})
    out = tmp_path / "out"
    given = {"PATH": os.defpath, "OUT": str(out), "NAME": "caf\u00e9"}
    with TuiTestTerminal(tmp_path / "terminal") as transport:
        observed = transport.start(plan, given)
        wait_until(lambda: transport.state().exited is not None)
    lines = out.read_text().splitlines()
    assert [line for line in lines if line.startswith("arg ")] == [f"arg {item}" for item in flags]
    assert {f"NAME={given['NAME']}", f"TUI_TEST_HOME={tmp_path / 'terminal'}"} <= set(lines)
    assert not [line for line in lines if line.startswith(("DRYHEAVE_ONLY=", "HOME="))]
    assert observed.requested_argv == plan.argv


@pytest.mark.integration
def test_the_agent_does_not_inherit_the_signal_that_python_ignores(tmp_path, driver_plan):
    survived = tmp_path / "survived"
    argv = ("/bin/sh", "-c", f"kill -XFSZ $$; touch '{survived}'")
    with TuiTestTerminal(tmp_path / "terminal") as transport:
        transport.start(driver_plan.model_copy(update={"argv": argv}), {"PATH": os.defpath})
        wait_until(lambda: transport.state().exited is not None)
    assert not survived.exists()
