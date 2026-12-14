import argparse
import os
import shlex
from pathlib import Path
from uuid import uuid4

from pydantic import JsonValue

from dryheave.case_file import (
    CASE_FILE,
    PATCH_FILE_LIMIT,
    SOURCE_FILE,
    CaseFile,
    case_root,
    read_case_folder,
)
from dryheave.cases import check_case_folder, draft_case, load_frozen_case, write_draft
from dryheave.catalog_cli import expected_revision, logs_root
from dryheave.commands import CommandGroup, CommandRegistry
from dryheave.errors import CancelledError, ConflictError, InputError, NotFoundError
from dryheave.filesystem import free_path, read_bytes
from dryheave.log_catalog import (
    LogCatalog,
    Suggestion,
    read_catalog,
    request_for,
    suggestion_for,
    voice_ids,
)
from dryheave.logs.base import EvidenceExcerpt
from dryheave.models import ObjectKind, checked_name, is_name, text_window
from dryheave.red_green import (
    case_name,
    freeze_case,
    load_red_green,
    load_red_green_evidence,
    needs_red_green_judge,
    red_green_alias,
    run_red_green,
)
from dryheave.red_green_models import RedGreenRecord
from dryheave.repositories import capture_repository
from dryheave.role_choices import JUDGE_BUDGET, claude_role_recipe, parse_role
from dryheave.storage import ObjectStore
from dryheave.suggestions import (
    accept_suggestion,
    mark_suggestion_frozen,
    record_suggestion,
    reject_suggestion,
    request_suggestions,
    require_case_provenance,
)
from dryheave.verifiers import command_problems
from dryheave.workspace_git import case_alias, case_paths, checkpoint
from dryheave.workspaces import Workspace, initialized_workspace

MAX_RED_GREEN_EVIDENCE_BYTES = 65536
DEFAULT_EVIDENCE_LIMIT = 4000
VOICE_HELP = (
    "Saved voice name, a name with a voice/NAME alias, or a voice ID "
    "(default: the workspace's only voice)."
)
FROZEN_NEXT = "Run a baseline for the case, then add it to a bench before benchmark spend."


def red_green_next(case: CaseFile, reference: str) -> str:
    judge = " --judge MODEL[@EFFORT]" if needs_red_green_judge(case) else ""
    return f"Check red/green before freezing with case red-green {reference}{judge}."


def _draft_target(args: argparse.Namespace, workspace: Workspace | None, session: str) -> Path:
    if args.out is not None:
        return Path(args.out).absolute()
    if workspace is None:
        raise InputError("Supply --out FOLDER, or run inside a dryheave workspace.")
    if args.name:
        target = workspace.cases_dir / checked_name("Case name", args.name)
        if target.exists():
            raise ConflictError(f"{target} already exists; choose another --name.")
        return target
    return free_path(workspace.cases_dir, f"case-{session[:12]}")


def _voices(workspace: Workspace | None) -> dict[str, str]:
    if workspace is None:
        return {}
    return voice_ids(read_catalog(workspace.path("logs")))


def _draft_voice(name: str | None, workspace: Workspace | None) -> str:
    if name:
        return checked_name("Voice name", name)
    voices = sorted(_voices(workspace))
    if len(voices) == 1:
        return voices[0]
    known = f" Saved voices: {', '.join(voices)}." if voices else ""
    raise InputError(
        f"Supply --voice NAME: a saved voice name, a name with a voice/NAME alias, or a voice ID.{known}"
    )


def _fill_next(target: Path) -> str:
    return (
        f"Write the phases, criteria and grading in {target / CASE_FILE} and record "
        f"where each criterion came from in {target / SOURCE_FILE}, then case check {target}."
    )


def _draft(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    workspace: Workspace | None = args.benchmark_workspace
    target = _draft_target(args, workspace, store.resolve(args.reference))
    voice = _draft_voice(args.voice, workspace)
    patch = read_bytes(args.initial_patch, limit=PATCH_FILE_LIMIT) if args.initial_patch else None
    repository_id = capture_repository(store, args.repo, args.commit, initial_patch=patch)
    draft = draft_case(
        store,
        args.reference,
        repository_id=repository_id,
        voice=voice,
        start=args.start,
        end=args.end,
    )
    write_draft(target, draft)
    return checkpoint(workspace, f"case: draft {target.name}", case_paths(target)) | {
        "path": str(target),
        "repository_id": repository_id,
        "next": _fill_next(target),
    }


def _case_folder(path: Path, workspace: Workspace | None) -> Path:
    root = case_root(path)
    if workspace is None or (root / CASE_FILE).exists() or not is_name(str(path)):
        return root
    named = workspace.cases_dir / str(path)
    return named if (named / CASE_FILE).exists() else root


def _check(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    root = _case_folder(args.path, args.benchmark_workspace)
    frozen, _ = check_case_folder(store, root, _voices(args.benchmark_workspace))
    problems = command_problems(frozen.case, root)
    if problems:
        raise InputError("; ".join(problems))
    return {"valid": True, "next": red_green_next(frozen.case, str(root))}


def _workspace_relative(workspace: Workspace | None, root: Path) -> str | None:
    if workspace is None:
        return None
    folder = root.resolve()
    if not folder.is_relative_to(workspace.root.resolve()):
        return None
    return folder.relative_to(workspace.root.resolve()).as_posix()


def _suggestion_frozen(
    workspace: Workspace | None, root: Path, identifier: str
) -> dict[str, JsonValue]:
    relative = _workspace_relative(workspace, root)
    if workspace is None or relative is None:
        return {}
    name = mark_suggestion_frozen(workspace.path("logs"), relative, identifier)
    return {} if name is None else {"suggestion": name}


def _freeze(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    workspace: Workspace | None = args.benchmark_workspace
    root = _case_folder(args.path, workspace)
    relative = _workspace_relative(workspace, root)
    if workspace is not None and relative is not None:
        require_case_provenance(workspace.path("logs"), relative, read_case_folder(root).source)
    identifier = freeze_case(store, root, _voices(workspace), name=case_name(root))
    paths = case_paths(root) if workspace else ()
    committed = checkpoint(workspace, f"case: freeze {root.name}", paths)
    aliased = case_alias(store, workspace, root, identifier)
    marked = _suggestion_frozen(workspace, root, identifier)
    return committed | {"id": identifier, "next": FROZEN_NEXT} | aliased | marked


def _case_listing(store: ObjectStore, workspace: Workspace | None) -> dict[str, JsonValue]:
    if workspace is None:
        raise InputError("Name a frozen case, or run inside a workspace to list its cases.")
    folders = (
        sorted(path for path in workspace.cases_dir.iterdir() if (path / CASE_FILE).is_file())
        if workspace.cases_dir.is_dir()
        else []
    )
    aliases = store.aliases()
    return {"cases": [_listing(store, folder, aliases.get(folder.name)) for folder in folders]}


def _listing(store: ObjectStore, folder: Path, target: str | None) -> JsonValue:
    frozen = target is not None and store.read_envelope(target).kind == ObjectKind.CASE
    return {"name": folder.name, "path": str(folder), "id": target if frozen else None}


def _show(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    if args.reference is None:
        return _case_listing(store, args.benchmark_workspace)
    case = load_frozen_case(store, args.reference)
    return {"id": store.resolve(args.reference), "case": case.model_dump(mode="json")}


def _after_red_green(record: RedGreenRecord, identifier: str, root: Path) -> str:
    inspect = f"Inspect retained evidence with case red-green --show {identifier} --evidence PATH; "
    if record.flagged:
        return inspect + (
            "fix flagged criteria (met on red, the starting snapshot, or not met on green, the "
            f"solution patch) and check again before case freeze {root}."
        )
    unsettled = [item.criterion_id for item in record.criteria if item.status == "unavailable"]
    if unsettled:
        return inspect + (
            f"no verdict on a side for {', '.join(unsettled)}. A verifier error is in "
            "criteria[].{red,green}_execution.error (a failing verifier must print its "
            "failure marker and exit nonzero), an unclear judgment is in "
            "criteria[].{red,green}_judgment, and a missing green side needs a "
            f"solution.patch. Fix them and check again before case freeze {root}."
        )
    return inspect + f"every criterion behaves; freeze it with case freeze {root}."


def _red_green(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    if not args.evidence and (args.offset is not None or args.limit is not None):
        raise InputError("--offset and --limit page an evidence file; use them with --evidence.")
    if args.show:
        if args.judge:
            raise InputError("--judge runs a red/green check; it cannot be used with --show.")
        return _red_green_show(args, store)
    if args.evidence:
        raise InputError("--evidence reads a retained red/green check; use it with --show.")
    workspace: Workspace | None = args.benchmark_workspace
    root = _case_folder(Path(args.target), workspace)
    judge = (
        claude_role_recipe(parse_role(args.judge), "claude", JUDGE_BUDGET) if args.judge else None
    )
    try:
        identifier = run_red_green(
            store, root, _voices(workspace), judge=judge, inherited=os.environ
        )
    except KeyboardInterrupt as error:
        retry = shlex.join(
            (
                "dryheave",
                "--store",
                str(store.root),
                "case",
                "red-green",
                str(root),
                *(("--judge", args.judge) if args.judge else ()),
            )
        )
        raise CancelledError(
            f"Red/green check interrupted; retained work is in {store.root / 'red-green'}. Reconcile owned processes and start a fresh check with: {retry}"
        ) from error
    record = load_red_green(store, identifier)
    paths = case_paths(root) if workspace else ()
    return checkpoint(workspace, f"case: red-green {root.name}", paths) | {
        "id": identifier,
        "alias": red_green_alias(record.case_name),
        "red_green": record.model_dump(mode="json"),
        "flagged": [
            {"criterion_id": item.criterion_id, "flags": list(item.flags)}
            for item in record.flagged
        ],
        "next": _after_red_green(record, identifier, root),
    }


def _red_green_show(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    record = load_red_green(store, args.target)
    evidence: list[JsonValue] | None
    try:
        evidence = [*sorted(load_red_green_evidence(store, record.evidence_id).files)]
    except NotFoundError:
        evidence = None
    result: dict[str, JsonValue] = {
        "id": store.resolve(args.target),
        "red_green": record.model_dump(mode="json"),
        "evidence_files": evidence,
    }
    if args.evidence:
        content = store.read_blob(record.evidence_id, args.evidence)
        offset = 0 if args.offset is None else args.offset
        limit = DEFAULT_EVIDENCE_LIMIT if args.limit is None else args.limit
        if not 1 <= limit <= MAX_RED_GREEN_EVIDENCE_BYTES or offset < 0:
            raise InputError("Evidence byte offset must be nonnegative and limit must be 1-65536.")
        end, next_offset, truncated = text_window(len(content), offset, limit)
        result["evidence"] = {
            "path": args.evidence,
            "sha256": store.get(record.evidence_id).files[args.evidence],
            "bytes": len(content),
            "offset": offset,
            "text": content[offset:end].decode("utf-8", errors="replace"),
            "next_offset": next_offset,
            "truncated": truncated,
        }
    return result


def _states(catalog: LogCatalog, request: str) -> dict[str, JsonValue]:
    return {
        name: item.state for name, item in catalog.suggestions.items() if item.request == request
    }


def _request_result(catalog: LogCatalog, reference: str) -> dict[str, JsonValue]:
    request = request_for(catalog, reference)
    return {
        "revision": catalog.revision,
        "request": request.model_dump(mode="json"),
        "id": request.identifier,
        "target_maximum": request.target_maximum,
        "suggestions": _states(catalog, request.name),
        "next": "Read the set's sessions with logs read, record each supported candidate with "
        "case suggestion record NAME --request REQUEST, and show the user what you found; "
        "never fill a quota.",
    }


def _suggestion_next(suggestion: Suggestion, revision: int) -> str:
    if suggestion.state == "recorded":
        return (
            "Show the user the suggestion, then run case suggestion accept "
            f"{suggestion.name} --expect-revision {revision}, or case suggestion reject "
            f"{suggestion.name} REASON --expect-revision {revision}."
        )
    if suggestion.state == "rejected":
        return (
            "The rejection stays on record; record another candidate or accept another suggestion."
        )
    if suggestion.state == "accepted":
        return _fill_next(Path(str(suggestion.case_path)))
    return FROZEN_NEXT


def _suggestion_result(catalog: LogCatalog, name: str) -> dict[str, JsonValue]:
    suggestion = suggestion_for(catalog, name)
    return {
        "revision": catalog.revision,
        "suggestion": suggestion.model_dump(mode="json"),
        "next": _suggestion_next(suggestion, catalog.revision),
    }


def _suggest(args: argparse.Namespace, _store: ObjectStore) -> dict[str, JsonValue]:
    root = logs_root()
    name = args.name or f"request-{uuid4().hex[:12]}"
    catalog = request_suggestions(
        root,
        name,
        args.set,
        args.description,
        micro_bug=args.micro_bug,
        expected_revision=expected_revision(args, root),
    )
    return _request_result(catalog, name)


def _record(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    root = logs_root()
    session_id = store.resolve(args.session)
    suggestion = Suggestion(
        name=args.name,
        request=args.request,
        title=args.title,
        category=args.category,
        session_id=session_id,
        start_event=args.start,
        end_event=args.end,
        evidence=tuple(
            EvidenceExcerpt(
                session_id=session_id, event_id=event, excerpt=excerpt, visibility="curator"
            )
            for event, excerpt in args.evidence
        ),
        rationale=args.rationale,
        boundary_rationale=args.boundary_rationale,
        repository=str(args.repo.absolute()),
        starting_commit=args.commit,
        starting_rationale=args.starting_rationale,
        initial_patch=str(args.initial_patch.absolute()) if args.initial_patch else None,
        dirty_state=args.dirty_state,
        dirty_state_rationale=args.dirty_state_rationale,
        micro_bug_rationale=args.micro_bug_rationale,
    )
    catalog = record_suggestion(store, root, suggestion, expected_revision=args.expect_revision)
    return _suggestion_result(catalog, args.name)


def _reject(args: argparse.Namespace, _store: ObjectStore) -> dict[str, JsonValue]:
    root = logs_root()
    catalog = reject_suggestion(
        root, args.name, args.reason, expected_revision=args.expect_revision
    )
    return _suggestion_result(catalog, args.name)


def _accept(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    workspace = initialized_workspace()
    catalog = accept_suggestion(
        store,
        workspace.path("logs"),
        args.name,
        voice=_draft_voice(args.voice, workspace),
        cases_dir=workspace.cases_dir,
        workspace_root=workspace.root,
        expected_revision=args.expect_revision,
    )
    target = workspace.cases_dir / args.name
    return checkpoint(workspace, f"case: accept {args.name}", case_paths(target)) | {
        "path": str(target),
        **_suggestion_result(catalog, args.name),
    }


def _suggestions(args: argparse.Namespace, _store: ObjectStore) -> dict[str, JsonValue]:
    catalog = read_catalog(logs_root())
    if args.name is None:
        return {
            "revision": catalog.revision,
            "requests": [
                {
                    "name": request.name,
                    "id": request.identifier,
                    "set_id": request.set_id,
                    "description": request.description,
                    "micro_bug": request.micro_bug,
                    "target_maximum": request.target_maximum,
                    "suggestions": _states(catalog, request.name),
                }
                for request in catalog.requests.values()
            ],
        }
    if args.name in catalog.suggestions:
        return _suggestion_result(catalog, args.name)
    return _request_result(catalog, args.name)


def _register_record(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    record = commands.add_parser(
        "record",
        help="Record a candidate found in the request's set, with its range, evidence and "
        "starting commit.",
    )
    record.add_argument("name")
    record.add_argument("--request", required=True)
    for flag in (
        "title",
        "category",
        "session",
        "start",
        "end",
        "rationale",
        "boundary-rationale",
        "commit",
        "starting-rationale",
        "dirty-state-rationale",
    ):
        record.add_argument(f"--{flag}", required=True)
    record.add_argument("--repo", type=Path, required=True)
    record.add_argument("--initial-patch", type=Path)
    record.add_argument("--dirty-state", choices=["unknown", "clean", "patch"], required=True)
    record.add_argument("--micro-bug-rationale")
    record.add_argument(
        "--evidence", nargs=2, metavar=("EVENT", "EXCERPT"), action="append", required=True
    )
    record.add_argument("--expect-revision", type=int, required=True)
    CommandRegistry.handler(record, _record)


def _register_suggestions(cases: CommandGroup) -> None:
    suggest = cases.add(
        "suggest",
        help_text="Request case suggestions from a picked set of your sessions.",
        audiences=("agent",),
        skills=("create-case",),
        scenario="The user describes the kind of task they want benchmarked and a picked set "
        "needs searching for candidates.",
    )
    suggest.add_argument("description", nargs="?", default="")
    suggest.add_argument("--set", required=True)
    suggest.add_argument("--name")
    suggest.add_argument("--micro-bug", action="store_true")
    suggest.add_argument("--expect-revision", type=int)
    CommandRegistry.handler(suggest, _suggest)
    suggestion = cases.add(
        "suggestion",
        help_text="Record, reject, accept or show suggested cases; accept writes the case "
        "folder, unfrozen.",
        audiences=("agent",),
        skills=("create-case",),
        scenario="A suggestion request found candidates the user should accept or reject.",
    )
    commands = suggestion.add_subparsers(
        dest="suggestion_command", required=True, metavar="COMMAND"
    )
    _register_record(commands)
    reject = commands.add_parser("reject", help="Reject a recorded suggestion with a reason.")
    reject.add_argument("name")
    reject.add_argument("reason")
    reject.add_argument("--expect-revision", type=int, required=True)
    CommandRegistry.handler(reject, _reject)
    accept = commands.add_parser(
        "accept",
        help="Capture the starting snapshot and write cases/NAME/ from a recorded suggestion.",
    )
    accept.add_argument("name")
    accept.add_argument(
        "--voice",
        help=VOICE_HELP,
    )
    accept.add_argument("--expect-revision", type=int, required=True)
    CommandRegistry.handler(accept, _accept)
    show = commands.add_parser(
        "show", help="List the requests and their suggestions, or show one by name."
    )
    show.add_argument("name", nargs="?", metavar="NAME")
    CommandRegistry.handler(show, _suggestions)


def _register_draft(cases: CommandGroup) -> None:
    draft = cases.add(
        "draft",
        help_text="Write a case folder from a chosen session range at a starting commit.",
        audiences=("agent",),
        skills=("create-case",),
        scenario="The user picked a session range and its starting commit to turn into a case.",
    )
    draft.add_argument("reference", metavar="SESSION", help="The session ID.")
    draft.add_argument("--repo", type=Path, required=True, help="The read-only source repository.")
    draft.add_argument("--commit", required=True, metavar="FULL_SHA", help="The starting commit.")
    draft.add_argument("--initial-patch", type=Path)
    draft.add_argument("--start", help="Starting user event ID.")
    draft.add_argument("--end", help="Last included event ID.")
    target = draft.add_mutually_exclusive_group()
    target.add_argument(
        "--out",
        type=Path,
        help="Case folder to create (default inside a workspace: cases/NAME).",
    )
    target.add_argument("--name", help="Case folder name under cases/ (default: case-<session>).")
    draft.add_argument(
        "--voice",
        help=VOICE_HELP,
    )
    CommandRegistry.handler(draft, _draft)


def _register_red_green(cases: CommandGroup) -> None:
    red_green = cases.add(
        "red-green",
        help_text="Red/green check a case folder before freeze: every checked criterion on the "
        "starting snapshot and the solution patch. With --show, validate a retained check "
        "and inspect its evidence.",
        audiences=("agent",),
        skills=("create-case",),
        scenario="A checked case folder needs proof that its criteria fail on the starting "
        "snapshot and pass with the solution patch.",
    )
    red_green.add_argument("target", metavar="CASE_OR_RED_GREEN_REF")
    red_green.add_argument(
        "--judge",
        metavar="MODEL[@EFFORT]",
        help="Claude judge for criteria without a verifier; one call per side.",
    )
    red_green.add_argument(
        "--show",
        action="store_true",
        help="Validate the red/green record CASE_OR_RED_GREEN_REF names instead of running a check.",
    )
    red_green.add_argument(
        "--evidence", metavar="PATH", help="With --show, read a path from the evidence_files list."
    )
    red_green.add_argument(
        "--offset", type=int, help="With --evidence, the byte offset to read from (default 0)."
    )
    red_green.add_argument(
        "--limit",
        type=int,
        help=f"With --evidence, the bytes to read (default {DEFAULT_EVIDENCE_LIMIT}, "
        f"maximum {MAX_RED_GREEN_EVIDENCE_BYTES}).",
    )
    CommandRegistry.handler(red_green, _red_green)


def register_cases(registry: CommandRegistry) -> None:
    cases = registry.group(
        "case",
        help_text="Find, draft, check and freeze reusable benchmark cases.",
        audiences=("agent",),
    )
    _register_suggestions(cases)
    _register_draft(cases)
    check = cases.add(
        "check",
        help_text="Check a case folder, its source range, starting snapshot, rubric files and "
        "verifier and metric commands without running them.",
        audiences=("agent",),
        skills=("create-case",),
        scenario="A drafted or edited case folder needs checking before its red/green check.",
    )
    check.add_argument("path", type=Path, metavar="CASE")
    registry.handler(check, _check)
    _register_red_green(cases)
    freeze = cases.add(
        "freeze",
        help_text="Freeze a red/green-checked case folder into an immutable case.",
        audiences=("agent",),
        skills=("create-case",),
        scenario="The red/green check passed and the user approved the case.",
    )
    freeze.add_argument("path", type=Path, metavar="CASE")
    registry.handler(freeze, _freeze)
    show = cases.add(
        "show",
        help_text="List the workspace's case folders with their frozen IDs, or show a frozen case.",
        audiences=("agent",),
        skills=("create-case", "create-bench", "run-baseline"),
        scenario="A case needs reading back, for example to name it in a bench.",
    )
    show.add_argument("reference", nargs="?", metavar="CASE")
    registry.handler(show, _show)
