import argparse
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal, Never, get_args

from pydantic import JsonValue

from dryheave.errors import InputError
from dryheave.storage import ObjectStore

type CommandHandler = Callable[[argparse.Namespace, ObjectStore], dict[str, JsonValue]]
type StaticHandler = Callable[[argparse.Namespace], dict[str, JsonValue]]
type CommandRegistrar = Callable[["CommandRegistry"], None]
Audience = Literal["user", "agent", "advanced"]
Skill = Literal[
    "create-voice", "create-case", "run-baseline", "create-bench", "run-bench", "explain-results"
]

SKILLS: tuple[Skill, ...] = get_args(Skill)


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise InputError(message)


@dataclass(frozen=True)
class Command:
    name: str
    help_text: str
    audiences: tuple[Audience, ...]
    skills: tuple[Skill, ...]
    scenario: str | None


def _check_audiences(name: str, audiences: tuple[Audience, ...]) -> None:
    if not audiences or len(set(audiences)) != len(audiences):
        raise ValueError(f"Command {name} needs distinct audiences.")
    if "advanced" in audiences and len(audiences) > 1:
        raise ValueError(f"Advanced command {name} has no other audience.")


def _check_listing(name: str, skills: tuple[Skill, ...], scenario: str | None) -> None:
    if len(set(skills)) != len(skills):
        raise ValueError(f"Command {name} needs distinct skills.")
    if scenario is not None and (not scenario.strip() or len(scenario.splitlines()) != 1):
        raise ValueError(f"Command {name} needs a one-line scenario.")


def _check_metadata(
    name: str, audiences: tuple[Audience, ...], skills: tuple[Skill, ...], scenario: str | None
) -> None:
    _check_audiences(name, audiences)
    _check_listing(name, skills, scenario)
    agent = "agent" in audiences
    if agent != bool(skills) or agent != (scenario is not None):
        raise ValueError(f"Command {name} needs skills and a scenario exactly when agent-run.")


class CommandGroup:
    def __init__(
        self,
        parser: argparse.ArgumentParser,
        name: str,
        audiences: tuple[Audience, ...],
        record: Callable[[Command], None],
    ) -> None:
        self.name = name
        self.audiences = audiences
        self.commands = parser.add_subparsers(
            dest=f"{name.replace('-', '_')}_command", required=True, metavar="COMMAND"
        )
        self._record = record

    def add(
        self,
        name: str,
        *,
        help_text: str,
        audiences: tuple[Audience, ...],
        skills: tuple[Skill, ...] = (),
        scenario: str | None = None,
    ) -> argparse.ArgumentParser:
        path = f"{self.name} {name}"
        _check_metadata(path, audiences, skills, scenario)
        if not set(audiences) <= set(self.audiences):
            raise ValueError(f"Command {path} has an audience its group lacks.")
        parser = self.commands.add_parser(name, help=help_text, description=help_text)
        self._record(Command(path, help_text, audiences, skills, scenario))
        return parser


class CommandRegistry:
    def __init__(self, parser: argparse.ArgumentParser) -> None:
        self.commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
        advanced = self.commands.add_parser(
            "advanced",
            description="Debugging and recovery commands; no skill calls them.",
        )
        self.advanced = advanced.add_subparsers(
            dest="advanced_command", required=True, metavar="COMMAND"
        )
        self._entries: list[Command] = []

    def _parser(
        self, name: str, help_text: str, audiences: tuple[Audience, ...]
    ) -> argparse.ArgumentParser:
        if "advanced" in audiences:
            return self.advanced.add_parser(name, help=help_text, description=help_text)
        if "user" in audiences:
            return self.commands.add_parser(name, help=help_text, description=help_text)
        return self.commands.add_parser(name, description=help_text)

    def add(
        self,
        name: str,
        *,
        help_text: str,
        audiences: tuple[Audience, ...],
        skills: tuple[Skill, ...] = (),
        scenario: str | None = None,
    ) -> argparse.ArgumentParser:
        _check_metadata(name, audiences, skills, scenario)
        parser = self._parser(name, help_text, audiences)
        self._entries.append(Command(name, help_text, audiences, skills, scenario))
        return parser

    def group(
        self,
        name: str,
        *,
        help_text: str,
        audiences: tuple[Audience, ...],
        skills: tuple[Skill, ...] = (),
        scenario: str | None = None,
    ) -> CommandGroup:
        _check_audiences(name, audiences)
        _check_listing(name, skills, scenario)
        if bool(skills) != (scenario is not None) or (skills and "agent" not in audiences):
            raise ValueError(
                f"Group {name} needs skills and a scenario together, only when agent-run."
            )
        parser = self._parser(name, help_text, audiences)
        if skills:
            self._entries.append(Command(name, help_text, audiences, skills, scenario))
        return CommandGroup(parser, name, audiences, self._entries.append)

    def entries(self) -> tuple[Command, ...]:
        return tuple(self._entries)

    @staticmethod
    def handler(parser: argparse.ArgumentParser, handler: CommandHandler) -> None:
        parser.set_defaults(handler=handler)


def agent_commands(entries: Sequence[Command]) -> dict[Skill, tuple[Command, ...]]:
    return {skill: tuple(entry for entry in entries if skill in entry.skills) for skill in SKILLS}


def render_agent_commands(groups: dict[Skill, tuple[Command, ...]]) -> str:
    lines = [
        "Agent-run commands, grouped by the skill that runs them.",
        "Run `dryheave COMMAND --help` for a command's arguments.",
    ]
    for skill, commands in groups.items():
        lines.extend(["", f"{skill}:"])
        for command in commands:
            lines.extend(
                [
                    f"  dryheave {command.name}",
                    f"      {command.help_text}",
                    f"      When: {command.scenario}",
                ]
            )
    return "\n".join(lines)
