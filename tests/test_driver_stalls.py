import json

from dryheave.drivers.claude import ClaudeAdapter
from dryheave.drivers.codex import CodexAdapter
from dryheave.drivers.models import COMMAND_DISPLAY_CHARS, NativeEvent, StalledCall
from dryheave.drivers.stalls import (
    STALL_SECONDS,
    StallTracker,
    format_stall_message,
    sanitize_command,
)
from dryheave.profile_security import redact_text


def claude_record(uuid, parent, role, content, *, agent_id=None, **extra):
    record = {
        "type": role,
        "uuid": uuid,
        "parentUuid": parent,
        "sessionId": "root",
        "message": {"role": role, "content": content},
        **extra,
    }
    if agent_id is not None:
        record["agentId"] = agent_id
        record["isSidechain"] = True
    return record


def feed(adapter, record):
    return adapter.feed(record)


def test_main_agent_hanging_call_reports_once_and_records_final_duration():
    tracker = StallTracker()
    adapter = ClaudeAdapter()
    for event in feed(adapter, claude_record("h1", None, "user", "Run tests", cwd="/work/repo")):
        tracker.set_root_session(event.session_id)
        tracker.record(event, 0.0)
    for event in feed(
        adapter,
        claude_record(
            "a1",
            "h1",
            "assistant",
            [
                {
                    "type": "tool_use",
                    "id": "use-bash",
                    "name": "Bash",
                    "input": {"command": "pytest -q"},
                }
            ],
        ),
    ):
        tracker.record(event, 10.0)

    assert tracker.check(609.0) == ()
    reported = tracker.check(610.0)
    assert len(reported) == 1
    call, idle = reported[0]
    assert (
        call.tool_call_id,
        call.tool_name,
        call.command,
        call.agent_kind,
        call.status,
        call.reported_after_seconds,
        call.duration_seconds,
        call.at_timeout,
        idle,
    ) == ("use-bash", "Bash", "pytest -q", "main", "open", 600.0, 600.0, False, 600.0)
    assert format_stall_message(call, idle_seconds=idle) == (
        "still running after 10m 00s (no new events in thread for 10m 00s): "
        "main agent running Bash: pytest -q"
    )
    assert tracker.check(670.0) == ()
    assert tracker.check(900.0) == ()

    for event in feed(
        adapter,
        claude_record(
            "u1",
            "a1",
            "user",
            [{"type": "tool_result", "tool_use_id": "use-bash", "content": "ok"}],
        ),
    ):
        tracker.record(event, 735.0)
    snap = tracker.snapshot(740.0)
    assert len(snap) == 1
    assert (snap[0].status, snap[0].reported_after_seconds, snap[0].duration_seconds) == (
        "finished",
        600.0,
        725.0,
    )


def test_subagent_hanging_call_reports_while_main_agent_continues():
    tracker = StallTracker()
    root_adapter = ClaudeAdapter()
    sub_adapter = ClaudeAdapter()
    tracker.set_root_session("root")

    for event in feed(root_adapter, claude_record("h1", None, "user", "Review", cwd="/work/repo")):
        tracker.record(event, 0.0)
    for event in feed(
        root_adapter,
        claude_record(
            "a1",
            "h1",
            "assistant",
            [
                {
                    "type": "tool_use",
                    "id": "use-agent",
                    "name": "Agent",
                    "input": {
                        "name": "reviewer",
                        "description": "Review diff",
                        "subagent_type": "code-reviewer",
                    },
                }
            ],
        ),
    ):
        tracker.record(event, 1.0)
    for event in feed(
        root_adapter,
        claude_record(
            "r1",
            "a1",
            "user",
            [{"type": "tool_result", "tool_use_id": "use-agent", "content": "Launched."}],
            toolUseResult={"status": "async_launched", "isAsync": True, "agentId": "sub-1"},
        ),
    ):
        tracker.record(event, 2.0)

    for event in feed(
        sub_adapter,
        claude_record(
            "sa1",
            None,
            "assistant",
            [
                {
                    "type": "tool_use",
                    "id": "sub-bash",
                    "name": "Bash",
                    "input": {"command": "rm -rf build-cache"},
                }
            ],
            agent_id="sub-1",
        ),
    ):
        tracker.record(event, 10.0)

    for tick in range(1, 12):
        tracker.record(
            NativeEvent(kind="assistant", session_id="root", thread_id="root", text="working"),
            10.0 + tick * 60.0,
        )
        if 10.0 + tick * 60.0 < 610.0:
            assert tracker.check(10.0 + tick * 60.0) == ()

    reported = tracker.check(610.0)
    assert len(reported) == 1
    call, idle = reported[0]
    assert (
        call.agent_kind,
        call.thread_id,
        call.parent_thread_id,
        call.agent_name,
        call.agent_type,
        call.command,
        idle,
    ) == ("subagent", "sub-1", "root", "reviewer", "code-reviewer", "rm -rf build-cache", 600.0)
    assert format_stall_message(call, idle_seconds=idle) == (
        "still running after 10m 00s (no new events in thread for 10m 00s): "
        "subagent reviewer (code-reviewer, sub-1) running Bash: rm -rf build-cache"
    )


def test_quiet_time_without_open_call_reports_nothing():
    tracker = StallTracker()
    tracker.set_root_session("root")
    tracker.record(
        NativeEvent(kind="accepted", session_id="root", thread_id="root", text="Think"),
        0.0,
    )
    assert tracker.check(STALL_SECONDS * 3) == ()
    assert tracker.snapshot(STALL_SECONDS * 3, at_timeout=True) == ()


def test_two_hanging_calls_report_both_once_each():
    tracker = StallTracker()
    tracker.set_root_session("root")
    tracker.record(
        NativeEvent(
            kind="tool",
            session_id="root",
            thread_id="root",
            data={"type": "tool_use", "id": "c1", "name": "Bash", "input": {"command": "cmd1"}},
        ),
        0.0,
    )
    tracker.record(
        NativeEvent(
            kind="tool",
            session_id="root",
            thread_id="root",
            data={"type": "tool_use", "id": "c2", "name": "Bash", "input": {"command": "cmd2"}},
        ),
        5.0,
    )
    assert tracker.check(604.0) == ()
    reported = tracker.check(605.0)
    assert [call.tool_call_id for call, _ in reported] == ["c1", "c2"]
    assert tracker.check(700.0) == ()


def test_unrelated_event_in_same_thread_resets_idle_clock():
    tracker = StallTracker()
    tracker.set_root_session("root")
    tracker.record(
        NativeEvent(
            kind="tool",
            session_id="root",
            thread_id="root",
            data={"type": "tool_use", "id": "c1", "name": "Bash", "input": {"command": "pytest"}},
        ),
        0.0,
    )
    tracker.record(
        NativeEvent(kind="assistant", session_id="root", thread_id="root", text="still going"),
        300.0,
    )
    assert tracker.check(600.0) == ()
    assert tracker.check(899.0) == ()
    reported = tracker.check(900.0)
    assert len(reported) == 1
    call, idle = reported[0]
    assert (call.reported_after_seconds, idle) == (900.0, 600.0)


def test_active_subagent_suppresses_parent_agent_wait_call_for_30_minutes():
    tracker = StallTracker()
    tracker.set_root_session("root")
    tracker.record(
        NativeEvent(
            kind="tool",
            session_id="root",
            thread_id="root",
            data={
                "type": "tool_use",
                "id": "agent-call",
                "name": "Agent",
                "input": {"name": "builder", "description": "Build package"},
            },
        ),
        0.0,
    )
    tracker.record(
        NativeEvent(
            kind="metadata",
            session_id="root",
            thread_id="sub-1",
            parent_session_id="root",
            data={"agent_name": "builder", "agent_type": "general-purpose"},
        ),
        1.0,
    )
    for minute in range(1, 31):
        now = minute * 60.0
        if minute % 5 == 0:
            tracker.record(
                NativeEvent(kind="assistant", session_id="root", thread_id="sub-1", text="step"),
                now,
            )
        assert tracker.check(now) == ()
    assert tracker.snapshot(1800.0, at_timeout=False) == ()


def test_subagent_hang_names_only_subagent_command_not_parent_agent_call():
    tracker = StallTracker()
    tracker.set_root_session("root")
    tracker.record(
        NativeEvent(
            kind="tool",
            session_id="root",
            thread_id="root",
            data={
                "type": "tool_use",
                "id": "agent-call",
                "name": "Agent",
                "input": {"name": "cleaner", "description": "Clean repo"},
            },
        ),
        0.0,
    )
    tracker.record(
        NativeEvent(
            kind="metadata",
            session_id="root",
            thread_id="sub-1",
            parent_session_id="root",
            data={"agent_name": "cleaner", "agent_type": "worker"},
        ),
        1.0,
    )
    tracker.record(
        NativeEvent(
            kind="tool",
            session_id="root",
            thread_id="sub-1",
            data={
                "type": "tool_use",
                "id": "sub-bash",
                "name": "Bash",
                "input": {"command": "cleanup --all"},
            },
        ),
        2.0,
    )
    reported = tracker.check(650.0)
    assert [call.tool_call_id for call, _ in reported] == ["sub-bash"]
    at_timeout = tracker.snapshot(900.0, at_timeout=True)
    assert [call.tool_call_id for call in at_timeout] == ["sub-bash"]
    assert at_timeout[0].at_timeout is True


def test_quiet_subagent_without_open_call_names_parent_agent_call_with_subagent_name():
    tracker = StallTracker()
    tracker.set_root_session("root")
    tracker.record(
        NativeEvent(
            kind="tool",
            session_id="root",
            thread_id="root",
            data={
                "type": "tool_use",
                "id": "agent-call",
                "name": "Agent",
                "input": {"description": "Investigate hang"},
            },
        ),
        0.0,
    )
    tracker.record(
        NativeEvent(
            kind="metadata",
            session_id="root",
            thread_id="sub-1",
            parent_session_id="root",
            data={"agent_name": "scout", "agent_type": "explorer"},
        ),
        5.0,
    )
    tracker.record(
        NativeEvent(
            kind="metadata",
            session_id="root",
            thread_id="sub-0",
            parent_session_id="root",
            data={"agent_name": "done-agent"},
        ),
        1.0,
    )
    tracker.record(
        NativeEvent(kind="completed", session_id="root", thread_id="sub-0", turn_id="t0"),
        2.0,
    )
    assert tracker.check(604.0) == ()
    reported = tracker.check(605.0)
    assert len(reported) == 1
    call, _ = reported[0]
    assert call.tool_call_id == "agent-call"
    assert "scout" in call.command
    assert "done-agent" not in call.command


def test_user_wait_tools_are_ignored_during_run_and_at_timeout():
    tracker = StallTracker()
    tracker.set_root_session("root")
    for tool_id, tool_name in (
        ("ask-1", "AskUserQuestion"),
        ("ask-2", "request_user_input"),
    ):
        tracker.record(
            NativeEvent(
                kind="tool",
                session_id="root",
                thread_id="root",
                data={"type": "tool_use", "id": tool_id, "name": tool_name, "input": {}},
            ),
            0.0,
        )
    assert tracker.check(1000.0) == ()
    assert tracker.snapshot(1000.0, at_timeout=True) == ()


def test_codex_calls_match_call_id_and_suppress_parent_wait_calls():
    tracker = StallTracker()
    root = CodexAdapter()
    sub = CodexAdapter()
    for event in feed(root, {"type": "session_meta", "payload": {"id": "root", "cwd": "/repo"}}):
        tracker.set_root_session(event.session_id)
        tracker.record(event, 0.0)
    for event in feed(
        root,
        {
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "id": "fc-1",
                "call_id": "call-wait",
                "name": "wait",
                "status": "completed",
                "arguments": json.dumps({"ids": ["sub-1"]}),
            },
        },
    ):
        tracker.record(event, 1.0)
    for event in feed(
        sub,
        {
            "type": "session_meta",
            "payload": {
                "id": "sub-1",
                "source": {
                    "subagent": {
                        "thread_spawn": {
                            "parent_thread_id": "root",
                            "agent_nickname": "atlas",
                            "agent_role": "reviewer",
                        }
                    }
                },
            },
        },
    ):
        tracker.record(event, 2.0)
    for event in feed(
        sub,
        {
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call",
                "id": "ctc-1",
                "call_id": "call-exec",
                "name": "exec",
                "status": "completed",
                "input": 'tools.exec_command({cmd:"cargo test"})',
            },
        },
    ):
        tracker.record(event, 3.0)

    reported = tracker.check(603.0)
    assert len(reported) == 1
    call, _ = reported[0]
    assert (call.tool_call_id, call.agent_name, call.agent_type, call.parent_thread_id) == (
        "call-exec",
        "atlas",
        "reviewer",
        "root",
    )
    assert "cargo test" in call.command

    for event in feed(
        sub,
        {
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call_output",
                "id": "ctco-1",
                "call_id": "call-exec",
                "output": "ok",
            },
        },
    ):
        tracker.record(event, 700.0)
    snap = tracker.snapshot(705.0)
    assert len(snap) == 1
    assert (snap[0].status, snap[0].duration_seconds) == ("finished", 697.0)


def test_timeout_names_open_call_even_before_stall_threshold():
    tracker = StallTracker()
    tracker.set_root_session("root")
    tracker.record(
        NativeEvent(
            kind="tool",
            session_id="root",
            thread_id="root",
            data={
                "type": "tool_use",
                "id": "fast-open",
                "name": "Bash",
                "input": {"command": "npm test"},
            },
        ),
        10.0,
    )
    assert tracker.check(100.0) == ()
    assert tracker.snapshot(100.0, at_timeout=False) == ()
    snap = tracker.snapshot(100.0, at_timeout=True)
    assert len(snap) == 1
    assert (
        snap[0].tool_call_id,
        snap[0].status,
        snap[0].reported_after_seconds,
        snap[0].duration_seconds,
        snap[0].at_timeout,
    ) == ("fast-open", "open", None, 90.0, True)


def test_calls_without_id_are_ignored_and_turn_close_clears_open_calls():
    tracker = StallTracker()
    tracker.set_root_session("root")
    tracker.record(
        NativeEvent(
            kind="tool",
            session_id="root",
            thread_id="root",
            turn_id="t1",
            data={"type": "tool_use", "name": "Bash", "input": {"command": "mystery"}},
        ),
        0.0,
    )
    tracker.record(
        NativeEvent(
            kind="tool",
            session_id="root",
            thread_id="root",
            turn_id="t1",
            data={"type": "tool_use", "id": "c1", "name": "Bash", "input": {"command": "run"}},
        ),
        1.0,
    )
    tracker.record(
        NativeEvent(kind="completed", session_id="root", thread_id="root", turn_id="t1"),
        5.0,
    )
    assert tracker.check(1000.0) == ()
    assert tracker.snapshot(1000.0, at_timeout=True) == ()


def test_pause_and_resume_exclude_done_check_time():
    tracker = StallTracker()
    tracker.set_root_session("root")
    tracker.record(
        NativeEvent(
            kind="tool",
            session_id="root",
            thread_id="root",
            data={"type": "tool_use", "id": "c1", "name": "Bash", "input": {"command": "pytest"}},
        ),
        0.0,
    )
    tracker.pause(200.0)
    assert tracker.check(900.0) == ()
    tracker.resume(900.0)
    assert tracker.check(1299.0) == ()
    reported = tracker.check(1300.0)
    assert len(reported) == 1
    call, idle = reported[0]
    assert (call.reported_after_seconds, idle) == (600.0, 600.0)


def test_sanitize_command_and_redact_text_scrub_secrets_paths_and_length():
    raw = (
        "curl -H 'Authorization: Bearer tok_1234567890' "
        "https://alice:hunter2@example.test/api?api_key=abc123&keep=1 "
        "--password=secretpass --token othersecret "
        "API_KEY=sk-proj-1234567890abcdefg KEEP_ENV=$API_KEY "
        "/Users/example/secret/file.py /work/repo/src/app.py\n" + "x" * 400
    )
    redacted = redact_text(raw)
    assert "hunter2" not in redacted
    assert "abc123" not in redacted
    assert "secretpass" not in redacted
    assert "othersecret" not in redacted
    assert "sk-proj-1234567890abcdefg" not in redacted
    assert "tok_1234567890" not in redacted
    assert "KEEP_ENV=$API_KEY" in redacted
    assert "keep=1" in redacted

    preview = sanitize_command(raw, roots=("/work/repo",))
    assert "\n" not in preview
    assert "/Users/example/secret/file.py" not in preview
    assert "<host path>" in preview
    assert "src/app.py" in preview
    assert len(preview) <= COMMAND_DISPLAY_CHARS
    assert preview.endswith("\u2026")


def test_stalled_call_omits_optional_none_and_false_fields():
    call = StalledCall(
        tool_call_id="c1",
        tool_name="Bash",
        command="pytest",
        thread_id="root",
        status="open",
        duration_seconds=30.0,
    )
    dumped = call.model_dump(mode="json")
    assert dumped == {
        "tool_call_id": "c1",
        "tool_name": "Bash",
        "command": "pytest",
        "thread_id": "root",
        "agent_kind": "main",
        "status": "open",
        "duration_seconds": 30.0,
    }


def test_redact_text_handles_auth_schemes_quoted_values_compound_names_and_separators():
    cases = [
        ('curl -H "Authorization: Bearer abcdefghijklmnop"', "abcdefghijklmnop"),
        ('curl -H "Authorization: Basic dXNlcjpwYXNz"', "dXNlcjpwYXNz"),
        ("curl -H Authorization: token secretvalue", "secretvalue"),
        ('cmd --password "my secret pass"', "my secret pass"),
        ('PASSWORD="my secret pass" cmd', "my secret pass"),
        ('curl --token="foo bar" https://example.test', "foo bar"),
        ("GITHUB_TOKEN=plainsecretvalue cmd", "plainsecretvalue"),
        ("cmd --github-token=secret123", "secret123"),
        ("cmd --my-secret=secret456", "secret456"),
    ]
    for raw, secret in cases:
        redacted = redact_text(raw)
        assert secret not in redacted
        assert "<redacted>" in redacted
    assert redact_text("echo --token=ab;cmd") == "echo --token=<redacted>;cmd"


def test_wait_command_sanitizes_and_preserves_subagent_label_and_scopes_codex_ids():
    tracker = StallTracker(roots=("/work/repo",))
    tracker.set_root_session("root")
    tracker.record(
        NativeEvent(
            kind="tool",
            session_id="root",
            thread_id="root",
            data={
                "type": "tool_use",
                "id": "agent-long",
                "name": "Agent",
                "input": {"description": "d" * 300},
            },
        ),
        0.0,
    )
    tracker.record(
        NativeEvent(
            kind="metadata",
            session_id="root",
            thread_id="sub-long",
            parent_session_id="root",
            data={"agent_name": "scout API_KEY=supersecret /Users/example/x"},
        ),
        1.0,
    )
    reported = tracker.check(601.0)
    assert len(reported) == 1
    assert "supersecret" not in reported[0][0].command
    assert "/Users/example/x" not in reported[0][0].command
    assert "(subagent scout API_KEY=<redacted> <host path>)" in reported[0][0].command
    assert len(reported[0][0].command) <= COMMAND_DISPLAY_CHARS

    sibling_tracker = StallTracker()
    sibling_tracker.set_root_session("root")
    sibling_tracker.record(
        NativeEvent(
            kind="metadata",
            session_id="root",
            thread_id="sub-quiet",
            parent_session_id="root",
            data={"agent_name": "quiet-one"},
        ),
        0.0,
    )
    sibling_tracker.record(
        NativeEvent(
            kind="metadata",
            session_id="root",
            thread_id="sub-busy",
            parent_session_id="root",
            data={"agent_name": "busy-one"},
        ),
        500.0,
    )
    sibling_tracker.record(
        NativeEvent(
            kind="tool",
            session_id="root",
            thread_id="root",
            data={
                "type": "function_call",
                "call_id": "wait-quiet",
                "name": "wait",
                "input": None,
                "arguments": json.dumps({"ids": ["sub-quiet"]}),
            },
        ),
        0.0,
    )
    sibling_reported = sibling_tracker.check(600.0)
    assert [call.tool_call_id for call, _ in sibling_reported] == ["wait-quiet"]
    assert "quiet-one" in sibling_reported[0][0].command
    assert "busy-one" not in sibling_reported[0][0].command


def test_aborted_turn_closes_only_matching_turn_and_keeps_other_open_call():
    tracker = StallTracker()
    tracker.set_root_session("root")
    tracker.record(
        NativeEvent(
            kind="tool",
            session_id="root",
            thread_id="sub-1",
            turn_id="t1",
            data={"type": "tool_use", "id": "c1", "name": "Bash", "input": {"command": "one"}},
        ),
        0.0,
    )
    tracker.record(
        NativeEvent(
            kind="tool",
            session_id="root",
            thread_id="sub-1",
            turn_id="t2",
            data={"type": "tool_use", "id": "c2", "name": "Bash", "input": {"command": "two"}},
        ),
        1.0,
    )
    tracker.record(
        NativeEvent(kind="aborted", session_id="root", thread_id="sub-1", turn_id="t1"),
        2.0,
    )
    assert "sub-1" not in tracker.finished_threads
    reported = tracker.check(602.0)
    assert [call.tool_call_id for call, _ in reported] == ["c2"]


def test_wait_command_ignores_earlier_subagent_that_ended_without_completed_event():
    tracker = StallTracker()
    tracker.set_root_session("root")
    tracker.record(
        NativeEvent(
            kind="metadata",
            session_id="root",
            thread_id="sub-old",
            parent_session_id="root",
            data={"agent_name": "old-agent"},
        ),
        10.0,
    )
    tracker.record(
        NativeEvent(kind="assistant", session_id="root", thread_id="sub-old", text="done"),
        20.0,
    )
    tracker.record(
        NativeEvent(
            kind="tool",
            session_id="root",
            thread_id="root",
            data={
                "type": "tool_use",
                "id": "agent-b",
                "name": "Agent",
                "input": {"description": "Check logs"},
            },
        ),
        100.0,
    )
    tracker.record(
        NativeEvent(
            kind="metadata",
            session_id="root",
            thread_id="sub-b",
            parent_session_id="root",
            data={"agent_name": "current-agent"},
        ),
        105.0,
    )
    reported = tracker.check(705.0)
    assert len(reported) == 1
    assert "current-agent" in reported[0][0].command
    assert "old-agent" not in reported[0][0].command


def test_moved_command_stays_open_across_tool_result_and_turn_end():
    tracker = StallTracker()
    root_adapter = ClaudeAdapter()
    sub_adapter = ClaudeAdapter()
    tracker.set_root_session("root")

    for event in feed(root_adapter, claude_record("h1", None, "user", "Run", cwd="/work/repo")):
        tracker.record(event, 0.0)
    for event in feed(
        sub_adapter,
        claude_record(
            "sa1",
            None,
            "assistant",
            [
                {
                    "type": "tool_use",
                    "id": "sub-bash",
                    "name": "Bash",
                    "input": {"command": "pytest -q --all"},
                }
            ],
            agent_id="sub-1",
        ),
    ):
        tracker.record(event, 10.0)
    for event in feed(
        sub_adapter,
        claude_record(
            "sr1",
            "sa1",
            "user",
            [{"type": "tool_result", "tool_use_id": "sub-bash", "content": "Moved."}],
            agent_id="sub-1",
            toolUseResult={
                "stdout": "",
                "stderr": "",
                "interrupted": False,
                "backgroundTaskId": "b-sub",
                "timedOutAfterMs": 180000,
                "backgroundLimitMs": 1800000,
            },
        ),
    ):
        tracker.record(event, 190.0)
    tracker.record(
        NativeEvent(kind="completed", session_id="root", thread_id="sub-1", turn_id="t1"),
        200.0,
    )
    assert tracker.check(799.0) == ()
    reported = tracker.check(800.0)
    assert len(reported) == 1
    assert (reported[0][0].tool_call_id, reported[0][0].command, reported[0][0].status) == (
        "sub-bash",
        "pytest -q --all",
        "open",
    )
    assert tracker.check(1000.0) == ()
    for event in feed(
        root_adapter,
        {
            "type": "user",
            "uuid": "n1",
            "parentUuid": "h1",
            "sessionId": "root",
            "message": {
                "role": "user",
                "content": "<task-notification><task-id>b-sub</task-id><status>completed</status></task-notification>",
            },
            "origin": {"kind": "task-notification"},
            "queueTranscriptOnly": True,
        },
    ):
        tracker.record(event, 910.0)
    snap = tracker.snapshot(920.0)
    assert len(snap) == 1
    assert (snap[0].status, snap[0].reported_after_seconds, snap[0].duration_seconds) == (
        "finished",
        790.0,
        900.0,
    )


def test_foreground_subagent_is_named_by_unique_prompt_match_while_running():
    tracker = StallTracker()
    root_adapter = ClaudeAdapter()
    sub_adapter = ClaudeAdapter()
    tracker.set_root_session("root")

    for event in feed(root_adapter, claude_record("h1", None, "user", "Check", cwd="/work/repo")):
        tracker.record(event, 0.0)
    for event in feed(
        root_adapter,
        claude_record(
            "a1",
            "h1",
            "assistant",
            [
                {
                    "type": "tool_use",
                    "id": "agent-1",
                    "name": "Agent",
                    "input": {
                        "prompt": "Check auth flow carefully.",
                        "name": "auditor",
                        "description": "Audit auth",
                        "subagent_type": "security-reviewer",
                    },
                },
                {
                    "type": "tool_use",
                    "id": "agent-2",
                    "name": "Agent",
                    "input": {
                        "prompt": "Check cache layout.",
                        "description": "Cache check",
                        "subagent_type": "explorer",
                    },
                },
            ],
        ),
    ):
        tracker.record(event, 1.0)
    for agent_id, prompt, tool_id in (
        ("sub-1", "Check auth flow carefully.", "bash-1"),
        ("sub-2", "Check cache layout.", "bash-2"),
    ):
        sub_adapter = ClaudeAdapter()
        for event in feed(
            sub_adapter,
            claude_record("u", None, "user", prompt, agent_id=agent_id),
        ):
            tracker.record(event, 2.0)
        for event in feed(
            sub_adapter,
            claude_record(
                "a",
                "u",
                "assistant",
                [
                    {
                        "type": "tool_use",
                        "id": tool_id,
                        "name": "Bash",
                        "input": {"command": "sleep 9"},
                    }
                ],
                agent_id=agent_id,
            ),
        ):
            tracker.record(event, 3.0)

    reported = tracker.check(603.0)
    by_thread = {call.thread_id: call for call, _ in reported}
    assert (by_thread["sub-1"].agent_name, by_thread["sub-1"].agent_type) == (
        "auditor",
        "security-reviewer",
    )
    assert (by_thread["sub-2"].agent_name, by_thread["sub-2"].agent_type) == (
        "Cache check",
        "explorer",
    )
    assert "subagent auditor (security-reviewer, sub-1)" in format_stall_message(by_thread["sub-1"])


def test_two_foreground_subagents_with_same_prompt_keep_their_ids():
    tracker = StallTracker()
    root_adapter = ClaudeAdapter()
    tracker.set_root_session("root")

    for event in feed(root_adapter, claude_record("h1", None, "user", "Check", cwd="/work/repo")):
        tracker.record(event, 0.0)
    for event in feed(
        root_adapter,
        claude_record(
            "a1",
            "h1",
            "assistant",
            [
                {
                    "type": "tool_use",
                    "id": "agent-1",
                    "name": "Agent",
                    "input": {
                        "prompt": "Duplicate task.",
                        "name": "first",
                        "subagent_type": "worker",
                    },
                },
                {
                    "type": "tool_use",
                    "id": "agent-2",
                    "name": "Agent",
                    "input": {
                        "prompt": "Duplicate task.",
                        "name": "second",
                        "subagent_type": "worker",
                    },
                },
            ],
        ),
    ):
        tracker.record(event, 1.0)
    for agent_id, tool_id in (("sub-1", "bash-1"), ("sub-2", "bash-2")):
        sub_adapter = ClaudeAdapter()
        for event in feed(
            sub_adapter,
            claude_record("u", None, "user", "Duplicate task.", agent_id=agent_id),
        ):
            tracker.record(event, 2.0)
        for event in feed(
            sub_adapter,
            claude_record(
                "a",
                "u",
                "assistant",
                [
                    {
                        "type": "tool_use",
                        "id": tool_id,
                        "name": "Bash",
                        "input": {"command": "sleep 9"},
                    }
                ],
                agent_id=agent_id,
            ),
        ):
            tracker.record(event, 3.0)

    reported = tracker.check(603.0)
    by_thread = {call.thread_id: call for call, _ in reported}
    assert (by_thread["sub-1"].agent_name, by_thread["sub-1"].agent_type) == (None, None)
    assert (by_thread["sub-2"].agent_name, by_thread["sub-2"].agent_type) == (None, None)
    assert "subagent sub-1 running Bash: sleep 9" in format_stall_message(by_thread["sub-1"])
    assert "subagent sub-2 running Bash: sleep 9" in format_stall_message(by_thread["sub-2"])


def test_foreground_subagent_with_unmatched_prompt_keeps_id():
    tracker = StallTracker()
    tracker.set_root_session("root")
    sub_adapter = ClaudeAdapter()
    for event in feed(sub_adapter, claude_record("u", None, "user", "Mystery.", agent_id="sub-9")):
        tracker.record(event, 1.0)
    for event in feed(
        sub_adapter,
        claude_record(
            "a",
            "u",
            "assistant",
            [{"type": "tool_use", "id": "bash-9", "name": "Bash", "input": {"command": "sleep 9"}}],
            agent_id="sub-9",
        ),
    ):
        tracker.record(event, 2.0)
    reported = tracker.check(602.0)
    assert (reported[0][0].agent_name, reported[0][0].agent_type) == (None, None)
    assert "subagent sub-9 running Bash: sleep 9" in format_stall_message(reported[0][0])


def test_subagent_joins_finished_threads_when_its_moved_command_finishes():
    tracker = StallTracker()
    root_adapter = ClaudeAdapter()
    sub_adapter = ClaudeAdapter()
    tracker.set_root_session("root")
    for event in feed(root_adapter, claude_record("h1", None, "user", "Run", cwd="/work/repo")):
        tracker.record(event, 0.0)
    for event in feed(
        sub_adapter,
        claude_record(
            "sa1",
            None,
            "assistant",
            [
                {
                    "type": "tool_use",
                    "id": "sub-bash",
                    "name": "Bash",
                    "input": {"command": "pytest"},
                }
            ],
            agent_id="sub-1",
        ),
    ):
        tracker.record(event, 1.0)
    for event in feed(
        sub_adapter,
        claude_record(
            "sr1",
            "sa1",
            "user",
            [{"type": "tool_result", "tool_use_id": "sub-bash", "content": "Moved."}],
            agent_id="sub-1",
            toolUseResult={
                "stdout": "",
                "stderr": "",
                "interrupted": False,
                "backgroundTaskId": "b-sub",
                "timedOutAfterMs": 180000,
                "backgroundLimitMs": 1800000,
            },
        ),
    ):
        tracker.record(event, 181.0)
    tracker.record(
        NativeEvent(kind="completed", session_id="root", thread_id="sub-1", turn_id="t1"),
        182.0,
    )
    assert "sub-1" not in tracker.finished_threads
    for event in feed(
        root_adapter,
        {
            "type": "user",
            "uuid": "n1",
            "parentUuid": "h1",
            "sessionId": "root",
            "message": {
                "role": "user",
                "content": "<task-notification><task-id>b-sub</task-id><status>completed</status></task-notification>",
            },
            "origin": {"kind": "task-notification"},
            "queueTranscriptOnly": True,
        },
    ):
        tracker.record(event, 200.0)
    assert "sub-1" in tracker.finished_threads


def test_sidechain_before_duplicate_agent_calls_stays_unlabeled_after_one_closes():
    tracker = StallTracker()
    root_adapter = ClaudeAdapter()
    sub_adapter = ClaudeAdapter()
    tracker.set_root_session("root")
    for event in feed(root_adapter, claude_record("h1", None, "user", "Check", cwd="/work/repo")):
        tracker.record(event, 0.0)
    for event in feed(
        sub_adapter, claude_record("u", None, "user", "Same prompt.", agent_id="sub-1")
    ):
        tracker.record(event, 1.0)
    for event in feed(
        sub_adapter,
        claude_record(
            "a",
            "u",
            "assistant",
            [{"type": "tool_use", "id": "bash-1", "name": "Bash", "input": {"command": "sleep 9"}}],
            agent_id="sub-1",
        ),
    ):
        tracker.record(event, 2.0)
    for event in feed(
        root_adapter,
        claude_record(
            "a1",
            "h1",
            "assistant",
            [
                {
                    "type": "tool_use",
                    "id": "agent-1",
                    "name": "Agent",
                    "input": {"prompt": "Same prompt.", "name": "first", "subagent_type": "worker"},
                },
                {
                    "type": "tool_use",
                    "id": "agent-2",
                    "name": "Agent",
                    "input": {
                        "prompt": "Same prompt.",
                        "name": "second",
                        "subagent_type": "worker",
                    },
                },
            ],
        ),
    ):
        tracker.record(event, 3.0)
    for event in feed(
        root_adapter,
        claude_record(
            "r1",
            "a1",
            "user",
            [{"type": "tool_result", "tool_use_id": "agent-1", "content": "Done."}],
        ),
    ):
        tracker.record(event, 4.0)
    reported = tracker.check(605.0)
    by_thread = {call.thread_id: call for call, _ in reported}
    assert (by_thread["sub-1"].agent_name, by_thread["sub-1"].agent_type) == (None, None)
