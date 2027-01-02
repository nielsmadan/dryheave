import json
from pathlib import Path

import pytest

from dryheave.cli import main
from dryheave.drivers.artifacts import ArtifactWriter
from dryheave.drivers.dialogs import (
    UNRECOGNIZED,
    composer,
    composer_matches,
    composer_ready,
    dialog,
    pi_busy,
)
from dryheave.drivers.fake import FakeEventSource, FakeTerminal
from dryheave.drivers.models import NativeEvent, Screen
from dryheave.drivers.pi import PiAdapter
from dryheave.drivers.session import DriverSession
from dryheave.drivers.stalls import StallTracker
from dryheave.drivers.usage import UsageLedger
from dryheave.errors import InputError
from dryheave.live_config import live_source, materialize_live_config, snapshot_live_config
from dryheave.models import AgentKind
from dryheave.pi_policy import PI_DISCOVERY_POLICY
from dryheave.pricing import builtin_price_table
from dryheave.profile_capture import validate_target
from dryheave.profile_launch import launch_environment, materialize_profile
from dryheave.profile_models import (
    AssetSelection,
    CaptureSpec,
    LaunchPlan,
    NativeRecipe,
)
from dryheave.profile_security import inspect_pi_models_config, reject_pi_models_secrets
from dryheave.profiles import capture_profile, load_profile
from dryheave.role_choices import parse_variant, variant_recipe

RULE = "─" * 100
SCROLL_RULE = "─" * 45 + " ↑ 6 more " + "─" * 45
BUSY_RULE = "─" * 2 + " ⠇ Working " + "─" * 87
RETRY_RULE = "─" * 2 + " ⠧ Retrying (2/3) in 3s... (escape to cancel) " + "─" * 52


def pi_screen(body: str, *, top: str = RULE, extra_below: str = "", cols: int = 100) -> Screen:
    return Screen(
        text=(
            f" ▀▀█ v1.12.0\n\n{top}\n{body}\n{RULE}\n{extra_below}"
            "/tmp/repo (main)\n0.0%/33k (auto)  stub-local"
        ),
        exited=None,
        cols=cols,
        rows=30,
    )


def test_pi_adapter_tracks_lifecycle_tools_stalls_and_usage():
    adapter = PiAdapter()
    records = [
        {"type": "session", "version": 3, "id": "sess-1", "cwd": "/repo"},
        {"type": "model_change", "id": "m1", "provider": "localstub", "modelId": "stub-local"},
        {"type": "thinking_level_change", "id": "t1", "thinkingLevel": "low"},
        {
            "type": "message",
            "id": "u1",
            "message": {"role": "user", "content": [{"type": "text", "text": "Fix bug"}]},
        },
        {
            "type": "message",
            "id": "a1",
            "message": {
                "role": "assistant",
                "provider": "localstub",
                "model": "stub-local",
                "responseId": "r1",
                "content": [
                    {
                        "type": "toolCall",
                        "id": "c1",
                        "name": "read",
                        "arguments": {"path": "app.py"},
                    }
                ],
                "usage": {
                    "input": 10,
                    "output": 5,
                    "cacheRead": 3,
                    "cacheWrite": 2,
                    "cacheWrite1h": 1,
                    "reasoning": 2,
                    "totalTokens": 20,
                },
                "stopReason": "toolUse",
            },
        },
        {
            "type": "message",
            "id": "tr1",
            "message": {
                "role": "toolResult",
                "toolCallId": "c1",
                "toolName": "read",
                "content": [{"type": "text", "text": "code"}],
                "isError": False,
            },
        },
        {
            "type": "message",
            "id": "a2",
            "message": {
                "role": "assistant",
                "provider": "localstub",
                "model": "stub-local",
                "responseId": "r2",
                "content": [{"type": "text", "text": "Done."}],
                "usage": {
                    "input": 12,
                    "output": 7,
                    "cacheRead": 4,
                    "cacheWrite": 0,
                    "totalTokens": 23,
                },
                "stopReason": "stop",
            },
        },
    ]
    events = [event for rec in records for event in adapter.feed(rec)]
    assert [e.kind for e in events] == [
        "metadata",
        "metadata",
        "metadata",
        "accepted",
        "started",
        "metadata",
        "usage",
        "tool",
        "tool",
        "metadata",
        "usage",
        "assistant",
        "completed",
    ]
    assert events[0].data == {"cwd": "/repo", "session_version": "3"}
    assert events[1].data == {"provider": "localstub", "model": "stub-local"}
    assert events[2].data == {"effort": "low"}
    assert events[3].turn_id == "u1" and events[3].text == "Fix bug"
    assert events[8].data["toolCallId"] == "c1" and events[8].data["toolName"] == "read"
    assert events[-1].text == "Done."
    assert adapter.turn_id is None

    assert (
        adapter.feed({"type": "message", "id": "u0", "message": {"role": "user", "content": ""}})
        == ()
    )
    err_events = adapter.feed(
        {
            "type": "message",
            "id": "u2",
            "message": {"role": "user", "content": "Retry me"},
        }
    )
    assert err_events[0].turn_id == "u2"
    err_msg = adapter.feed(
        {
            "type": "message",
            "id": "a3",
            "message": {
                "role": "assistant",
                "content": [],
                "stopReason": "error",
                "errorMessage": "500: transient",
            },
        }
    )
    assert err_msg[0].data["turn_error"] is True
    assert adapter.turn_id == "u2"

    compaction = adapter.feed(
        {"type": "compaction", "id": "k1", "usage": {"input": 4, "output": 2}}
    )
    branch = adapter.feed(
        {"type": "branch_summary", "id": "b1", "usage": {"input": 3, "output": 1}}
    )
    bash_events = adapter.feed(
        {
            "type": "message",
            "id": "be1",
            "message": {
                "role": "bashExecution",
                "command": "ls",
                "output": "boats.py",
                "exitCode": 0,
            },
        }
    )
    tr_usage = adapter.feed(
        {
            "type": "message",
            "id": "tr2",
            "message": {
                "role": "toolResult",
                "toolCallId": "c2",
                "toolName": "sub",
                "content": "ok",
                "usage": {"input": 5, "output": 2},
            },
        }
    )
    assert compaction[0].kind == "usage"
    assert branch[0].kind == "usage"
    assert [e.data["type"] for e in bash_events] == ["toolCall", "toolResult"]
    assert [e.kind for e in tr_usage] == ["tool", "usage"]
    ledger = UsageLedger(AgentKind.PI)
    for event in events:
        if event.kind == "usage":
            ledger.add(event.model_copy(update={"source": "s.jsonl", "line": 1}))
    snaps = ledger.snapshot()
    assert len(snaps) == 2
    assert snaps[0].usage is not None
    assert (
        snaps[0].usage.uncached_input,
        snaps[0].usage.cache_read,
        snaps[0].usage.cache_write,
        snaps[0].usage.cache_write_1h,
        snaps[0].usage.output,
        snaps[0].usage.reasoning,
    ) == (10, 3, 2, 1, 5, 2)

    tracker = StallTracker(stall_seconds=10.0)
    tracker.set_root_session("sess-1")
    open_event = next(e for e in events if e.kind == "tool" and e.data.get("type") == "toolCall")
    close_event = next(e for e in events if e.kind == "tool" and e.data.get("type") == "toolResult")
    tracker.record(open_event, 0.0)
    assert len(tracker.check(15.0)) == 1
    tracker.record(close_event, 20.0)
    finished = tracker.snapshot(25.0)
    assert finished[0].status == "finished"
    assert finished[0].duration_seconds == 20.0

    with pytest.raises(InputError, match="session identity"):
        adapter.feed({"type": "session", "version": 3, "id": "sess-2", "cwd": "/repo"})


@pytest.mark.parametrize("stop_reason", ["aborted", "length"])
def test_pi_adapter_maps_aborted_and_length_to_aborted(stop_reason):
    adapter = PiAdapter()
    adapter.feed({"type": "session", "version": 3, "id": "s1", "cwd": "/repo"})
    adapter.feed({"type": "message", "id": "u1", "message": {"role": "user", "content": "hi"}})
    events = adapter.feed(
        {
            "type": "message",
            "id": "a1",
            "message": {
                "role": "assistant",
                "content": [],
                "stopReason": stop_reason,
                "errorMessage": "stopped",
            },
        }
    )
    assert events[-1].kind == "aborted"
    assert events[-1].data["stop_reason"] == stop_reason


def test_pi_driver_waits_through_retry_then_reports_error(tmp_path):
    from dryheave.drivers.models import DriverLimits

    idle = pi_screen("")
    retrying = pi_screen("", top=RETRY_RULE)
    turn_events = [
        NativeEvent(
            kind="accepted",
            session_id="s1",
            thread_id="s1",
            turn_id="u1",
            native_id="u1",
            text="hi",
        ),
        NativeEvent(kind="started", session_id="s1", thread_id="s1", turn_id="u1", native_id="u1"),
        NativeEvent(
            kind="metadata",
            session_id="s1",
            thread_id="s1",
            turn_id="u1",
            data={"turn_error": True, "stop_reason": "error", "error_message": "500: boom"},
        ),
    ]
    source = FakeEventSource(
        [[NativeEvent(kind="metadata", session_id="s1", thread_id="s1", data={"cwd": "/repo"})]]
    )

    class PiFakeTerminal(FakeTerminal):
        def paste(self, text: str) -> None:
            self.pastes.append(text)
            self.current = pi_screen(text)

        def enter(self) -> None:
            super().enter()
            self.current = idle
            source.batches.append(turn_events)

    terminal = PiFakeTerminal([idle, idle, pi_screen("hi"), idle, retrying, idle, idle])
    plan = LaunchPlan(
        profile_id="a" * 64,
        agent=AgentKind.PI,
        argv=("pi",),
        cwd="/repo",
        executable={"requested": "pi", "resolved": "/opt/bin/pi", "expected_version": None},
        config_roots={"config": str(tmp_path / "cfg")},
        generated_environment={},
        environment_references=(),
        runtime_files=(),
        generated_files={},
        overlays=(),
        discovery_roots=(),
        issues=(),
        fidelity="captured",
        launchable=True,
    )
    artifacts = ArtifactWriter(tmp_path / "artifacts", 1_000_000)
    session = DriverSession(
        terminal,
        source,
        artifacts,
        agent=AgentKind.PI,
        limits=DriverLimits(duration_seconds=2, max_polls=20, poll_seconds=0.01),
    )
    with session:
        assert session.start(plan, {}).state == "ready"
        sub = session.prepare("hi")
        obs = session.deliver(sub)
        assert not terminal.screens
        assert session.observe_turn().state == "error"
    assert obs.state == "error"
    assert "500: boom" in obs.reason
    assert obs.accepted_id == "u1"


def test_pi_driver_recovers_after_retry_and_detects_preturn_auth_error(tmp_path):
    from dryheave.drivers.models import DriverLimits

    idle = pi_screen("")
    retry_source = FakeEventSource(
        [[NativeEvent(kind="metadata", session_id="s1", thread_id="s1", data={"cwd": "/repo"})]]
    )

    class RetryTerminal(FakeTerminal):
        def paste(self, text: str) -> None:
            self.pastes.append(text)
            self.current = pi_screen(text)

        def enter(self) -> None:
            super().enter()
            self.current = idle
            retry_source.batches.extend(
                [
                    [
                        NativeEvent(
                            kind="accepted",
                            session_id="s1",
                            thread_id="s1",
                            turn_id="u1",
                            native_id="u1",
                            text="hi",
                        ),
                        NativeEvent(
                            kind="started",
                            session_id="s1",
                            thread_id="s1",
                            turn_id="u1",
                            native_id="u1",
                        ),
                        NativeEvent(
                            kind="metadata",
                            session_id="s1",
                            thread_id="s1",
                            turn_id="u1",
                            data={"turn_error": True, "error_message": "500: retry"},
                        ),
                    ],
                    [
                        NativeEvent(
                            kind="assistant",
                            session_id="s1",
                            thread_id="s1",
                            turn_id="u1",
                            text="recovered",
                        ),
                        NativeEvent(
                            kind="completed",
                            session_id="s1",
                            thread_id="s1",
                            turn_id="u1",
                            text="recovered",
                        ),
                    ],
                ]
            )

    plan = LaunchPlan(
        profile_id="a" * 64,
        agent=AgentKind.PI,
        argv=("pi",),
        cwd="/repo",
        executable={"requested": "pi", "resolved": "/opt/bin/pi", "expected_version": None},
        config_roots={"config": str(tmp_path / "cfg")},
        generated_environment={},
        environment_references=(),
        runtime_files=(),
        generated_files={},
        overlays=(),
        discovery_roots=(),
        issues=(),
        fidelity="captured",
        launchable=True,
    )
    limits = DriverLimits(duration_seconds=2, max_polls=20, poll_seconds=0.01)
    with DriverSession(
        RetryTerminal([idle, idle, pi_screen("hi"), idle, idle]),
        retry_source,
        ArtifactWriter(tmp_path / "a1", 1_000_000),
        agent=AgentKind.PI,
        limits=limits,
    ) as session:
        assert session.start(plan, {}).state == "ready"
        obs = session.deliver(session.prepare("hi"))
    assert obs.state == "completed" and obs.text == "recovered"

    auth_err_screen = pi_screen("")
    auth_err_screen = auth_err_screen.model_copy(
        update={"text": "Error: No API key found for openai.\n" + auth_err_screen.text}
    )

    class AuthErrTerminal(FakeTerminal):
        def paste(self, text: str) -> None:
            self.pastes.append(text)
            self.current = pi_screen(text)

        def enter(self) -> None:
            super().enter()
            self.current = auth_err_screen

    with DriverSession(
        AuthErrTerminal([idle, idle, pi_screen("hi"), auth_err_screen, auth_err_screen]),
        FakeEventSource(
            [[NativeEvent(kind="metadata", session_id="s1", thread_id="s1", data={"cwd": "/repo"})]]
        ),
        ArtifactWriter(tmp_path / "a2", 1_000_000),
        agent=AgentKind.PI,
        limits=limits,
    ) as session:
        assert session.start(plan, {}).state == "ready"
        obs = session.deliver(session.prepare("hi"))
    assert obs.state == "error" and "No API key found" in obs.reason

    prior_source = FakeEventSource(
        [[NativeEvent(kind="metadata", session_id="s1", thread_id="s1", data={"cwd": "/repo"})]]
    )

    class PriorErrTerminal(FakeTerminal):
        def paste(self, text: str) -> None:
            self.pastes.append(text)
            self.current = auth_err_screen.model_copy(
                update={"text": "Error: No API key found for openai.\n" + pi_screen(text).text}
            )

        def enter(self) -> None:
            super().enter()
            self.current = auth_err_screen
            prior_source.batches.append(
                [
                    NativeEvent(
                        kind="accepted",
                        session_id="s1",
                        thread_id="s1",
                        turn_id="u2",
                        native_id="u2",
                        text="ok",
                    ),
                    NativeEvent(
                        kind="started",
                        session_id="s1",
                        thread_id="s1",
                        turn_id="u2",
                        native_id="u2",
                    ),
                    NativeEvent(
                        kind="completed",
                        session_id="s1",
                        thread_id="s1",
                        turn_id="u2",
                        text="done",
                    ),
                ]
            )

    typed_prior = auth_err_screen.model_copy(
        update={"text": "Error: No API key found for openai.\n" + pi_screen("ok").text}
    )
    with DriverSession(
        PriorErrTerminal([auth_err_screen, auth_err_screen, typed_prior, auth_err_screen]),
        prior_source,
        ArtifactWriter(tmp_path / "a3", 1_000_000),
        agent=AgentKind.PI,
        limits=limits,
    ) as session:
        assert session.start(plan, {}).state == "ready"
        obs = session.deliver(session.prepare("ok"))
    assert obs.state == "completed" and obs.text == "done"


def test_pi_dialogs_and_composer_screens():
    empty = pi_screen("")
    assert composer_ready(AgentKind.PI, empty) is True
    assert composer(AgentKind.PI, empty) == ""
    assert dialog(AgentKind.PI, empty) is None

    compacted = Screen(
        text=" ▀▀█ v1.12.0\n\n" + RULE + "\n\n" + RULE + "\n/tmp/repo (main)\n?/200k (auto)  stub",
        exited=None,
        cols=100,
        rows=30,
    )
    assert composer_ready(AgentKind.PI, compacted) is True
    assert composer(AgentKind.PI, compacted) == ""

    typed = pi_screen("Inspect boats.py")
    assert composer(AgentKind.PI, typed) == "Inspect boats.py"
    assert composer_matches(AgentKind.PI, typed, "Inspect boats.py") is True

    lines = [f"paragraph line {i}: word word" for i in range(15)]
    scrolled = pi_screen("\n".join(lines[-9:]), top=SCROLL_RULE)
    assert composer_matches(AgentKind.PI, scrolled, "\n".join(lines)) is True
    assert (
        composer_matches(AgentKind.PI, pi_screen("\n".join(lines[-9:])), "\n".join(lines)) is False
    )

    long_lines_prompt = "\n".join(f"line {i}" for i in range(12))
    assert composer_matches(AgentKind.PI, pi_screen("[paste #1 +12 lines]"), long_lines_prompt)
    assert not composer_matches(AgentKind.PI, pi_screen("[paste #1 +11 lines]"), long_lines_prompt)

    long_chars_prompt = "a\tb" * 400 + "\U0001f680"
    expected_chars = len(long_chars_prompt.replace("\t", "    ").encode("utf-16-le")) // 2
    assert composer_matches(
        AgentKind.PI, pi_screen(f"[paste #2 {expected_chars} chars]"), long_chars_prompt
    )

    exact_wrap = "x" * 100
    assert composer_matches(
        AgentKind.PI, pi_screen(exact_wrap[:99] + "\n" + exact_wrap[99:]), exact_wrap
    )

    assert pi_busy(pi_screen("", top=BUSY_RULE)) is True
    assert composer_ready(AgentKind.PI, pi_screen("", top=BUSY_RULE)) is False
    assert pi_busy(pi_screen("", top=RETRY_RULE)) is True
    transcript_divider = Screen(
        text=" ── divider ──\n\n" + RULE + "\n\n" + RULE + "\n/tmp/repo (main)\n0.0%/33k  stub",
        exited=None,
        cols=100,
        rows=30,
    )
    assert pi_busy(transcript_divider) is False

    trust = Screen(
        text="Trust project folder?\n/tmp/repo\n→ Trust\n  Do not trust\n↑↓ navigate  enter select  escape/ctrl+c cancel\n"
        + RULE,
        exited=None,
    )
    assert dialog(AgentKind.PI, trust) is not None
    assert dialog(AgentKind.PI, trust).state == "approval"

    nomodel = Screen(
        text="Warning: No models available. Use /login to log into a provider via OAuth or API key.\n"
        + RULE
        + "\n\n"
        + RULE
        + "\n/tmp/repo\n0.0%/0  no-model",
        exited=None,
    )
    assert dialog(AgentKind.PI, nomodel).state == "unsupported"
    quoted_nomodel = pi_screen("")
    quoted_nomodel = quoted_nomodel.model_copy(
        update={
            "text": "Warning: No models available. Use /login to log into a provider\n"
            + quoted_nomodel.text
        }
    )
    assert dialog(AgentKind.PI, quoted_nomodel) is None

    unknown = Screen(
        text="Pick a mode\n→ Fast\n  Thorough\n↑↓ navigate  enter select  escape/ctrl+c cancel",
        exited=None,
    )
    obs = dialog(AgentKind.PI, unknown)
    assert obs is not None and obs.state == "unsupported" and obs.reason == UNRECOGNIZED

    cancel_only = Screen(
        text="Select option\n→ Alpha\n  Beta\nescape/ctrl+c cancel",
        exited=None,
    )
    cancel_obs = dialog(AgentKind.PI, cancel_only)
    assert cancel_obs is not None and cancel_obs.state == "unsupported"
    assert cancel_obs.reason == UNRECOGNIZED


def test_pi_models_secret_screening_allows_env_refs_and_rejects_literals():
    ok = json.dumps(
        {
            "providers": {
                "local": {
                    "baseUrl": "http://127.0.0.1:8080/v1",
                    "api": "openai-completions",
                    "apiKey": "$LOCAL_API_KEY",
                    "headers": {"Authorization": "Bearer ${LOCAL_API_KEY}"},
                    "models": [{"id": "stub-local"}],
                }
            }
        }
    ).encode()
    assert inspect_pi_models_config(ok, "models.json", location="models.json")["providers"]

    for bad_key in ("ollama", "!echo secret", ""):
        bad = json.dumps(
            {"providers": {"local": {"baseUrl": "http://127.0.0.1:8080/v1", "apiKey": bad_key}}}
        ).encode()
        with pytest.raises(InputError):
            reject_pi_models_secrets(bad, json.loads(bad), location="models.json")

    bad_url = json.dumps(
        {"providers": {"local": {"baseUrl": "http://user:pw@127.0.0.1:8080/v1"}}}
    ).encode()
    with pytest.raises(InputError, match="URL password"):
        reject_pi_models_secrets(bad_url, json.loads(bad_url), location="models.json")

    bad_hdr = json.dumps(
        {"providers": {"local": {"headers": {"Authorization": "Bearer literal-token"}}}}
    ).encode()
    with pytest.raises(InputError, match="headers\\.Authorization"):
        reject_pi_models_secrets(bad_hdr, json.loads(bad_hdr), location="models.json")

    cmd_hdr = json.dumps(
        {"providers": {"local": {"headers": {"X-Custom-Header": "!cat secret"}}}}
    ).encode()
    with pytest.raises(InputError, match="command field") as caught:
        reject_pi_models_secrets(cmd_hdr, json.loads(cmd_hdr), location="models.json")
    assert "!cat secret" not in str(caught.value)

    bad_json_secret = b'{"providers": {"local": {"apiKey": "sk-1234567890abcdef1234567890",}}}'
    with pytest.raises(InputError, match="credential"):
        inspect_pi_models_config(bad_json_secret, "models.json", location="models.json")


def test_pi_profile_launch_isolates_context_files_and_strips_claude_credentials(
    store, tmp_path: Path
):
    src = tmp_path / "src"
    src.mkdir()
    (src / "models.json").write_text(
        json.dumps(
            {
                "providers": {
                    "local": {
                        "baseUrl": "http://127.0.0.1:8080/v1",
                        "api": "openai-completions",
                        "apiKey": "$LOCAL_API_KEY",
                        "models": [{"id": "stub-local"}],
                    }
                }
            }
        )
    )
    (src / "AGENTS.md").write_text("GLOBAL PI RULE\n")
    skill_dir = src / "skills" / "demo"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: demo\n---\nDemo\n")
    spec = CaptureSpec(
        recipe=NativeRecipe(
            agent=AgentKind.PI,
            executable="/opt/bin/pi",
            model="local/stub-local",
            effort="off",
            pi_discovery=PI_DISCOVERY_POLICY,
            environment=({"name": "LOCAL_API_KEY", "source": "inherited"},),
        ),
        include_roots={"r": str(src)},
        assets=(
            AssetSelection(
                root="r",
                path="models.json",
                kind="config",
                layer="global",
                target_root="config",
                target="models.json",
            ),
            AssetSelection(
                root="r",
                path="AGENTS.md",
                kind="instruction",
                layer="global",
                target_root="config",
                target="AGENTS.md",
            ),
            AssetSelection(
                root="r",
                path="skills/demo",
                kind="skill",
                layer="global",
                target_root="config",
                target="skills/demo",
            ),
        ),
    )
    profile_id = capture_profile(store, spec)
    loaded = load_profile(store, profile_id)
    assert loaded.recipe.pi_discovery == PI_DISCOVERY_POLICY

    parent = tmp_path / "parent"
    ws = parent / "repo"
    ws.mkdir(parents=True)
    (parent / "AGENTS.md").write_text("NEW ANSWER LEAK\n")
    (ws / "AGENTS.md").write_text("FROZEN START RULE\n")
    plan = materialize_profile(store, profile_id, tmp_path / "dest", ws)
    for flag in (
        "--offline",
        "--no-extensions",
        "--no-skills",
        "--no-prompt-templates",
        "--no-themes",
        "--no-mcp",
        "--no-context-files",
        "--no-approve",
    ):
        assert flag in plan.argv
    assert str(tmp_path / "dest/config/AGENTS.md") in plan.argv
    assert str(ws / "AGENTS.md") in plan.argv
    assert str(parent / "AGENTS.md") not in plan.argv
    assert str(tmp_path / "dest/config/skills/demo") in plan.argv
    assert (tmp_path / "dest/config/settings.json").is_file()
    env = launch_environment(
        plan,
        {"PATH": "/bin", "LOCAL_API_KEY": "rt", "CLAUDE_CODE_OAUTH_TOKEN": "secret"},
    )
    assert env["LOCAL_API_KEY"] == "rt"
    assert env["PI_OFFLINE"] == "1"
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env


def test_pi_provider_pricing_judges_filter_and_log_usage(tmp_path: Path):
    from dryheave.judges import _action
    from dryheave.logs.pi import parse
    from dryheave.metrics import _charge
    from dryheave.result_models import UsageCharge
    from dryheave.token_usage import pi_usage

    priced_usage = pi_usage(
        {"input": 100, "output": 50, "cacheRead": 0, "cacheWrite": 0}, provenance="p"
    )
    proxied = _charge(
        UsageCharge(
            identity="c" * 64,
            usage=priced_usage,
            observed_model="claude-sonnet-4-6",
            requested_model="localstub/claude-sonnet-4-6",
            model_basis="observed",
            raw_evidence_sha256="d" * 64,
            reason="pi",
        ),
        builtin_price_table(),
        per_request=True,
        provider="localstub",
    )
    assert proxied.cost is None and proxied.cost_kind == "unknown"

    tool_result_event = NativeEvent(
        kind="tool",
        session_id="s1",
        thread_id="s1",
        data={"type": "toolResult", "toolName": "read", "toolCallId": "c1"},
    )
    assert _action(tool_result_event, ()) is None

    log = tmp_path / "pi-compaction.jsonl"
    log.write_text(
        "\n".join(
            json.dumps(item)
            for item in (
                {"type": "session", "version": 3, "id": "s1", "cwd": "/repo"},
                {"type": "compaction", "id": "k1", "usage": {"input": 7, "output": 3}},
                {"type": "branch_summary", "id": "b1", "usage": {"input": 5, "output": 2}},
            )
        )
        + "\n"
    )
    parsed = parse(log)
    assert {item.identity for item in parsed.usage} == {"k1", "b1"}


def test_pi_profile_create_cli_and_target_validation(store, tmp_path: Path, capsys):
    models = tmp_path / "models.json"
    models.write_text(
        json.dumps(
            {
                "providers": {
                    "local": {
                        "baseUrl": "http://127.0.0.1:9000/v1",
                        "api": "openai-completions",
                        "apiKey": "$LOCAL_KEY",
                        "models": [{"id": "stub-local"}],
                    }
                }
            }
        )
    )
    common = ["--store", str(store.root), "--json"]
    assert (
        main(
            [
                *common,
                "advanced",
                "profile",
                "create",
                "pi-local",
                "--agent",
                "pi",
                "--executable",
                "/opt/bin/pi",
                "--model",
                "local/stub-local",
                "--effort",
                "off",
                "--models",
                str(models),
                "--environment",
                "LOCAL_KEY",
            ]
        )
        == 0
    )
    capsys.readouterr()
    profile = load_profile(store, "pi-local")
    assert profile.recipe.agent == AgentKind.PI
    assert profile.recipe.effort == "off"
    assert [asset.target for asset in profile.assets] == ["models.json"]

    assert (
        main(
            [
                *common,
                "advanced",
                "profile",
                "create",
                "bad-claude",
                "--agent",
                "claude",
                "--model",
                "claude-sonnet-4-6",
                "--models",
                str(models),
            ]
        )
        == 2
    )
    capsys.readouterr()

    for bad_selection in (
        AssetSelection(
            root="r",
            path="a",
            kind="resource",
            layer="global",
            target_root="config",
            target="models.json",
        ),
    ):
        with pytest.raises(InputError, match="kind 'config'"):
            validate_target(AgentKind.PI, bad_selection)

    with pytest.raises(ValueError, match="Pi selected policy supports only --verbose"):
        NativeRecipe(
            agent=AgentKind.PI,
            executable="pi",
            model="local/m",
            pi_discovery=PI_DISCOVERY_POLICY,
            arguments=("-e", "ext.js"),
        )

    assert (
        main(
            [
                *common,
                "advanced",
                "profile",
                "create",
                "bad-codex-off",
                "--agent",
                "codex",
                "--effort",
                "off",
            ]
        )
        == 2
    )
    capsys.readouterr()

    for selection in (
        AssetSelection(
            root="r",
            path="a",
            kind="config",
            layer="global",
            target_root="config",
            target="config.toml",
        ),
        AssetSelection(
            root="r",
            path="a",
            kind="plugin",
            layer="global",
            target_root="config",
            target="plugins/x",
        ),
        AssetSelection(
            root="r",
            path="a",
            kind="skill",
            layer="global",
            target_root="home",
            target=".agents/skills/s/SKILL.md",
        ),
        AssetSelection(
            root="r",
            path="a",
            kind="config",
            layer="global",
            target_root="config",
            target=".claude/settings.json",
        ),
    ):
        with pytest.raises(InputError):
            validate_target(AgentKind.PI, selection)


def test_pi_live_config_snapshot_and_materialization(tmp_path: Path):
    home = tmp_path / "home"
    pi_home = home / ".pi" / "agent"
    pi_home.mkdir(parents=True)
    (pi_home / "settings.json").write_text('{"cacheWarming":"off"}')
    (pi_home / "models.json").write_text(
        json.dumps(
            {
                "providers": {
                    "local": {
                        "baseUrl": "http://127.0.0.1:9000/v1",
                        "api": "openai-completions",
                        "apiKey": "$LOCAL_KEY",
                        "models": [{"id": "stub-local"}],
                    }
                }
            }
        )
    )
    (pi_home / "AGENTS.md").write_text("USER PI RULE\n")
    (pi_home / "auth.json").write_text('{"openai":"secret-must-not-copy"}')
    skill = pi_home / "skills" / "s1"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: s1\n---\nBody\n")
    snapshot = tmp_path / "snap"
    manifest = snapshot_live_config(live_source(AgentKind.PI, {}, home), snapshot)
    assert manifest.agent == AgentKind.PI
    assert manifest.skills == ("s1",)
    assert "auth.json" not in manifest.entries
    assert not (snapshot / "auth.json").exists()

    dest = tmp_path / "dest"
    dest.mkdir()
    ws = tmp_path / "ws"
    ws.mkdir()
    recipe = NativeRecipe(agent=AgentKind.PI, executable="/opt/bin/pi", config_source="live")
    materialize_live_config(snapshot, dest, ws, recipe, manifest)
    assert (dest / "models.json").is_file()
    assert not (dest / "auth.json").exists()

    (pi_home / "models.json").write_text(
        json.dumps(
            {
                "providers": {
                    "local": {"baseUrl": "http://127.0.0.1:9000/v1", "apiKey": "literal-key"}
                }
            }
        )
    )
    with pytest.raises(InputError, match="credential"):
        snapshot_live_config(live_source(AgentKind.PI, {}, home), tmp_path / "snap-bad")


def test_pi_live_materialize_profile_loads_global_before_project_and_skills(store, tmp_path: Path):
    from dryheave.profile_launch import LaunchOptions, LiveSnapshots

    home = tmp_path / "home"
    pi_home = home / ".pi" / "agent"
    (pi_home / "skills" / "user-skill").mkdir(parents=True)
    (pi_home / "skills" / "dryheave-create-bench").mkdir(parents=True)
    (pi_home / "skills" / ".disabled").mkdir(parents=True)
    (pi_home / "prompts").mkdir(parents=True)
    (pi_home / "themes").mkdir(parents=True)
    (pi_home / "AGENTS.override.md").write_text("GLOBAL OVERRIDE\n")
    (pi_home / "SYSTEM.md").write_text("SYSTEM RULE\n")
    (pi_home / "skills" / "user-skill" / "SKILL.md").write_text("---\nname: user-skill\n---\n")
    (pi_home / "skills" / "dryheave-create-bench" / "SKILL.md").write_text(
        "---\nname: dryheave-create-bench\n---\n"
    )
    (pi_home / "skills" / ".disabled" / "SKILL.md").write_text("---\nname: hidden\n---\n")
    (pi_home / "skills" / "alias.md").write_text("---\nname: dryheave-run-baseline\n---\n")
    (pi_home / "prompts" / "check.md").write_text("Check it\n")
    (pi_home / "themes" / "dark.json").write_text("{}")

    snap_root = tmp_path / "snaps"
    manifest = snapshot_live_config(
        live_source(AgentKind.PI, {}, home), snap_root / "live-config-pi"
    )
    assert "SYSTEM.md" in manifest.entries
    assert manifest.instructions_sha256 is not None

    recipe = variant_recipe(parse_variant("local=pi:local/stub-local@off"), "/opt/bin/pi")
    profile_id = capture_profile(store, CaptureSpec(recipe=recipe))
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "AGENTS.md").write_text("PROJECT RULE\n")
    dest = tmp_path / "dest"
    plan = materialize_profile(
        store,
        profile_id,
        dest,
        ws,
        LaunchOptions(live=LiveSnapshots(snap_root, {AgentKind.PI: manifest})),
    )
    assert "ambient-plugin" not in {issue.code for issue in plan.issues}
    assert "config/settings.json" in plan.generated_files
    assert (dest / "config" / "settings.json").is_file()
    argv = list(plan.argv)
    prompts = [argv[i + 1] for i, flag in enumerate(argv) if flag == "--append-system-prompt"]
    assert prompts == [str(dest / "config" / "AGENTS.override.md"), str(ws / "AGENTS.md")]
    skills = [argv[i + 1] for i, flag in enumerate(argv) if flag == "--skill"]
    assert skills == [str(dest / "config" / "skills" / "user-skill")]
    assert "--prompt-template" in argv
    assert "--theme" in argv


def test_pi_live_launch_environment_strips_claude_credentials(tmp_path: Path):
    plan = LaunchPlan(
        profile_id="a" * 64,
        agent=AgentKind.PI,
        argv=("pi",),
        cwd=str(tmp_path),
        executable={"requested": "pi", "resolved": "/opt/bin/pi", "expected_version": None},
        config_roots={"config": str(tmp_path / "cfg")},
        generated_environment={"PI_OFFLINE": "1"},
        environment_references=(),
        environment_policy="inherited",
        runtime_files=(),
        generated_files={},
        overlays=(),
        discovery_roots=(),
        issues=(),
        fidelity="captured",
        launchable=True,
    )
    env = launch_environment(
        plan,
        {
            "PATH": "/bin",
            "LOCAL_KEY": "ok",
            "CLAUDE_CODE_OAUTH_TOKEN": "nope",
            "ANTHROPIC_API_KEY": "keep-for-pi-provider",
            "ANTHROPIC_AUTH_TOKEN": "keep-for-pi-provider",
        },
    )
    assert env["LOCAL_KEY"] == "ok"
    assert env["PI_OFFLINE"] == "1"
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env
    assert env["ANTHROPIC_API_KEY"] == "keep-for-pi-provider"
    assert env["ANTHROPIC_AUTH_TOKEN"] == "keep-for-pi-provider"  # noqa: S105
