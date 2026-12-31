import argparse
import io
import os
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Literal, TextIO

from pydantic import JsonValue

from dryheave.commands import CommandRegistry
from dryheave.errors import CancelledError
from dryheave.init_prompts import choose_install, choose_mode
from dryheave.skills import SkillRefresh, refresh_skills
from dryheave.storage import ObjectStore
from dryheave.transport_setup import (
    InstallTarget,
    fetch_install_target,
    install_tui_test,
    missing_transport_error,
    path_to_record,
    usable_transport,
)
from dryheave.tui_test_release import (
    TUI_TEST_UNUSED_HELP,
    packaged_tui_test_version,
    unused_tui_test_notice,
)
from dryheave.workspace_git import (
    GITATTRIBUTES,
    GITIGNORE,
    UPDATE_MESSAGE,
    checkpoint,
    require_git,
    setup_repository,
    tracked_paths,
    update_gitignore,
    workspace_commit,
)
from dryheave.workspace_summary import (
    InitOutcome,
    UpdateOutcome,
    render_init,
    render_update,
    repository_state,
)
from dryheave.workspaces import (
    CONFIG_FILE,
    GIT_COMMIT_MODES,
    Workspace,
    check_initialization,
    initialize_workspace,
    initialized_workspace,
    read_workspace,
    resolve_transport,
)

NO_WORKSPACE = "No dryheave.toml here or in a parent directory; run dryheave init first."

type TransportAction = Literal["keep", "install", "ask", "skip"]


def _existing(path: Path) -> Workspace | None:
    try:
        return read_workspace(path.absolute())
    except FileNotFoundError:
        return None


def should_confirm_folder(
    *, has_entries: bool, has_config: bool, interactive: bool, json_output: bool
) -> bool:
    return has_entries and not has_config and interactive and not json_output


IGNORED_ENTRIES = frozenset({".git", ".DS_Store"})


def _has_entries(path: Path) -> bool:
    return path.is_dir() and any(entry.name not in IGNORED_ENTRIES for entry in path.iterdir())


@contextmanager
def _interrupt_cancels() -> Iterator[None]:
    try:
        yield
    except KeyboardInterrupt:
        raise CancelledError("init cancelled; nothing was written.") from None


def _confirm_folder(path: Path, *, stdin: TextIO, output: TextIO) -> bool:
    output.write(
        f"{path.absolute()} is not empty. init will add dryheave.toml, a .dryheave folder,"
        " a git repository (if none), .gitignore and the operator skills. Continue? [y/N] "
    )
    output.flush()
    return stdin.readline().strip().lower() in {"y", "yes"}


def transport_action(*, usable: bool, install: bool, interactive: bool) -> TransportAction:
    if usable:
        return "keep"
    if install:
        return "install"
    return "ask" if interactive else "skip"


def _install_target(action: TransportAction, *, stdin: TextIO, root: Path) -> InstallTarget | None:
    if action not in {"install", "ask"}:
        return None
    print("Checking GitHub for the newest tui-test release…", file=sys.stderr, flush=True)
    target = fetch_install_target(root)
    if action == "ask":
        choice = choose_install(target, stdin=stdin, output=sys.stderr, environment=os.environ)
        if choice == "manual":
            raise missing_transport_error(target)
    return target


def _initialize(args: argparse.Namespace, _store: ObjectStore) -> dict[str, JsonValue]:
    check_initialization(args.path, runtime_root=args.runtime_root)
    existing = _existing(args.path)
    stdin: TextIO = io.StringIO() if args.json else sys.stdin
    interactive = stdin.isatty() and sys.stdout.isatty()
    with _interrupt_cancels():
        confirmed = not should_confirm_folder(
            has_entries=_has_entries(args.path),
            has_config=(args.path / CONFIG_FILE).exists(),
            interactive=interactive,
            json_output=args.json,
        ) or _confirm_folder(args.path, stdin=stdin, output=sys.stderr)
    if not confirmed:
        raise CancelledError(f"Not initializing {args.path.absolute()}.")
    cwd = Path.cwd()
    packaged = packaged_tui_test_version()
    notice = unused_tui_test_notice(
        flag=args.tui_test is not None,
        configured=existing is not None and existing.config.tui_test is not None,
    )
    if notice is not None:
        print(notice, file=sys.stderr, flush=True)
    resolved = resolve_transport(existing)
    action = transport_action(
        usable=packaged is not None or (resolved is not None and usable_transport(resolved, cwd)),
        install=args.install_tui_test,
        interactive=interactive,
    )
    with _interrupt_cancels():
        target = _install_target(action, stdin=stdin, root=cwd)
        mode = choose_mode(
            args.git_commit,
            existing.config.git_commit if existing else None,
            interactive=interactive,
            stdin=stdin,
            output=sys.stderr,
            environment=os.environ,
        )
    require_git(mode)
    installed = (
        install_tui_test(target, environment=os.environ, output=sys.stderr) if target else None
    )
    tui_test = (
        path_to_record(
            installed,
            resolve_transport(None),
            existing.config.tui_test if existing else None,
        )
        if installed
        else None
    )
    workspace = initialize_workspace(
        args.path, runtime_root=args.runtime_root, tui_test=tui_test, git_commit=mode
    )
    git = setup_repository(workspace)
    skills = [refresh_skills(target) for target in workspace.skill_targets()]
    commit = workspace_commit(
        workspace,
        (
            workspace.root / CONFIG_FILE,
            workspace.root / GITIGNORE,
            workspace.root / GITATTRIBUTES,
            *(path for item in skills for path in item.owned_paths),
        ),
        _skill_paths(workspace.root, skills),
    )
    transport = resolve_transport(workspace) if packaged is None else None
    outcome = InitOutcome(
        root=workspace.root,
        repository=repository_state(git["repository"]),
        commit=commit,
        skills=skills,
        packaged_version=packaged,
    )
    if not args.json:
        return {"text": render_init(outcome, cwd)}
    return _init_json(workspace, git, outcome, transport, installed, target) | commit


def _init_json(
    workspace: Workspace,
    git: dict[str, JsonValue],
    outcome: InitOutcome,
    transport: Path | None,
    installed: Path | None,
    target: InstallTarget | None,
) -> dict[str, JsonValue]:
    return {
        "path": str(workspace.root),
        "config": str(workspace.root / CONFIG_FILE),
        "logs": str(workspace.path("logs")),
        "store": str(workspace.path("store")),
        "running": str(workspace.path("running")),
        "skills": str(workspace.path("skills")),
        "skill_installs": [item.model_dump(mode="json") for item in outcome.skills],
        "git": git,
        "packaged_tui_test": outcome.packaged_version,
        "tui_test": str(transport) if transport else None,
        "installed_tui_test": (
            {"path": str(installed), "version": target.version, "lookup": target.lookup}
            if installed and target
            else None
        ),
        "next": outcome.next_text,
    }


def _skill_paths(root: Path, skills: Sequence[SkillRefresh]) -> tuple[Path, ...]:
    removed = tracked_paths(root, (path for item in skills for path in item.removed_paths))
    return (*(path for item in skills for path in item.changed_paths), *removed)


def _update(args: argparse.Namespace, _store: ObjectStore) -> dict[str, JsonValue]:
    workspace = initialized_workspace(missing=NO_WORKSPACE)
    added = update_gitignore(workspace)
    skills = tuple(refresh_skills(target) for target in workspace.skill_targets())
    paths = (
        *((workspace.root / GITIGNORE,) if added else ()),
        *_skill_paths(workspace.root, skills),
    )
    outcome = UpdateOutcome(
        path=workspace.root,
        gitignore_added=added,
        skill_installs=skills,
        commit=checkpoint(workspace, UPDATE_MESSAGE, paths),
    )
    return outcome.as_json() if args.json else {"text": render_update(outcome, Path.cwd())}


def register_workspace(registry: CommandRegistry) -> None:
    parser = registry.add(
        "init", help_text="Initialize a private benchmark workspace.", audiences=("user",)
    )
    parser.add_argument("path", nargs="?", type=Path, default=Path("."))
    parser.add_argument(
        "--runtime-root", type=Path, help="Short owned runtime directory; relative to PATH."
    )
    parser.add_argument("--tui-test", type=Path, help=TUI_TEST_UNUSED_HELP)
    parser.add_argument(
        "--install-tui-test",
        action="store_true",
        help="Install tui-test without asking when dryheave's own package is missing.",
    )
    parser.add_argument(
        "--git-commit",
        choices=GIT_COMMIT_MODES,
        help="Whether checkpoint commands commit the files they wrote: ask offers (default), "
        "auto commits, off never commits. Init's first commit is made in ask and auto. "
        "Without it, a terminal asks.",
    )
    registry.handler(parser, _initialize)
    update = registry.add(
        "update",
        help_text="Bring this workspace's skills and .gitignore up to the installed dryheave, "
        "committing the changes as [git] commit says.",
        audiences=("user",),
    )
    registry.handler(update, _update)
