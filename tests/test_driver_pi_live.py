import http.server
import json
import shutil
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from dryheave.drivers.artifacts import ArtifactWriter
from dryheave.drivers.log_source import NativeLogSource, native_log_root
from dryheave.drivers.models import DriverLimits
from dryheave.drivers.session import DriverSession
from dryheave.drivers.tui_test import TuiTestTerminal
from dryheave.models import AgentKind
from dryheave.profile_launch import launch_environment, materialize_profile
from dryheave.profile_models import (
    AssetSelection,
    CaptureSpec,
    ExecutableResolution,
    LaunchPlan,
    NativeRecipe,
)
from dryheave.profiles import capture_profile
from dryheave.storage import ObjectStore

PI_EXECUTABLE = shutil.which("pi")


class _StubState:
    def __init__(self) -> None:
        self.mode = "boats"
        self.requests: list[dict[str, Any]] = []

    def reset(self, mode: str) -> None:
        self.mode = mode
        self.requests.clear()


def _sse_payload(chunks: list[dict[str, Any]]) -> bytes:
    lines = [f"data: {json.dumps(chunk)}\n\n" for chunk in chunks]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode()


@contextmanager
def _stub_server(state: _StubState) -> Iterator[int]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            state.requests.append(
                {"path": self.path, "auth": self.headers.get("Authorization"), "body": body}
            )
            if state.mode == "error":
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"error": {"message": "stub outage"}}).encode())
                return
            if state.mode == "length":
                self._stream_text(
                    "Truncated", finish_reason="length", prompt_tokens=15, out_tokens=9
                )
                return
            if state.mode == "boats":
                messages = body.get("messages", [])
                last = messages[-1] if messages else {}
                if last.get("role") != "tool":
                    code = (
                        "def book(bookings, boat, start):\n"
                        "    return [*bookings, (boat, start)]\n\n"
                        "def cancel(bookings, boat, start):\n"
                        "    return [b for b in bookings if not (b[0] == boat and b[1] == start)]\n"
                    )
                    self._stream_tool(
                        "call_write_1", "write", {"path": "boats.py", "content": code}
                    )
                    return
                self._stream_text(
                    "Added cancel().", finish_reason="stop", prompt_tokens=20, out_tokens=6
                )
                return
            self._stream_text("Done.", finish_reason="stop", prompt_tokens=12, out_tokens=4)

        def _stream_text(
            self, text: str, *, finish_reason: str, prompt_tokens: int, out_tokens: int
        ) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            rid = f"chatcmpl-stub-{len(state.requests)}"
            self.wfile.write(
                _sse_payload(
                    [
                        {
                            "id": rid,
                            "object": "chat.completion.chunk",
                            "model": "stub-local",
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {"role": "assistant", "content": text},
                                    "finish_reason": None,
                                }
                            ],
                        },
                        {
                            "id": rid,
                            "object": "chat.completion.chunk",
                            "model": "stub-local",
                            "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
                        },
                        {
                            "id": rid,
                            "object": "chat.completion.chunk",
                            "model": "stub-local",
                            "choices": [],
                            "usage": {
                                "prompt_tokens": prompt_tokens,
                                "completion_tokens": out_tokens,
                                "total_tokens": prompt_tokens + out_tokens,
                                "prompt_tokens_details": {"cached_tokens": 5},
                            },
                        },
                    ]
                )
            )
            self.wfile.flush()

        def _stream_tool(self, call_id: str, name: str, arguments: dict[str, Any]) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            rid = f"chatcmpl-stub-{len(state.requests)}"
            self.wfile.write(
                _sse_payload(
                    [
                        {
                            "id": rid,
                            "object": "chat.completion.chunk",
                            "model": "stub-local",
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {
                                        "role": "assistant",
                                        "tool_calls": [
                                            {
                                                "index": 0,
                                                "id": call_id,
                                                "type": "function",
                                                "function": {
                                                    "name": name,
                                                    "arguments": json.dumps(arguments),
                                                },
                                            }
                                        ],
                                    },
                                    "finish_reason": None,
                                }
                            ],
                        },
                        {
                            "id": rid,
                            "object": "chat.completion.chunk",
                            "model": "stub-local",
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                        },
                        {
                            "id": rid,
                            "object": "chat.completion.chunk",
                            "model": "stub-local",
                            "choices": [],
                            "usage": {
                                "prompt_tokens": 14,
                                "completion_tokens": 8,
                                "total_tokens": 22,
                            },
                        },
                    ]
                )
            )
            self.wfile.flush()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


def _models_json(port: int) -> str:
    return json.dumps(
        {
            "providers": {
                "localstub": {
                    "baseUrl": f"http://127.0.0.1:{port}/v1",
                    "api": "openai-completions",
                    "apiKey": "$LOCAL_API_KEY",
                    "models": [
                        {
                            "id": "stub-local",
                            "name": "Stub Local",
                            "reasoning": False,
                            "input": ["text"],
                            "contextWindow": 32768,
                            "maxTokens": 1024,
                        }
                    ],
                }
            }
        }
    )


def _path_env() -> str:
    extra = [Path(PI_EXECUTABLE).parent] if PI_EXECUTABLE else []
    return ":".join([str(p) for p in (*extra, Path(sys.executable).parent)] + ["/usr/bin", "/bin"])


def _minimal_env(home: Path, tmp: Path) -> dict[str, str]:
    return {
        "PATH": _path_env(),
        "HOME": str(home),
        "TMPDIR": str(tmp),
        "TERM": "xterm-256color",
        "LANG": "en_US.UTF-8",
        "LOCAL_API_KEY": "runtime-stub-key",
    }


def _make_source_repo(root: Path) -> str:
    root.mkdir(parents=True)
    (root / "AGENTS.md").write_text("FROZEN_START_RULE\n")
    (root / "boats.py").write_text(
        "def book(bookings, boat, start):\n    return [*bookings, (boat, start)]\n"
    )
    env = {
        "PATH": _path_env(),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.com",
        "GIT_COMMITTER_NAME": "Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.com",
    }
    subprocess.run(
        ["git", "init", "-q", "-b", "main"], cwd=root, env=env, check=True, stdin=subprocess.DEVNULL
    )
    subprocess.run(["git", "add", "."], cwd=root, env=env, check=True, stdin=subprocess.DEVNULL)
    subprocess.run(
        ["git", "commit", "-q", "-m", "start"],
        cwd=root,
        env=env,
        check=True,
        stdin=subprocess.DEVNULL,
    )
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()


def _cli(env: dict[str, str], *args: str) -> dict[str, Any]:
    dryheave = str(Path(sys.executable).parent / "dryheave")
    result = subprocess.run(
        [dryheave, *args],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, (
        f"CLI failed ({args}):\nstdout={result.stdout}\nstderr={result.stderr}"
    )
    return json.loads(result.stdout)


@pytest.mark.integration
def test_pi_full_driver_turn_isolation_error_and_length(tmp_path: Path, short_runtime: Path):
    if PI_EXECUTABLE is None:
        pytest.skip("pi binary not found on PATH")
    state = _StubState()
    base = tmp_path
    with _stub_server(state) as port:
        home = base / "home"
        user_pi = home / ".pi" / "agent"
        (user_pi / "skills" / "leak").mkdir(parents=True)
        (user_pi / "AGENTS.md").write_text("CANARY_USER_HOME_PI\n")
        (user_pi / "skills" / "leak" / "SKILL.md").write_text(
            "---\nname: leak\n---\nCANARY_SKILL_LEAK\n"
        )

        src = base / "src"
        src.mkdir()
        (src / "models.json").write_text(_models_json(port))
        (src / "settings.json").write_text(
            json.dumps({"cacheWarming": "off", "retry": {"enabled": False}})
        )

        store = ObjectStore(base / "store")
        profile_id = capture_profile(
            store,
            CaptureSpec(
                recipe=NativeRecipe(
                    agent=AgentKind.PI,
                    executable=PI_EXECUTABLE,
                    model="localstub/stub-local",
                    pi_discovery="selected-1.12.0",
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
                        path="settings.json",
                        kind="config",
                        layer="global",
                        target_root="config",
                        target="settings.json",
                    ),
                ),
            ),
        )

        for label, mode, expected_state in (
            ("ok", "normal", "completed"),
            ("err", "error", "error"),
            ("len", "length", "cancelled"),
        ):
            state.reset(mode)
            parent = base / f"p-{label}"
            repo = parent / "repo"
            repo.mkdir(parents=True)
            (parent / "AGENTS.md").write_text("CANARY_NEWER_PARENT_AGENTS\n")
            (repo / "AGENTS.md").write_text("FROZEN_START_RULE\n")
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True, stdin=subprocess.DEVNULL)
            dest = base / f"d-{label}"
            rt = short_runtime / label
            plan = materialize_profile(store, profile_id, dest, repo)
            env = launch_environment(plan, _minimal_env(home, base))
            limits = DriverLimits.for_duration(30)
            artifacts = ArtifactWriter(base / f"a-{label}", limits.max_artifact_bytes)
            terminal = TuiTestTerminal(rt, limits=limits)
            source = NativeLogSource(
                native_log_root(Path(plan.config_roots["config"]), AgentKind.PI),
                AgentKind.PI,
                artifacts,
                limits=limits,
            )
            session = DriverSession(terminal, source, artifacts, agent=AgentKind.PI, limits=limits)
            with session:
                started = session.start(plan, env)
                assert started.state == "ready", started
                sub = session.prepare("Say hi")
                obs = session.deliver(sub)
                assert obs.state == expected_state, obs
            assert session.cleanup is not None and session.cleanup.terminal_closed
            assert session.cleanup.known_writers_stopped
            assert state.requests, f"no request sent for {label}"
            assert state.requests[0]["auth"] == "Bearer runtime-stub-key"
            payload = json.dumps(state.requests[0]["body"])
            assert "CANARY_USER_HOME_PI" not in payload
            assert "CANARY_SKILL_LEAK" not in payload
            assert "CANARY_NEWER_PARENT_AGENTS" not in payload
            assert "FROZEN_START_RULE" in payload
            if mode == "normal":
                snap = session.usage_snapshot()
                assert len(snap.records) == 1
                assert snap.records[0].usage is not None
                assert snap.records[0].usage.uncached_input == 7
                assert snap.records[0].usage.cache_read == 5
                assert snap.records[0].usage.output == 4


@pytest.mark.integration
def test_pi_trust_prompt_stops_as_approval(tmp_path: Path, short_runtime: Path):
    if PI_EXECUTABLE is None:
        pytest.skip("pi binary not found on PATH")
    base = tmp_path
    home = base / "home"
    repo = base / "repo"
    dest = base / "dest"
    rt = short_runtime
    (repo / ".pi").mkdir(parents=True)
    (repo / ".pi" / "settings.json").write_text("{}")
    home.mkdir()
    (dest / "config" / "sessions").mkdir(parents=True)
    (dest / "config" / "settings.json").write_text('{"defaultProjectTrust":"ask"}')
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, stdin=subprocess.DEVNULL)

    plan = LaunchPlan(
        profile_id="a" * 64,
        agent=AgentKind.PI,
        argv=(
            PI_EXECUTABLE,
            "--agent-dir",
            str(dest / "config"),
            "--session-dir",
            str(dest / "config" / "sessions"),
            "--offline",
            "--no-extensions",
            "--no-skills",
            "--no-context-files",
            "--tui-mode",
            "regular",
        ),
        cwd=str(repo),
        executable=ExecutableResolution(
            requested=PI_EXECUTABLE, resolved=PI_EXECUTABLE, expected_version=None
        ),
        config_roots={"config": str(dest / "config"), "runtime": str(dest)},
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
    limits = DriverLimits.for_duration(20)
    artifacts = ArtifactWriter(base / "art", limits.max_artifact_bytes)
    terminal = TuiTestTerminal(rt, limits=limits)
    source = NativeLogSource(dest / "config" / "sessions", AgentKind.PI, artifacts, limits=limits)
    session = DriverSession(terminal, source, artifacts, agent=AgentKind.PI, limits=limits)
    with session:
        obs = session.start(
            plan,
            _minimal_env(home, base)
            | {"PI_CODING_AGENT_DIR": str(dest / "config"), "PI_OFFLINE": "1"},
        )
    assert obs.state == "approval", obs


def _prepare_boats_case(
    cli_env: dict[str, str],
    base: Path,
    store_dir: Path,
    source_repo: Path,
    start_sha: str,
) -> str:
    verifier = base / "check_boats.py"
    verifier.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "ns = {}\n"
        "exec(Path('boats.py').read_text(), ns)\n"
        "if 'cancel' not in ns:\n"
        "    print('FAIL_CANCEL'); sys.exit(1)\n"
        "got = ns['cancel']([('a', 1), ('b', 2)], 'a', 1)\n"
        "if got != [('b', 2)]:\n"
        "    print('FAIL_CANCEL'); sys.exit(1)\n"
        "print('PASS_CANCEL')\n"
    )
    prompt = "Add cancel(bookings, boat, start) to boats.py."
    log_file = base / "seed.jsonl"
    log_file.write_text(
        "\n".join(
            json.dumps(line)
            for line in (
                {
                    "type": "session",
                    "version": 3,
                    "id": "seed-boats",
                    "cwd": str(source_repo),
                },
                {
                    "type": "message",
                    "id": "u1",
                    "message": {
                        "role": "user",
                        "content": [{"type": "text", "text": prompt}],
                    },
                },
                {
                    "type": "message",
                    "id": "a1",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Added cancel()."}],
                        "stopReason": "stop",
                    },
                },
            )
        )
        + "\n"
    )
    session_id = _cli(
        cli_env,
        "--store",
        str(store_dir),
        "--json",
        "logs",
        "find",
        "--file",
        str(log_file),
        "--agent",
        "pi",
    )["data"]["id"]
    voice_file = base / "voice.json"
    voice_file.write_text(
        json.dumps(
            {
                "name": "concise",
                "instructions": "Give concise factual replies.",
                "disclosure_policy": "Share what the user knows only when asked.",
                "unknown_answer_policy": "Say when what was asked is not something the user knows.",
                "reviewed_agent_safe": True,
                "safety_review": "Synthetic fixture text only.",
            }
        )
    )
    _cli(
        cli_env,
        "--store",
        str(store_dir),
        "--json",
        "voice",
        "save",
        str(voice_file),
        "--no-workspace",
    )
    case_dir = base / "boats-case"
    _cli(
        cli_env,
        "--store",
        str(store_dir),
        "--json",
        "case",
        "draft",
        session_id,
        "--repo",
        str(source_repo),
        "--commit",
        start_sha,
        "--out",
        str(case_dir),
        "--voice",
        "concise",
    )
    with (case_dir / "case.toml").open("a") as fh:
        fh.write(
            "\n[[phase]]\n"
            'name = "cancel"\n\n'
            "  [[phase.criterion]]\n"
            '  id = "cancel-works"\n'
            "  must = true\n"
            '  user_knows = "cancel removes the matching (boat, start) booking."\n'
            "  verifier = { "
            'script = "graders/check_boats.py", '
            f'run = [{json.dumps(sys.executable)}, "{{script}}"], '
            "timeout_seconds = 30, "
            'pass_marker = "PASS_CANCEL", '
            'fail_marker = "FAIL_CANCEL" }\n'
        )
    source_json = json.loads((case_dir / "source.json").read_text())
    source_json["written_by_hand"] = ["cancel-works"]
    (case_dir / "source.json").write_text(json.dumps(source_json))
    (case_dir / "graders").mkdir()
    (case_dir / "graders" / "check_boats.py").write_text(verifier.read_text())
    (source_repo / "boats.py").write_text(
        "def book(bookings, boat, start):\n    return [*bookings, (boat, start)]\n\n"
        "def cancel(bookings, boat, start):\n    return [b for b in bookings if not (b[0] == boat and b[1] == start)]\n"
    )
    (case_dir / "solution.patch").write_text(
        subprocess.check_output(["git", "diff"], cwd=source_repo, text=True)
    )
    (source_repo / "boats.py").write_text(
        "def book(bookings, boat, start):\n    return [*bookings, (boat, start)]\n"
    )
    _cli(cli_env, "--store", str(store_dir), "--json", "case", "check", str(case_dir))
    rg = _cli(cli_env, "--store", str(store_dir), "--json", "case", "red-green", str(case_dir))[
        "data"
    ]
    assert rg["red_green"]["status"] == "passed", rg
    return _cli(cli_env, "--store", str(store_dir), "--json", "case", "freeze", str(case_dir))[
        "data"
    ]["id"]


@pytest.mark.integration
def test_pi_end_to_end_cli_bench_grade_report_and_transcript(tmp_path: Path, short_runtime: Path):
    if PI_EXECUTABLE is None:
        pytest.skip("pi binary not found on PATH")
    state = _StubState()
    base = tmp_path
    with _stub_server(state) as port:
        home = base / "home"
        home.mkdir()
        store_dir = base / "store"
        rt_root = short_runtime
        rt_root.mkdir(parents=True, exist_ok=True)
        source_repo = base / "boats-src"
        start_sha = _make_source_repo(source_repo)
        models = base / "models.json"
        models.write_text(_models_json(port))
        settings = base / "settings.json"
        settings.write_text(json.dumps({"cacheWarming": "off", "retry": {"enabled": False}}))

        cli_env = _minimal_env(home, base)
        _cli(
            cli_env,
            "--store",
            str(store_dir),
            "--json",
            "advanced",
            "profile",
            "create",
            "pi-local",
            "--agent",
            "pi",
            "--executable",
            PI_EXECUTABLE,
            "--model",
            "localstub/stub-local",
            "--models",
            str(models),
            "--config",
            str(settings),
            "--environment",
            "LOCAL_API_KEY",
        )
        case_id = _prepare_boats_case(cli_env, base, store_dir, source_repo, start_sha)

        spec_path = base / "bench-spec.json"
        spec_path.write_text(
            json.dumps(
                {
                    "name": "boats-pi",
                    "cases": [case_id],
                    "variants": [{"name": "pi-local", "profile": "pi-local"}],
                    "repetitions": 1,
                    "seed": 1,
                    "simulated_user": {
                        "kind": "scripted",
                        "script": [
                            {
                                "assistant": "Added cancel().",
                                "decision": {"action": "stop", "reason": "done"},
                            }
                        ],
                    },
                }
            )
        )
        bench = _cli(
            cli_env,
            "--store",
            str(store_dir),
            "--json",
            "advanced",
            "bench-spec",
            "create",
            str(spec_path),
            "--name",
            "boats-pi",
        )["data"]

        state.reset("boats")
        run = _cli(
            cli_env,
            "--store",
            str(store_dir),
            "--json",
            "advanced",
            "run",
            bench["id"],
            "--mode",
            "native",
            "--runtime-root",
            str(rt_root),
            "--max-done-checks",
            "0",
            "--grade",
        )["data"]
        report = _cli(cli_env, "--store", str(store_dir), "--json", "report", run["run_id"])["data"]
        attempt = report["attempts"][0]
        assert attempt["result"]["outcome"] == "pass", attempt
        assert report["groups"][0]["durations"]["count"] == 1
        assert report["groups"][0]["unknown_cost_records"] >= 1
        agent_role = next(r for r in attempt["roles"] if r["role"] == "agent")
        assert agent_role["known_tokens"]["uncached_input"] == 29
        assert agent_role["known_tokens"]["cache_read"] == 5
        assert agent_role["known_tokens"]["output"] == 14
        assert agent_role["known_cost"] is None
        transcript = _cli(
            cli_env, "--store", str(store_dir), "--json", "transcript", run["run_id"]
        )["data"]
        assert transcript["attempts"][0]["conversation"]
