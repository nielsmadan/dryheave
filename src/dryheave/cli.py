import argparse
import json
import sys
from collections.abc import Sequence
from functools import partial
from pathlib import Path
from typing import TextIO

from pydantic import JsonValue, ValidationError

from dryheave.baseline_cli import register_baseline
from dryheave.bench_cli import register_bench
from dryheave.case_cli import register_cases
from dryheave.commands import (
    ArgumentParser,
    Command,
    CommandHandler,
    CommandRegistrar,
    CommandRegistry,
    StaticHandler,
    agent_commands,
    render_agent_commands,
)
from dryheave.constants import VERSION
from dryheave.errors import DryheaveError, InputError
from dryheave.logs_cli import register_logs
from dryheave.operator_cli import register_operators
from dryheave.profile_cli import register_profiles
from dryheave.result_cli import register_results
from dryheave.runner_cli import register_runner
from dryheave.serialization import validation_message
from dryheave.storage import ObjectStore, default_store_path
from dryheave.store_cli import register_clean, register_store
from dryheave.transcript_cli import register_transcript
from dryheave.viewer_cli import register_viewer
from dryheave.voice_cli import register_voices
from dryheave.workspace_cli import register_workspace
from dryheave.workspaces import WorkspaceConfig, discover_workspace


def _agents_help(entries: tuple[Command, ...], args: argparse.Namespace) -> dict[str, JsonValue]:
    groups = agent_commands(entries)
    if not args.json:
        return {"text": render_agent_commands(groups)}
    return {
        "skills": [
            {
                "skill": skill,
                "commands": [
                    {
                        "command": command.name,
                        "help": command.help_text,
                        "scenario": command.scenario,
                    }
                    for command in commands
                ],
            }
            for skill, commands in groups.items()
        ]
    }


def _register_help(registry: CommandRegistry) -> None:
    helper = registry.commands.add_parser(
        "help", description="List the agent-run commands grouped by the skill that runs them."
    )
    helper.add_argument("topic", nargs="?", default="agents", choices=["agents"])
    helper.set_defaults(static_handler=partial(_agents_help, registry.entries()))


def build_parser(registrars: Sequence[CommandRegistrar] = ()) -> ArgumentParser:
    parser = ArgumentParser(
        prog="dryheave",
        description="Frozen inputs and evidence for coding-agent benchmarks.",
        epilog="Commands your agent runs through skills: dryheave help agents\n"
        "Debugging and recovery commands: dryheave advanced --help",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"dryheave {VERSION}")
    parser.add_argument("--store", type=Path, help="Store directory (accepted anywhere).")
    parser.add_argument("--json", action="store_true", help="Emit a structured JSON response.")
    registry = CommandRegistry(parser)
    register_workspace(registry)
    register_operators(registry)
    register_bench(registry)
    register_viewer(registry)
    register_clean(registry)
    register_logs(registry)
    register_voices(registry)
    register_cases(registry)
    register_baseline(registry)
    register_results(registry)
    register_transcript(registry)
    register_store(registry)
    register_profiles(registry)
    register_runner(registry)
    for registrar in registrars:
        registrar(registry)
    _register_help(registry)
    return parser


def _global_arguments(arguments: Sequence[str]) -> list[str]:
    globals_: list[str] = []
    remaining: list[str] = []
    iterator = iter(arguments)
    for argument in iterator:
        if argument == "--":
            remaining.extend([argument, *iterator])
            break
        if argument in {"--json"} or argument.startswith("--store="):
            globals_.append(argument)
        elif argument == "--store":
            globals_.append(argument)
            try:
                value = next(iterator)
            except StopIteration as error:
                raise InputError("--store requires a path.") from error
            if value.startswith("--"):
                raise InputError("--store requires a path; use --store=PATH for a leading dash.")
            globals_.append(value)
        else:
            remaining.append(argument)
    return globals_ + remaining


def _emit(value: dict[str, JsonValue], *, stream: TextIO, structured: bool) -> None:
    if structured:
        print(json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False), file=stream)
    else:
        data = value.get("data")
        if isinstance(data, dict) and set(data) == {"path"}:
            print(data["path"], file=stream)
        elif isinstance(data, dict) and set(data) == {"text"}:
            print(data["text"], file=stream)
        else:
            print(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True), file=stream)


def _run(args: argparse.Namespace) -> dict[str, JsonValue]:
    args.benchmark_workspace = discover_workspace() if args.command != "init" else None
    selected_store = args.store
    if selected_store is None:
        if args.benchmark_workspace is not None:
            selected_store = args.benchmark_workspace.path("store")
        elif args.command == "init":
            selected_store = args.path / WorkspaceConfig().store
        else:
            selected_store = default_store_path()
    store = ObjectStore(selected_store)
    handler: CommandHandler = args.handler
    return handler(args, store)


def main(argv: Sequence[str] | None = None, *, registrars: Sequence[CommandRegistrar] = ()) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    structured = "--json" in arguments
    try:
        parser = build_parser(registrars)
        if not arguments:
            parser.print_help()
            return 0
        args = parser.parse_args(_global_arguments(arguments))
        if args.command == "help":
            static: StaticHandler = args.static_handler
            result = static(args)
        else:
            result = _run(args)
        _emit({"ok": True, "data": result}, stream=sys.stdout, structured=args.json)
    except (DryheaveError, ValidationError, OSError) as error:
        details: dict[str, object] = (
            {"data": error.data}
            if isinstance(error, DryheaveError) and error.data is not None
            else {}
        )
        if isinstance(error, DryheaveError):
            code, message, exit_code = error.code, str(error), error.exit_code
        elif isinstance(error, ValidationError):
            code, message, exit_code = "invalid_input", validation_message(error), 2
        else:
            code, message, exit_code = "io_error", str(error), 1
        if structured:
            print(
                json.dumps({"ok": False, "error": {"code": code, "message": message, **details}}),
                file=sys.stderr,
            )
        else:
            print(f"dryheave: {message}", file=sys.stderr)
        return exit_code
    return 0
