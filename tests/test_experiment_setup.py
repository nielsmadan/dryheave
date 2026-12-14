import json
import sys
import threading
import time

import pytest

from dryheave.cli import main
from dryheave.drivers.artifacts import ArtifactWriter
from dryheave.experiments import load_experiment
from dryheave.models import ObjectKind
from dryheave.role_calls import CallContext, invoke_role
from dryheave.role_models import RoleRecipe
from test_claude_role import fake_executable
from test_role_calls import request_for


def test_claude_setup_freezes_explicit_configuration_without_launch(store, benchmark, capsys):
    assert (
        main(
            [
                "--store",
                str(store.root),
                "--json",
                "experiment",
                "setup",
                "comparison",
                "--case",
                "task",
                "--profile",
                "base=agent",
                "--simulated-user",
                "claude",
                "--simulated-user-model",
                "claude-sonnet-4-6",
                "--simulated-user-effort",
                "low",
                "--design-approval",
            ]
        )
        == 0
    )
    response = json.loads(capsys.readouterr().out)["data"]
    frozen = load_experiment(store, "comparison")
    recipe = store.load(frozen.simulated_user_id, RoleRecipe, kind=ObjectKind.SIMULATED_USER)
    assert (recipe.kind, recipe.version, recipe.model, recipe.effort) == (
        "claude",
        None,
        "claude-sonnet-4-6",
        "low",
    )
    assert recipe.runtime.discovery == "claude-tool-free-2.1.278"
    assert recipe.conversation_policy == "design-approval"
    assert recipe.command.argv == ("claude",)
    assert recipe.command.environment[0].name == "CLAUDE_CODE_OAUTH_TOKEN"
    assert (recipe.budget.max_calls, recipe.budget.call_seconds, recipe.budget.total_seconds) == (
        3,
        30,
        90,
    )
    assert response["id"] == store.resolve("comparison")
    assert "run comparison --follow-ups --grade" in response["next"]


@pytest.mark.parametrize(
    "simulated_user,flags",
    [
        ("none", ["--simulated-user-model", "claude-sonnet-4-6"]),
        ("none", ["--simulated-user-max-calls", "0"]),
        ("claude", []),
        (
            "claude",
            [
                "--simulated-user-model",
                "claude-haiku-4-5-20251001",
                "--simulated-user-effort",
                "low",
            ],
        ),
        (
            "claude",
            [
                "--simulated-user-model",
                "claude-sonnet-4-6",
                "--simulated-user-sandbox",
                "read-only",
            ],
        ),
        (
            "claude",
            [
                "--simulated-user-model",
                "claude-sonnet-4-6",
                "--simulated-user-environment",
                "ANTHROPIC_API_KEY",
            ],
        ),
        ("codex", ["--simulated-user-call-seconds", "0"]),
        ("codex", ["--simulated-user-auth-file-env", "OPAQUE"]),
    ],
)
def test_setup_rejects_inappropriate_or_unbounded_options(
    store, benchmark, capsys, simulated_user, flags
):
    assert (
        main(
            [
                "--store",
                str(store.root),
                "--json",
                "experiment",
                "setup",
                "invalid",
                "--case",
                "task",
                "--profile",
                "base=agent",
                "--simulated-user",
                simulated_user,
                *flags,
            ]
        )
        == 2
    )
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "invalid_input"


@pytest.mark.parametrize("simulated_user", ["none", "codex"])
def test_legacy_agent_setup_and_explicit_no_reply_policy(store, benchmark, capsys, simulated_user):
    assert (
        main(
            [
                "--store",
                str(store.root),
                "--json",
                "experiment",
                "setup",
                "comparison",
                "--case",
                "task",
                "--profile",
                "base=agent",
                "--simulated-user",
                simulated_user,
            ]
        )
        == 0
    )
    recipe = json.loads(capsys.readouterr().out)["data"]["simulated_user"]
    assert recipe["kind"] == ("scripted" if simulated_user == "none" else "codex")
    if simulated_user == "none":
        assert recipe["budget"]["max_calls"] == 0
    else:
        assert recipe["runtime"]["discovery"] == "codex-clean-0.154.0"
        assert recipe["command"]["argv"] == ["codex"]


@pytest.mark.integration
@pytest.mark.parametrize(
    "agent_selection",
    [
        ("claude", "./tools/claude"),
        ("claude", "tools/claude"),
        ("claude", "claude"),
        ("codex", "./tools/codex"),
        ("codex", "tools/codex"),
        ("codex", "codex"),
    ],
)
def test_setup_resolves_explicit_simulated_user_paths_before_owned_runtime_launch(
    store, benchmark, tmp_path, capsys, monkeypatch, agent_selection
):
    agent, selection = agent_selection
    tools = tmp_path / "tools"
    tools.mkdir()
    executable = tools / agent
    if agent == "claude":
        fake_executable(tools).rename(executable)
    else:
        executable.write_text(
            f"#!{sys.executable}\n"
            "import json,pathlib,sys\n"
            "if sys.argv[-1]=='--version':\n    print('codex-cli 0.154.0')\n    raise SystemExit(0)\n"
            "assert pathlib.Path.cwd().name == 'work'\n"
            "json.load(sys.stdin)\n"
            "pathlib.Path(sys.argv[sys.argv.index('--output-last-message')+1]).write_text(json.dumps({'action':'stop','text':'','criterion_ids':[],'reason':'Synthetic fixture'}))\n"
        )
        executable.chmod(0o700)
    monkeypatch.chdir(tmp_path)
    selected = selection
    assert (
        main(
            [
                "--store",
                str(store.root),
                "--json",
                "experiment",
                "setup",
                "relative",
                "--case",
                "task",
                "--profile",
                "base=agent",
                "--simulated-user",
                agent,
                "--simulated-user-model",
                "claude-haiku-4-5-20251001" if agent == "claude" else "synthetic-model",
                "--simulated-user-executable",
                selected,
            ]
        )
        == 0
    )
    capsys.readouterr()
    frozen = load_experiment(store, "relative")
    recipe = store.load(frozen.simulated_user_id, RoleRecipe, kind=ObjectKind.SIMULATED_USER)
    assert recipe.command.argv == (str(executable) if "/" in selected else agent,)
    context = CallContext(
        call_id="relative-call",
        index=0,
        deadline=time.monotonic() + 5,
        cancelled=threading.Event(),
        inherited={"PATH": str(tools), "CLAUDE_CODE_OAUTH_TOKEN": "synthetic-offline-value"},
        on_identities=lambda _identities: None,
        runtime_root=tmp_path / "separate-runtime/call",
    )
    writer = ArtifactWriter(tmp_path / "evidence", 1000000)
    call = invoke_role(recipe, request_for(store), writer, context)
    assert call.status == "completed"
    assert call.cleanup.known_writers_stopped
    version = json.loads(next(writer.root.glob("*-version.json")).read_bytes())
    assert version["stdout"].strip() == (
        "2.1.278 (Claude Code)" if agent == "claude" else "codex-cli 0.154.0"
    )
