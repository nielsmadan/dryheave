from pathlib import Path

import pytest

from dryheave.doctor import agent_status, credential_problem, runtime_doctor
from dryheave.errors import InputError
from dryheave.models import AgentKind
from dryheave.processes import CommandResult
from dryheave.tui_test_release import TUI_TEST_ACTION, TUI_TEST_TESTED_COMMAND


def test_doctor_probes_only_transport_and_reports_missing_agent_and_runtime_root(
    monkeypatch, tmp_path
):
    calls = []
    monkeypatch.setattr("dryheave.doctor.platform.system", lambda: "Darwin")
    monkeypatch.setattr(
        "dryheave.doctor.shutil.which", lambda name: None if name == "codex" else "/tools/" + name
    )

    def execute(command, root):
        calls.append((command, root))
        return CommandResult(command.argv, 0, b"tui-test 0.1.1\n", b"", "exited")

    monkeypatch.setattr("dryheave.doctor.run_command", execute)
    result = runtime_doctor(
        "tui-test", environment={}, agent="codex", runtime_root=tmp_path / ("a" * 80)
    )
    assert result["ready"] is False
    checks = {check["tool"]: check for check in result["checks"]}
    assert checks["tui-test"]["status"] == "matched"
    assert checks["codex"]["status"] == "missing"
    assert checks["runtime-root"]["status"] == "too-long"
    assert len(calls) == 1
    assert calls[0][0].argv == ("/tools/tui-test", "--version")
    assert (calls[0][0].timeout_seconds, calls[0][0].max_output_bytes) == (5, 4096)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "outcome,exit_code,text",
    [
        ("exited", 0, b"tui-test 9"),
        ("timeout", -9, b""),
        ("output_limit", -9, b"overflow"),
        ("exited", 1, b"tui-test 0.1.1"),
        ("exited", 0, b"tui-test 0.1.0-beta.3"),
        ("exited", 0, b"tui-test 0.2.0"),
    ],
)
def test_unusable_transport_versions_are_actionable(monkeypatch, outcome, exit_code, text):
    monkeypatch.setattr("dryheave.doctor.shutil.which", lambda name: "/tools/" + name)
    monkeypatch.setattr(
        "dryheave.doctor.run_command",
        lambda command, _root: CommandResult(command.argv, exit_code, text, b"", outcome),
    )
    result = runtime_doctor("tui-test", environment={})
    check = result["checks"][-1]
    assert result["ready"] is False
    assert check["status"] == "mismatch"
    assert check["exit_code"] == exit_code
    assert check["supported_versions"] == ">=0.1.0,<0.2.0"
    assert check["action"] == TUI_TEST_ACTION


def test_all_tools_missing_and_unsupported_platform_need_no_probes(monkeypatch):
    monkeypatch.setattr("dryheave.doctor.shutil.which", lambda _name: None)
    monkeypatch.setattr("dryheave.doctor.platform.system", lambda: "Windows")
    result = runtime_doctor("missing-tui", environment={}, agent="claude")
    assert result["ready"] is False
    assert [check["status"] for check in result["checks"]] == [
        "available",
        "unsupported",
        "missing",
        "missing",
        "missing",
    ]
    assert result["checks"][3]["action"] == TUI_TEST_ACTION
    assert result["tui_test_install_command"] == TUI_TEST_TESTED_COMMAND


def test_available_tools_and_short_runtime_are_reported_without_agent_launch(monkeypatch):
    monkeypatch.setattr("dryheave.doctor.platform.system", lambda: "Linux")
    monkeypatch.setattr("dryheave.doctor.shutil.which", lambda name: "/tools/" + name)
    monkeypatch.setattr(
        "dryheave.doctor.run_command",
        lambda command, _root: CommandResult(command.argv, 0, b"tui-test 0.1.0", b"", "exited"),
    )
    result = runtime_doctor("tui-test", environment={}, agent="claude", runtime_root=Path("/rt"))
    assert result["ready"] is True
    assert result["checks"][-1]["attempt_path_bytes"] == 14
    assert result["checks"][-2]["version"] is None


def test_transport_execution_error_becomes_a_diagnostic(monkeypatch):
    monkeypatch.setattr("dryheave.doctor.shutil.which", lambda name: "/tools/" + name)

    def fail(_command, _root):
        raise OSError("Executable disappeared")

    monkeypatch.setattr("dryheave.doctor.run_command", fail)
    result = runtime_doctor("tui-test", environment={})
    assert result["checks"][-1]["status"] == "error"
    assert result["checks"][-1]["action"] == "Executable disappeared"


def test_doctor_reports_both_agents_installed_with_visible_credentials(monkeypatch, tmp_path):
    (tmp_path / "auth.json").write_text("")
    monkeypatch.setattr("dryheave.doctor.shutil.which", lambda name: "/tools/" + name)
    environment = {"CLAUDE_CODE_OAUTH_TOKEN": "reference-only", "CODEX_HOME": str(tmp_path)}
    assert [agent_status(agent, environment) for agent in (AgentKind.CLAUDE, AgentKind.CODEX)] == [
        {
            "agent": agent,
            "installed": True,
            "path": f"/tools/{agent}",
            "credential": "visible",
            "action": "No action needed.",
        }
        for agent in ("claude", "codex")
    ]


def test_doctor_says_when_an_agent_is_missing_or_its_credential_is_not_visible(
    monkeypatch, tmp_path
):
    monkeypatch.setattr("dryheave.doctor.shutil.which", lambda _name: None)
    monkeypatch.setattr(
        "dryheave.doctor.run_command",
        lambda command, _root: CommandResult(command.argv, 0, b"tui-test 0.1.1", b"", "exited"),
    )
    agents = runtime_doctor("tui-test", environment={"CODEX_HOME": str(tmp_path)})["agents"]
    assert [(item["installed"], item["credential"]) for item in agents] == [
        (False, "not-visible"),
        (False, "not-visible"),
    ]
    assert agents[0]["action"] == (
        "Install claude or add it to PATH. CLAUDE_CODE_OAUTH_TOKEN is not set (credential not "
        "visible to this process); launch dryheave from a shell where your Claude credential "
        "is injected."
    )
    assert agents[1]["action"] == (
        "Install codex or add it to PATH. Credential not visible to this process: Codex auth "
        f"file {tmp_path / 'auth.json'} does not exist; log in with Codex or set "
        "CODEX_AUTH_FILE to the auth.json path Codex variants should use."
    )


def test_credentials_are_checked_only_for_claude_and_codex():
    with pytest.raises(InputError, match="No credential check for pi"):
        credential_problem(AgentKind.PI, {})
