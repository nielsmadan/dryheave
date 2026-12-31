import sys

import pytest

from dryheave.drivers.terminal_link import Reply, TerminalLink, child_command, child_environment
from dryheave.drivers.terminal_protocol import STDERR_LOG, UNFINISHED_EXIT, Prepare, State, Type

ECHO = """
import json, sys
for line in sys.stdin:
    request = json.loads(line)
    print(json.dumps({"id": request["id"], "ok": True, "data": request["arguments"]}), flush=True)
"""
LATE = """
import json, sys
first, second = json.loads(sys.stdin.readline()), json.loads(sys.stdin.readline())
print(json.dumps({"id": first["id"], "ok": True, "data": {"reply": "late"}}), flush=True)
print(json.dumps({"id": second["id"], "ok": True, "data": {"reply": "current"}}), flush=True)
sys.stdin.read()
"""


@pytest.fixture
def linked(tmp_path):
    links = []

    def link(script, *, max_reply_bytes=1_000_000):
        (tmp_path / "rt").mkdir()
        command = (sys.executable, "-c", script)
        links.append(TerminalLink(command, tmp_path / "rt", max_reply_bytes=max_reply_bytes))
        return links[-1]

    yield link
    for item in links:
        item.process.kill()
        item.release(within=5)


def test_the_child_imports_from_where_dryheave_does_except_the_current_folder():
    environment = child_environment(["", "/venv/site-packages", "relative", "/home/u/.local/lib"])
    assert environment["PYTHONPATH"] == "/venv/site-packages:/home/u/.local/lib"


@pytest.mark.integration
def test_text_larger_than_a_pipe_reaches_the_child_and_back(linked):
    text = "\u03bb" * 100_000
    reply = linked(ECHO).request(Type(text=text), seconds=20)
    assert reply == Reply("answered", {"text": text})


@pytest.mark.integration
def test_a_late_reply_never_answers_the_next_request(linked):
    link = linked(LATE)
    assert link.request(State(), seconds=0.1).outcome == "timeout"
    assert link.request(State(), seconds=20).data == {"reply": "current"}


@pytest.mark.integration
def test_a_child_that_stops_reading_cannot_hold_a_large_request(linked):
    link = linked("import time; time.sleep(60)")
    assert link.request(Type(text="x" * 1_000_000), seconds=0.2).outcome == "unsent"
    assert link.request(State(), seconds=20) == Reply("unsent", {"after": "timeout"})


@pytest.mark.integration
@pytest.mark.parametrize(
    ("script", "outcome"),
    [
        ("", "ended"),
        ("print('not json', flush=True); input()", "malformed"),
        ("print('x' * 200, flush=True); input()", "output_limit"),
    ],
    ids=["exit", "malformed", "oversized"],
)
def test_a_child_without_a_usable_reply_names_why(linked, script, outcome):
    link = linked(script, max_reply_bytes=100)
    assert link.request(State(), seconds=20).outcome == outcome


@pytest.mark.integration
def test_a_refused_request_carries_its_reason(linked):
    refusal = '{"id": 1, "ok": False, "error": {"message": "no"}}'
    link = linked(f"import json; input(); print(json.dumps({refusal}), flush=True); input()")
    assert link.request(State(), seconds=20) == Reply("refused", {"message": "no"})


@pytest.mark.integration
def test_a_child_with_an_oversized_reply_still_sees_the_end_of_its_requests(linked):
    link = linked(
        "import sys; print('x' * 5_000_000, flush=True); sys.stdin.read(); sys.exit(7)",
        max_reply_bytes=100,
    )
    assert link.request(State(), seconds=20).outcome == "output_limit"
    link.hang_up()
    assert link.wait_exit(within=20) == 7


@pytest.mark.integration
def test_hanging_up_ends_a_child_that_reads_until_the_end(linked):
    link = linked("import sys; sys.stdin.read()")
    link.hang_up()
    assert link.wait_exit(within=20) == 0
    assert link.request(State(), seconds=1) == Reply("unsent", {"after": "hung_up"})


@pytest.mark.integration
def test_the_child_is_apart_from_the_environment_and_session_of_dryheave(linked, monkeypatch):
    monkeypatch.setenv("DRYHEAVE_ONLY", "leaked")
    data = '{"names": sorted(os.environ), "leads": os.getsid(0) == os.getpid()}'
    link = linked(
        f"import json, os; input(); print(json.dumps(dict(id=1, ok=True, data={data})), flush=True)"
    )
    reply = link.request(State(), seconds=20)
    assert {"PATH", "PYTHONPATH"} <= set(reply.data["names"])
    assert (reply.data["leads"], "DRYHEAVE_ONLY" in reply.data["names"]) == (True, False)


@pytest.mark.integration
def test_the_terminal_process_never_imports_from_the_runtime_folder(tmp_path):
    (tmp_path / "json.py").write_text("raise SystemExit('imported from the runtime')")
    link = TerminalLink(child_command("s", tmp_path, 1), tmp_path, max_reply_bytes=1_000_000)
    try:
        assert link.request(Prepare(), seconds=20).outcome == "answered"
    finally:
        link.release(within=10)


NOISY = """
import asyncio, os, sys, time
from dryheave.drivers import terminal_child
class Terminal:
    def __init__(self, *_arguments, **_options): pass
    async def type(self, text): os.write(1, b"native noise\\n")
    async def close(self): await asyncio.to_thread(time.sleep, 60)
terminal_child.tui_test.TuiTest = Terminal
sys.argv = ["child", "session", ".", "0.4"]
terminal_child.main()
"""


@pytest.mark.integration
def test_native_output_stays_off_the_replies_and_a_hung_close_cannot_keep_the_child(
    linked, tmp_path
):
    link = linked(NOISY)
    reply = link.request(Type(text="x"), seconds=20)
    assert reply == Reply("answered")
    link.hang_up()
    assert link.wait_exit(within=20) == UNFINISHED_EXIT
    log = (tmp_path / "rt" / STDERR_LOG).read_text()
    assert "native noise" in log
    assert "TimeoutError" in log


@pytest.mark.integration
def test_a_crash_at_the_end_is_neither_a_clean_nor_an_unfinished_exit(linked):
    link = linked(NOISY.replace("await asyncio.to_thread(time.sleep, 60)", "raise OSError"))
    link.hang_up()
    assert link.wait_exit(within=20) == 1
