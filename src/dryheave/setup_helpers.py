import argparse
from pathlib import Path

from dryheave.claude_policy import CLAUDE_EFFORT_TEXT, validate_effort
from dryheave.codex_policy import (
    CODEX_AUTH_VARIABLE,
    CODEX_DEFAULT_VERSION,
    CODEX_PROFILE_VERSION_TEXT,
    CODEX_PROFILE_VERSIONS,
    validate_codex_effort,
)
from dryheave.errors import InputError
from dryheave.models import EFFORTS, AgentKind, EnvironmentReference
from dryheave.pi_policy import PI_DISCOVERY_POLICY, PI_EFFORT_TEXT, PI_EFFORTS, validate_pi_effort
from dryheave.profile_models import (
    AssetSelection,
    CaptureSpec,
    NativeRecipe,
    RuntimeFileReference,
    codex_auth_reference,
)
from dryheave.skill_names import ALL_SKILL_NAMES


def runtime_references(
    source_environment: str | None, *, acknowledge: bool
) -> tuple[RuntimeFileReference, ...]:
    if bool(source_environment) != acknowledge:
        raise InputError(
            "Auth-file binding requires both --auth-file-env and --acknowledge-auth-source-writes (use simulated-user-prefixed flags for a bench)."
        )
    if source_environment is None:
        return ()
    if source_environment == CODEX_AUTH_VARIABLE:
        return (codex_auth_reference(source_environment),)
    return (codex_auth_reference(source_environment, default_source=None),)


def _capture_spec(
    recipe: NativeRecipe, selected: list[tuple[str, Path | None, str]]
) -> CaptureSpec:
    present = [(kind, source.absolute(), target) for kind, source, target in selected if source]
    roots = {f"selected-{index}": str(path.parent) for index, (_, path, _) in enumerate(present)}
    assets = tuple(
        AssetSelection.model_validate(
            {
                "root": f"selected-{index}",
                "path": path.name,
                "kind": kind,
                "layer": "global",
                "target_root": "config",
                "target": target,
            }
        )
        for index, (kind, path, target) in enumerate(present)
    )
    return CaptureSpec(recipe=recipe, include_roots=roots, assets=assets)


def selected_capture(args: argparse.Namespace) -> CaptureSpec:
    if args.agent == "pi":
        return _pi_capture(args)
    claude = args.agent == "claude"
    if args.models is not None:
        raise InputError("--models applies only to Pi profiles.")
    if claude and (
        args.plugins is not None
        or args.auth_file_env
        or args.acknowledge_auth_source_writes
        or args.workspace_trust is not None
    ):
        raise InputError("Claude profiles do not accept Codex plugin, trust or auth-file options.")
    if claude and not args.model:
        raise InputError(
            "Claude profile creation requires an explicit --model; Haiku before 5.5 must omit "
            "--effort."
        )
    if claude:
        try:
            validate_effort(args.model, args.effort)
        except ValueError as error:
            raise InputError(f"{error}.") from error
    else:
        try:
            validate_codex_effort(args.effort)
        except ValueError as error:
            raise InputError(f"{error}.") from error
    version = args.native_version if claude else args.native_version or CODEX_DEFAULT_VERSION
    if not claude and version not in CODEX_PROFILE_VERSIONS:
        raise InputError(
            f"Friendly setup supports the Codex {CODEX_PROFILE_VERSION_TEXT} protocol; "
            "use advanced profile capture for legacy recipes."
        )
    environment = list(args.environment)
    if claude and "CLAUDE_CODE_OAUTH_TOKEN" not in environment:
        environment.append("CLAUDE_CODE_OAUTH_TOKEN")
    recipe = NativeRecipe(
        agent=AgentKind(args.agent),
        executable=args.executable or args.agent,
        version=version,
        model=args.model or "gpt-5.6-terra",
        effort=args.effort if claude else args.effort or "low",
        arguments=tuple(args.native_arg),
        workspace_trust=args.workspace_trust or "prompt",
        disabled_skill_names=ALL_SKILL_NAMES,
        codex_discovery=None if claude else args.plugins or "disabled-plugins",
        claude_discovery="selected-2.1.278" if claude else None,
        environment=tuple(EnvironmentReference(name=name) for name in environment),
        runtime_files=runtime_references(
            args.auth_file_env, acknowledge=args.acknowledge_auth_source_writes
        ),
    )
    selected = [
        ("config", args.config, "settings.json" if claude else "config.toml"),
        ("instruction", args.instruction, "CLAUDE.md" if claude else "AGENTS.md"),
        *(("skill", path, f"skills/{path.name}") for path in args.skill),
        *(("plugin", path, f"plugins/{path.name}") for path in args.plugin),
    ]
    return _capture_spec(recipe, selected)


def _pi_capture(args: argparse.Namespace) -> CaptureSpec:
    if (
        args.plugins is not None
        or args.plugin
        or args.auth_file_env
        or args.acknowledge_auth_source_writes
        or args.workspace_trust is not None
    ):
        raise InputError(
            "Pi profiles do not accept plugin, workspace-trust or Codex auth-file options."
        )
    if not args.model:
        raise InputError("Pi profile creation requires an explicit --model.")
    try:
        validate_pi_effort(args.effort)
    except ValueError as error:
        raise InputError(f"{error}.") from error
    recipe = NativeRecipe(
        agent=AgentKind.PI,
        executable=args.executable or "pi",
        version=args.native_version,
        model=args.model,
        effort=args.effort,
        arguments=tuple(args.native_arg),
        disabled_skill_names=ALL_SKILL_NAMES,
        pi_discovery=PI_DISCOVERY_POLICY,
        environment=tuple(EnvironmentReference(name=name) for name in args.environment),
    )
    selected = [
        ("config", args.config, "settings.json"),
        ("config", args.models, "models.json"),
        ("instruction", args.instruction, "AGENTS.md"),
        *(("skill", path, f"skills/{path.name}") for path in args.skill),
    ]
    return _capture_spec(recipe, selected)


def capture_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("name")
    parser.add_argument("--agent", choices=["codex", "claude", "pi"], default="codex")
    parser.add_argument("--executable")
    parser.add_argument(
        "--native-version",
        help="Version to record for Claude or Pi (observed at launch when omitted); Codex supports "
        f"{CODEX_PROFILE_VERSION_TEXT}.",
    )
    parser.add_argument(
        "--model",
        help="Explicit provider model; required for Claude and Pi, defaults to gpt-5.6-terra for Codex.",
    )
    parser.add_argument(
        "--effort",
        choices=tuple(dict.fromkeys((*EFFORTS, *PI_EFFORTS))),
        help=f"Native effort; Codex accepts {', '.join(EFFORTS)}; Claude accepts "
        f"{CLAUDE_EFFORT_TEXT} (max needs Opus or Haiku 5.5+; Haiku 4.5 takes none); "
        f"Pi accepts {PI_EFFORT_TEXT}.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        help="One selected safe config.toml (Codex) or settings.json (Claude or Pi).",
    )
    parser.add_argument(
        "--models",
        type=Path,
        help="One selected Pi models.json for local or custom endpoints.",
    )
    parser.add_argument(
        "--instruction",
        type=Path,
        help="One selected global AGENTS.md (Codex or Pi) or CLAUDE.md (Claude).",
    )
    parser.add_argument(
        "--skill",
        type=Path,
        action="append",
        default=[],
        help="Selected skill directory; repeat for multiple skills.",
    )
    parser.add_argument(
        "--plugin",
        type=Path,
        action="append",
        default=[],
        help="Selected plugin directory; requires --plugins selected-plugins.",
    )
    parser.add_argument("--plugins", choices=["disabled-plugins", "selected-plugins"])
    parser.add_argument(
        "--native-arg",
        action="append",
        default=[],
        help="Explicit native argv entry; use --native-arg=--flag for flags.",
    )
    parser.add_argument("--workspace-trust", choices=["prompt", "trusted", "untrusted"])
    parser.add_argument("--environment", action="append", default=[], metavar="NAME")
    parser.add_argument(
        "--auth-file-env",
        metavar="NAME",
        help="Variable holding an opaque auth.json source path, resolved only at execution.",
    )
    parser.add_argument("--acknowledge-auth-source-writes", action="store_true")
    parser.add_argument("--replace-alias", action="store_true")
