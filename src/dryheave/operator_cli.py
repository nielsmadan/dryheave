import argparse
import os
import sys
from importlib.resources import files
from pathlib import Path

from pydantic import JsonValue

from dryheave.commands import CommandRegistry
from dryheave.doctor import runtime_doctor
from dryheave.errors import ConflictError, PathError
from dryheave.filesystem import atomic_write, directory_fd
from dryheave.skill_names import SKILL_NAMES
from dryheave.skills import list_skills, manage_skills
from dryheave.storage import ObjectStore
from dryheave.tui_test_release import TUI_TEST_UNUSED_HELP, unused_tui_test_notice
from dryheave.workspaces import initialized_workspace


def _list(args: argparse.Namespace, _store: ObjectStore) -> dict[str, JsonValue]:
    return list_skills(args.target)


def _manage(args: argparse.Namespace, _store: ObjectStore) -> dict[str, JsonValue]:
    target = args.target if args.target is not None else initialized_workspace().path("skills")
    return manage_skills(args.skills_command, target, tuple(args.names))


def _doctor(args: argparse.Namespace, _store: ObjectStore) -> dict[str, JsonValue]:
    notice = unused_tui_test_notice(flag=args.tui_test is not None, configured=False)
    if notice is not None:
        print(notice, file=sys.stderr, flush=True)
    return runtime_doctor(
        environment=os.environ,
        agent=args.agent,
        runtime_root=args.runtime_root,
    )


def _example(args: argparse.Namespace, _store: ObjectStore) -> dict[str, JsonValue]:
    destination = args.target.absolute()
    if ".." in destination.parts:
        raise PathError("Select a fresh example directory without parent traversal.")
    with directory_fd(destination.parent, create=True) as parent:
        try:
            os.mkdir(destination.name, mode=0o700, dir_fd=parent)
        except FileExistsError as error:
            raise ConflictError(f"Select a fresh example directory: {destination}") from error
    for name in ("offline_demo.py", "real-bench.md"):
        content = files("dryheave").joinpath("resources", "examples", name).read_bytes()
        atomic_write(destination / name, content, replace=False)
    return {"path": str(destination), "files": ["offline_demo.py", "real-bench.md"]}


def register_operators(registry: CommandRegistry) -> None:
    parser = registry.add(
        "skills",
        help_text="Manage packaged operator skills in a workspace or explicit target.",
        audiences=("advanced",),
    )
    commands = parser.add_subparsers(dest="skills_command", required=True)
    for action in ("list", "doctor", "install", "update", "uninstall"):
        command = commands.add_parser(action)
        command.add_argument("--target", type=Path, required=action not in {"list", "install"})
        if action in {"list", "doctor"}:
            registry.handler(command, _list)
        else:
            command.add_argument("names", nargs="*", choices=SKILL_NAMES)
            registry.handler(command, _manage)
    doctor = registry.add(
        "doctor",
        help_text="Check runtime tools, and whether Claude, Codex and Pi are installed with a "
        "visible credential, without model calls or state discovery.",
        audiences=("user",),
    )
    doctor.add_argument("--tui-test", help=TUI_TEST_UNUSED_HELP)
    doctor.add_argument("--agent", choices=["codex", "claude", "pi"])
    doctor.add_argument("--runtime-root", type=Path)
    registry.handler(doctor, _doctor)
    example = registry.add(
        "example",
        help_text="Copy installed public CLI examples to a fresh directory.",
        audiences=("advanced",),
    )
    actions = example.add_subparsers(dest="example_command", required=True)
    write = actions.add_parser("write")
    write.add_argument("--target", type=Path, required=True)
    registry.handler(write, _example)
