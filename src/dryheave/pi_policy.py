import json
from typing import Literal

PI_HOME_VARIABLE = "PI_CODING_AGENT_DIR"
PI_SESSION_DIR_VARIABLE = "PI_CODING_AGENT_SESSION_DIR"
PI_OFFLINE_VARIABLE = "PI_OFFLINE"
PI_HOME_DIRECTORY = ".pi/agent"
PI_DISCOVERY_POLICY: Literal["selected-1.12.0"] = "selected-1.12.0"
PI_EFFORTS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
PI_EFFORT_TEXT = ", ".join(PI_EFFORTS[:-1]) + " or " + PI_EFFORTS[-1]
PI_CONTEXT_FILENAMES = (
    "AGENTS.override.md",
    "AGENTS.md",
    "AGENTS.MD",
    "CLAUDE.md",
    "CLAUDE.MD",
)
PI_CONFIG_FILENAMES = frozenset({"settings.json", "models.json", "keybindings.json"})
PI_DISCOVERY_FLAGS = (
    "--offline",
    "--no-extensions",
    "--no-skills",
    "--no-prompt-templates",
    "--no-themes",
    "--no-mcp",
    "--no-context-files",
    "--no-approve",
    "--tui-mode",
    "regular",
)
PI_RESERVED_ENVIRONMENT = frozenset(
    {
        PI_HOME_VARIABLE,
        PI_SESSION_DIR_VARIABLE,
        PI_OFFLINE_VARIABLE,
        "PI_SKIP_VERSION_CHECK",
        "PI_PACKAGE_DIR",
        "PI_MANAGED_INSTALL_ROOT",
        "PI_STARTUP_BENCHMARK",
    }
)
PI_DEFAULT_SETTINGS = {"cacheWarming": "off", "defaultProjectTrust": "never"}
PI_DEFAULT_SETTINGS_JSON = json.dumps(PI_DEFAULT_SETTINGS, sort_keys=True) + "\n"


def validate_pi_effort(effort: str | None) -> None:
    if effort is not None and effort not in PI_EFFORTS:
        raise ValueError("Pi effort must be one of " + PI_EFFORT_TEXT)
