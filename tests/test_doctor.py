from pathlib import Path

import pytest

from dryheave.cli import main
from dryheave.doctor import agent_status, credential_problem, runtime_doctor
from dryheave.errors import InputError
from dryheave.models import AgentKind


def packaged(monkeypatch, version):
    monkeypatch.setattr("dryheave.doctor.packaged_tui_test_version", lambda: version)


def test_doctor_reports_the_packaged_tui_test_a_missing_agent_and_a_long_runtime_root(
    monkeypatch, tmp_path
):
    packaged(monkeypatch, "0.1.2")
    monkeypatch.setattr("dryheave.doctor.platform.system", lambda: "Darwin")
    monkeypatch.setattr(
        "dryheave.doctor.shutil.which", lambda name: None if name == "codex" else "/tools/" + name
    )
    result = runtime_doctor(environment={}, agent="codex", runtime_root=tmp_path / ("a" * 80))
    assert result["ready"] is False
    checks = {check["tool"]: check for check in result["checks"]}
    assert checks["tui-test"] == {
        "tool": "tui-test",
        "status": "matched",
        "supported_versions": ">=0.1.0,<0.2.0",
        "observed_version": "0.1.2",
        "action": "No action needed.",
    }
    assert checks["codex"]["status"] == "missing"
    assert checks["runtime-root"]["status"] == "too-long"
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("version", "status"),
    [(None, "missing"), ("0.2.0", "mismatch"), ("0.1.3.dev26", "mismatch")],
)
def test_an_unusable_tui_test_package_is_actionable(monkeypatch, version, status):
    packaged(monkeypatch, version)
    result = runtime_doctor(environment={})
    check = result["checks"][-1]
    assert (result["ready"], check["status"], check["observed_version"]) == (False, status, version)
    assert check["action"] == "Reinstall dryheave with its tui-test dependency."


def test_doctor_says_that_a_given_tui_test_is_unused(capsys):
    assert main(["doctor", "--tui-test", "/opt/old"]) == 0
    assert "--tui-test is no longer used" in capsys.readouterr().err


def test_missing_tools_and_an_unsupported_platform_are_reported(monkeypatch):
    monkeypatch.setattr("dryheave.doctor.shutil.which", lambda _name: None)
    monkeypatch.setattr("dryheave.doctor.platform.system", lambda: "Windows")
    result = runtime_doctor(environment={}, agent="claude")
    assert result["ready"] is False
    assert [check["status"] for check in result["checks"]] == [
        "available",
        "unsupported",
        "missing",
        "matched",
        "missing",
    ]


def test_available_tools_and_short_runtime_are_reported_without_agent_launch(monkeypatch):
    monkeypatch.setattr("dryheave.doctor.platform.system", lambda: "Linux")
    monkeypatch.setattr("dryheave.doctor.shutil.which", lambda name: "/tools/" + name)
    result = runtime_doctor(environment={}, agent="claude", runtime_root=Path("/rt"))
    assert result["ready"] is True
    assert result["checks"][-1]["attempt_path_bytes"] == 14
    assert result["checks"][-2]["version"] is None


def test_doctor_reports_both_agents_installed_with_visible_credentials(monkeypatch, tmp_path):
    (tmp_path / "auth.json").write_text("")
    (tmp_path / "models.json").write_text("{}")
    monkeypatch.setattr("dryheave.doctor.shutil.which", lambda name: "/tools/" + name)
    environment = {
        "CLAUDE_CODE_OAUTH_TOKEN": "reference-only",
        "CODEX_HOME": str(tmp_path),
        "PI_CODING_AGENT_DIR": str(tmp_path),
    }
    assert [
        agent_status(agent, environment)
        for agent in (AgentKind.CLAUDE, AgentKind.CODEX, AgentKind.PI)
    ] == [
        {
            "agent": agent,
            "installed": True,
            "path": f"/tools/{agent}",
            "credential": "visible",
            "action": "No action needed.",
        }
        for agent in ("claude", "codex", "pi")
    ]


def test_doctor_says_when_an_agent_is_missing_or_its_credential_is_not_visible(
    monkeypatch, tmp_path
):
    monkeypatch.setattr("dryheave.doctor.shutil.which", lambda _name: None)
    agents = runtime_doctor(environment={"HOME": str(tmp_path), "CODEX_HOME": str(tmp_path)})[
        "agents"
    ]
    assert [(item["installed"], item["credential"]) for item in agents] == [
        (False, "not-visible"),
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
    assert agents[2]["action"] == (
        f"Install pi or add it to PATH. Models.json is not present under {tmp_path / '.pi/agent'} "
        "(credential not visible to this process); auth.json is not copied into isolated Pi runs "
        "and provider environment variables are not enumerated."
    )


def test_credentials_are_checked_only_for_supported_agents(tmp_path):
    (tmp_path / "auth.json").write_text("{}")
    assert credential_problem(AgentKind.PI, {"PI_CODING_AGENT_DIR": str(tmp_path)}) == (
        f"models.json is not present under {tmp_path} (credential not visible to this process); "
        "auth.json is not copied into isolated Pi runs and provider environment variables "
        "are not enumerated"
    )
    assert (
        credential_problem(AgentKind.PI, {"PI_CODING_AGENT_DIR": "~unknown-user/.pi"}) is not None
    )
    (tmp_path / "models.json").write_text("{}")
    assert credential_problem(AgentKind.PI, {"PI_CODING_AGENT_DIR": str(tmp_path)}) is None
    for unsupported in (AgentKind.DROID, AgentKind.OPENCODE):
        with pytest.raises(InputError, match=f"No credential check for {unsupported.value}"):
            credential_problem(unsupported, {})
