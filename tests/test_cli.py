import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from dryheave.cli import CommandRegistry, build_parser, main
from dryheave.constants import VERSION
from dryheave.storage import ObjectStore


def _listed_commands(text: str) -> list[str]:
    return re.findall(r"^    (\S+)", text, flags=re.MULTILINE)


def test_help_and_version(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 0
    text = capsys.readouterr().out
    assert _listed_commands(text) == ["init", "update", "doctor", "bench", "view", "clean"]
    assert "dryheave help agents" in text
    assert "dryheave advanced --help" in text
    with pytest.raises(SystemExit) as caught:
        main(["--version"])
    assert caught.value.code == 0
    assert capsys.readouterr().out == f"dryheave {VERSION}\n"


def test_advanced_help_lists_the_debugging_and_recovery_group(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as caught:
        main(["advanced", "--help"])
    assert caught.value.code == 0
    assert _listed_commands(capsys.readouterr().out) == [
        "skills",
        "example",
        "store",
        "profile",
        "bench-spec",
        "run",
        "capture",
    ]


def test_help_without_a_topic_lists_the_agent_run_commands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["help", "--store", str(tmp_path / "store"), "--json"]) == 0
    without = json.loads(capsys.readouterr().out)
    assert main(["help", "agents", "--store", str(tmp_path / "store"), "--json"]) == 0
    assert without == json.loads(capsys.readouterr().out)


def test_help_agents_groups_agent_run_commands_by_skill_with_scenarios(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["help", "agents", "--store", str(tmp_path / "store"), "--json"]) == 0
    groups = json.loads(capsys.readouterr().out)["data"]["skills"]
    assert {group["skill"]: [c["command"] for c in group["commands"]] for group in groups} == {
        "create-voice": [
            "logs find",
            "logs pick",
            "logs show",
            "logs read",
            "logs triage",
            "voice draft",
            "voice save",
            "voice show",
            "voice delete",
        ],
        "create-case": [
            "logs find",
            "logs pick",
            "logs show",
            "logs read",
            "logs find-commits",
            "logs for-commit",
            "case suggest",
            "case suggestion",
            "case draft",
            "case check",
            "case red-green",
            "case freeze",
            "case show",
        ],
        "run-baseline": ["case show", "baseline", "grade", "transcript", "replay"],
        "create-bench": ["bench create", "bench run", "case show"],
        "run-bench": ["bench run", "grade"],
        "explain-results": [
            "grade",
            "report",
            "compare",
            "cheat-review",
            "export",
            "import",
            "transcript",
        ],
    }
    assert all(
        command["scenario"] and command["help"] for group in groups for command in group["commands"]
    )
    assert main(["help", "agents", "--store", str(tmp_path / "store")]) == 0
    text = capsys.readouterr().out
    assert "\nrun-bench:\n  dryheave bench run\n" in text
    assert "  dryheave case red-green\n" in text
    assert "When: A bench run stopped before grading" in text
    assert not (tmp_path / "store").exists()


def test_help_agents_needs_no_readable_workspace_or_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    older = tmp_path / "older-store"
    (older / "objects" / "entry").mkdir(parents=True)
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "dryheave.toml").write_text("not = [valid", encoding="utf-8")
    for directory, refusal in (
        (tmp_path, "made by an older Dryheave"),
        (broken, "Invalid workspace"),
    ):
        monkeypatch.chdir(directory)
        assert main(["--store", str(older), "advanced", "store", "path", "--json"]) == 2
        assert refusal in json.loads(capsys.readouterr().err)["error"]["message"]
        assert main(["--store", str(older), "help", "agents", "--json"]) == 0
        skills = json.loads(capsys.readouterr().out)["data"]["skills"]
        assert [group["skill"] for group in skills] == [
            "create-voice",
            "create-case",
            "run-baseline",
            "create-bench",
            "run-bench",
            "explain-results",
        ]
        assert main(["help", "agents"]) == 0
        assert capsys.readouterr().out.startswith("Agent-run commands, grouped by the skill")


def test_case_subcommands_carry_their_own_help_in_the_group_listing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as caught:
        main(["case", "--help"])
    assert caught.value.code == 0
    assert _listed_commands(capsys.readouterr().out) == [
        "suggest",
        "suggestion",
        "draft",
        "check",
        "red-green",
        "freeze",
        "show",
    ]


def test_bench_help_lists_create_and_run(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        main(["bench", "--help"])
    assert caught.value.code == 0
    assert _listed_commands(capsys.readouterr().out) == ["create", "run"]


def test_every_agent_run_command_names_a_skill_and_a_scenario() -> None:
    registries: list[CommandRegistry] = []
    build_parser((registries.append,))
    agent_run = [entry for entry in registries[0].entries() if "agent" in entry.audiences]
    assert {entry.name for entry in agent_run} >= {
        "bench create",
        "bench run",
        "grade",
        "case freeze",
        "transcript",
    }
    assert [entry.audiences for entry in agent_run if entry.name.startswith("bench ")] == [
        ("agent",),
        ("user", "agent"),
    ]
    assert all(entry.skills and entry.scenario for entry in agent_run)


@pytest.mark.parametrize("command", ["persona", "experiment", "store", "run", "collect", "problem"])
def test_removed_and_moved_commands_are_unknown_at_the_top_level(
    capsys: pytest.CaptureFixture[str], command: str
) -> None:
    assert main([command, "--json"]) == 2
    assert "invalid choice" in json.loads(capsys.readouterr().err)["error"]["message"]


@pytest.mark.parametrize("placement", ["before", "after", "middle", "equals"])
def test_global_options_are_consistent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], placement: str
) -> None:
    root = tmp_path / "store"
    if placement == "before":
        args = ["--store", str(root), "--json", "advanced", "store", "path"]
    elif placement == "after":
        args = ["advanced", "store", "path", "--json", "--store", str(root)]
    elif placement == "middle":
        args = ["advanced", "store", "--store", str(root), "path", "--json"]
    else:
        args = ["advanced", "store", "path", f"--store={root}", "--json"]
    assert main(args) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"ok": True, "data": {"path": str(root)}}
    assert captured.err == ""
    assert not root.exists()


@pytest.mark.parametrize(
    "arguments,code",
    [
        (["unknown"], "invalid_input"),
        (["advanced", "store", "verify", "missing"], "not_found"),
        (["--store"], "invalid_input"),
        (["--store", "--json", "advanced", "store", "path"], "invalid_input"),
        (["advanced", "store", "--bad"], "invalid_input"),
    ],
)
def test_errors_are_structured_on_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], arguments: list[str], code: str
) -> None:
    assert main(["--store", str(tmp_path), *arguments, "--json"]) != 0
    captured = capsys.readouterr()
    assert captured.out == ""
    error = json.loads(captured.err)
    assert error["ok"] is False
    assert error["error"]["code"] == code
    assert error["error"]["message"]


def test_human_output_and_error_are_readable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["advanced", "store", "path", "--store", str(tmp_path)]) == 0
    assert capsys.readouterr().out == f"{tmp_path}\n"
    assert main(["advanced", "store", "alias", "list", "--store", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out) == {"aliases": {}}
    assert main(["nonsense"]) == 2
    assert capsys.readouterr().err.startswith("dryheave: ")


def test_domain_commands_register_without_importing_cli_in_services(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def handle(args: argparse.Namespace, store: ObjectStore) -> dict[str, str]:
        return {"title": args.title, "store": str(store.root)}

    def register(registry: CommandRegistry) -> None:
        command = registry.add(
            "extension", help_text="Registered by a domain CLI module.", audiences=("user",)
        )
        command.add_argument("title")
        registry.handler(command, handle)

    assert (
        main(["extension", "Task", "--store", str(tmp_path), "--json"], registrars=(register,)) == 0
    )
    assert json.loads(capsys.readouterr().out)["data"] == {"title": "Task", "store": str(tmp_path)}


@pytest.mark.integration
def test_installed_module_entrypoint(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "dryheave",
            "advanced",
            "store",
            "path",
            "--store",
            str(tmp_path),
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    assert json.loads(result.stdout) == {"ok": True, "data": {"path": str(tmp_path)}}
