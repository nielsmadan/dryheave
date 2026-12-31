import asyncio
import gc
import io
import json
import os
from dataclasses import dataclass

import pytest
import tui_test

from dryheave.drivers.terminal_child import TerminalChild, serve
from dryheave.drivers.terminal_protocol import ENDED_MARKER


@dataclass
class Shown:
    text: str


class FakeTerminal:
    def __init__(self, *, hangs=(), close_error=None):
        self.hangs = hangs
        self.close_error = close_error
        self.calls = []

    async def run(self, program, *arguments, **options):
        self.calls.append(("run", program, *arguments, dict(os.environ)))
        return {"shell_pid": 1, "recording": None}

    async def state(self):
        return Shown("screen")

    async def type(self, text):
        self.calls.append(("type", text))
        if "type" in self.hangs:
            await asyncio.sleep(60)

    async def press(self, key):
        if key == "Bug":
            raise RuntimeError("native bug")
        raise tui_test.UsageError(f"unknown key {key}")

    async def close(self):
        self.calls.append(("close",))
        if "close" in self.hangs:
            await asyncio.sleep(60)
        if self.close_error is not None:
            error, self.close_error = self.close_error, None
            raise error


@pytest.fixture
def child(tmp_path):
    held = TerminalChild("session", tmp_path, 0.4)
    held.terminal = FakeTerminal()
    yield held
    held.owner.stop(timeout=1, terminal_closed=True)


def serve_lines(child, *requests):
    replies = io.BytesIO()
    lines = b"".join(json.dumps(item).encode() + b"\n" for item in requests)
    asyncio.run(serve(child, io.BytesIO(lines), replies))
    return [json.loads(line) for line in replies.getvalue().splitlines()]


def test_requests_are_answered_by_id_and_the_end_of_requests_closes_the_terminal(child):
    request = {"id": 7, "operation": "type", "arguments": {"text": "caf\u00e9"}}
    assert serve_lines(child, request) == [{"id": 7, "ok": True, "data": {}}]
    assert child.terminal.calls == [("type", "caf\u00e9"), ("close",)]
    assert child.owner.stopping.is_set()


@pytest.mark.parametrize(
    ("request_", "kind", "message"),
    [
        ({"operation": "press", "arguments": {"key": "Nope"}}, "UsageError", "unknown key Nope"),
        ({"operation": "press", "arguments": {"key": "Bug"}}, "RuntimeError", "native bug"),
        ({"operation": "delete"}, "InputError", "Unknown terminal operation."),
        ({"operation": "type"}, "InputError", "Invalid schema: text: missing"),
    ],
    ids=["library", "unexpected", "operation", "arguments"],
)
def test_a_failed_request_is_answered_with_its_reason(child, request_, kind, message):
    reply = asyncio.run(child.answer({"id": 1} | request_))
    assert reply == {"id": 1, "ok": False, "error": {"kind": kind, "message": message}}


@pytest.mark.parametrize(
    ("terminal", "closed"),
    [
        pytest.param(FakeTerminal(), True, id="closed"),
        pytest.param(FakeTerminal(close_error=tui_test.NoSessionError("gone")), True, id="absent"),
        pytest.param(FakeTerminal(close_error=tui_test.TuiTestError("disk")), False, id="failed"),
        pytest.param(FakeTerminal(hangs=("close",)), False, id="hung"),
    ],
)
def test_the_end_says_whether_the_terminal_was_closed_and_always_stops_the_tree(
    child, terminal, closed
):
    child.terminal = terminal
    assert asyncio.run(child.end(set())) is closed
    assert child.owner.stopping.is_set()
    assert (child.runtime / ENDED_MARKER).read_text() == ("closed" if closed else "unfinished")


def test_an_unexpected_error_at_the_end_is_raised_after_the_tree_was_stopped(child):
    child.terminal = FakeTerminal(close_error=RuntimeError("native bug"))
    with pytest.raises(RuntimeError, match="native bug"):
        asyncio.run(child.end(set()))
    assert child.owner.stopping.is_set()


def test_a_close_that_failed_once_stays_failed(child):
    child.terminal = FakeTerminal(close_error=tui_test.TuiTestError("disk"))
    assert asyncio.run(child.answer({"operation": "close", "arguments": {}}))["ok"] is False
    assert asyncio.run(child.end(set())) is False


def test_a_tree_that_survives_is_not_a_finished_end(child, monkeypatch):
    left = child.owner.stop(timeout=0.1, terminal_closed=True).model_copy(
        update={"known_writers_stopped": False}
    )
    monkeypatch.setattr(child.owner, "stop", lambda **_options: left)
    assert asyncio.run(child.end(set())) is False
    assert not (child.runtime / ENDED_MARKER).exists()


def test_input_that_never_finishes_does_not_hold_up_the_close(child):
    child.terminal = FakeTerminal(hangs=("type",))
    request = {"id": 1, "operation": "type", "arguments": {"text": "x"}}
    assert serve_lines(child, request) == []
    assert child.terminal.calls == [("type", "x"), ("close",)]


def test_a_reply_nobody_reads_still_closes_the_terminal(child):
    class Closed(io.BytesIO):
        def write(self, _data):
            raise BrokenPipeError

    async def served():
        unhandled = []
        asyncio.get_running_loop().set_exception_handler(
            lambda _loop, context: unhandled.append(context)
        )
        closed = await serve(child, io.BytesIO(request + b"\n"), Closed())
        gc.collect()
        return closed, unhandled

    request = json.dumps({"id": 1, "operation": "type", "arguments": {"text": "x"}}).encode()
    assert asyncio.run(served()) == (True, [])
    assert child.terminal.calls[-1] == ("close",)


def test_a_malformed_request_ends_the_terminal(child):
    replies = io.BytesIO()
    asyncio.run(serve(child, io.BytesIO(b"{broken\n"), replies))
    assert (replies.getvalue(), child.terminal.calls) == (b"", [("close",)])


RUN = {"argv": ["agent", "-x"], "cwd": "/", "cols": 80, "rows": 24}


def test_the_agent_environment_is_replaced_not_extended(child, monkeypatch):
    monkeypatch.setattr(os, "environ", {"KEPT": "no"})
    arguments = RUN | {"environment": {"NAME": "caf\udce9"}}
    assert asyncio.run(child.answer({"operation": "run", "arguments": arguments}))["ok"] is True
    assert child.terminal.calls == [("run", "agent", "-x", {"NAME": "caf\udce9"})]


@pytest.mark.parametrize(
    ("arguments", "field"),
    [(RUN, "environment: missing"), (RUN | {"environment": {"NAME": 1}}, "environment.NAME")],
    ids=["missing", "not-text"],
)
def test_a_bad_agent_environment_is_refused_and_changes_nothing(
    child, monkeypatch, arguments, field
):
    monkeypatch.setattr(os, "environ", {"KEPT": "yes"})
    reply = asyncio.run(child.answer({"operation": "run", "arguments": arguments}))
    assert field in reply["error"]["message"]
    assert (os.environ, child.terminal.calls) == ({"KEPT": "yes"}, [])


def test_a_process_seen_by_dryheave_is_claimed_only_with_its_start_time(child, monkeypatch):
    class Process:
        def __init__(self, pid):
            self.pid = pid

        def create_time(self):
            return 5.0

    added = []
    monkeypatch.setattr("dryheave.drivers.terminal_child.psutil.Process", Process)
    monkeypatch.setattr(child.owner, "add", lambda process: added.append(process.pid))
    owned = [{"pid": 7, "created": 5.0}, {"pid": 8, "created": 4.0}]
    reply = asyncio.run(child.answer({"operation": "state", "arguments": {"owned": owned}}))
    assert (reply["ok"], reply["data"], added) == (True, {"text": "screen"}, [7])
