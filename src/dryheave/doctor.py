import os
import platform
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path

from pydantic import JsonValue

from dryheave.constants import CLAUDE_AUTH_VARIABLE, MAX_RUNTIME_PATH_BYTES
from dryheave.drivers.auth import check_codex_auth
from dryheave.errors import InputError
from dryheave.filesystem import configured_directory
from dryheave.models import AgentKind
from dryheave.pi_policy import PI_HOME_DIRECTORY, PI_HOME_VARIABLE
from dryheave.tui_test_release import (
    TUI_TEST_ACTION,
    TUI_TEST_PACKAGE,
    TUI_TEST_SPECIFIER,
    packaged_tui_test_version,
    supported_tui_test,
)


def _tool(executable: str) -> dict[str, JsonValue]:
    resolved = shutil.which(executable)
    if resolved is None:
        return {
            "tool": executable,
            "status": "missing",
            "action": f"Install {executable}; then supply its executable path or add it to PATH.",
        }
    return {
        "tool": executable,
        "path": str(Path(resolved).absolute()),
        "status": "available",
        "version": None,
        "action": "Record this executable's version; advanced profile preflight --probe-version verifies the selected agent.",
    }


def _transport() -> dict[str, JsonValue]:
    version = packaged_tui_test_version()
    matched = version is not None and supported_tui_test(version)
    return {
        "tool": TUI_TEST_PACKAGE,
        "status": "missing" if version is None else "matched" if matched else "mismatch",
        "supported_versions": TUI_TEST_SPECIFIER,
        "observed_version": version,
        "action": "No action needed." if matched else TUI_TEST_ACTION,
    }


NOT_VISIBLE = "credential not visible to this process"
CHECKED_AGENTS = (AgentKind.CLAUDE, AgentKind.CODEX, AgentKind.PI)


def credential_problem(agent: AgentKind, environment: Mapping[str, str]) -> str | None:
    if agent == AgentKind.CLAUDE:
        if CLAUDE_AUTH_VARIABLE in environment:
            return None
        return (
            f"{CLAUDE_AUTH_VARIABLE} is not set ({NOT_VISIBLE}); launch dryheave from a shell "
            "where your Claude credential is injected"
        )
    if agent == AgentKind.PI:
        home_value = environment.get("HOME")
        home = Path(home_value) if home_value else None
        try:
            root = configured_directory(environment, PI_HOME_VARIABLE, home, PI_HOME_DIRECTORY)
        except InputError as error:
            return f"{NOT_VISIBLE}: {str(error).rstrip('.')}"
        if (root / "models.json").exists():
            return None
        return (
            f"models.json is not present under {root} ({NOT_VISIBLE}); "
            "auth.json is not copied into isolated Pi runs and provider environment variables "
            "are not enumerated"
        )
    if agent != AgentKind.CODEX:
        raise InputError(f"No credential check for {agent.value}.")
    try:
        check_codex_auth(environment)
    except InputError as error:
        return f"{NOT_VISIBLE}: {str(error).rstrip('.')}"
    return None


def agent_status(agent: AgentKind, environment: Mapping[str, str]) -> dict[str, JsonValue]:
    resolved = shutil.which(agent.value)
    problem = credential_problem(agent, environment)
    actions = [
        *(() if resolved else (f"Install {agent.value} or add it to PATH.",)),
        *(() if problem is None else (problem[0].upper() + problem[1:] + ".",)),
    ]
    return {
        "agent": agent.value,
        "installed": resolved is not None,
        "path": str(Path(resolved).absolute()) if resolved else None,
        "credential": "visible" if problem is None else "not-visible",
        "action": " ".join(actions) or "No action needed.",
    }


def runtime_doctor(
    *,
    environment: Mapping[str, str],
    agent: str | None = None,
    runtime_root: Path | None = None,
) -> dict[str, JsonValue]:
    system = platform.system()
    checks: list[dict[str, JsonValue]] = [
        {
            "tool": "python",
            "status": "available",
            "version": platform.python_version(),
            "path": sys.executable,
        },
        {
            "tool": "platform",
            "status": "available" if system in {"Darwin", "Linux"} else "unsupported",
            "system": system,
        },
        _tool("git"),
        _transport(),
    ]
    if agent is not None:
        checks.append(_tool(agent))
    if runtime_root is not None:
        length = len(os.fsencode(runtime_root.absolute())) + 11
        checks.append(
            {
                "tool": "runtime-root",
                "status": "available" if length <= MAX_RUNTIME_PATH_BYTES else "too-long",
                "attempt_path_bytes": length,
                "maximum_bytes": MAX_RUNTIME_PATH_BYTES,
                "action": "Use this explicit root with advanced run --runtime-root."
                if length <= MAX_RUNTIME_PATH_BYTES
                else "Select a shorter explicit runtime root; each attempt adds 11 bytes.",
            }
        )
    return {
        "ready": all(check["status"] in {"available", "matched"} for check in checks),
        "checks": list(checks),
        "agents": [agent_status(kind, environment) for kind in CHECKED_AGENTS],
        "limitations": [
            "No tool is executed: the tui-test package version is read from its metadata; agents and Git are located without launching them.",
            "No downloads, configuration discovery or model calls are performed.",
            (
                f"Credentials are checked for presence only: {CLAUDE_AUTH_VARIABLE} is set, "
                "Codex's auth.json exists, or Pi's models.json exists; "
                "no credential value or config file content is read."
            ),
            "Availability is not authentication, full native fidelity or a successful trial.",
            "Use advanced profile preflight for exact selected argv, assets, environment references and fidelity issues.",
        ],
    }
