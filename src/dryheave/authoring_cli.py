import argparse
import json
import shlex
from itertools import count
from pathlib import Path

from pydantic import JsonValue, TypeAdapter, ValidationError

from dryheave.authoring_catalog import read_catalog, voice_ids
from dryheave.bench import JUDGE_BUDGET, claude_role_recipe, parse_role
from dryheave.case_file import CASE_FILE, PATCH_FILE_LIMIT, SOURCE_FILE, case_root
from dryheave.cases import (
    check_case_folder,
    draft_case,
    load_frozen_case,
    write_draft,
)
from dryheave.commands import CommandRegistry
from dryheave.commits import session_starting_commit
from dryheave.commits_cli import register_commit_survey
from dryheave.errors import CancelledError, ConflictError, InputError, NotFoundError
from dryheave.filesystem import atomic_write, read_bytes
from dryheave.logs.base import ImportLimits, Session, candidates
from dryheave.logs.service import AGENT_CHOICES, discover_sources, import_session, parser_for
from dryheave.mining import user_message_profile
from dryheave.mining_cli import (
    FROZEN_NEXT,
    red_green_next,
    register_mining,
    register_mining_collection,
)
from dryheave.models import AgentKind, Name, ObjectKind, StrictModel
from dryheave.red_green import (
    case_name,
    freeze_case,
    load_red_green,
    load_red_green_evidence,
    red_green_alias,
    run_red_green,
)
from dryheave.red_green_models import RedGreenRecord
from dryheave.repositories import capture_repository
from dryheave.storage import ObjectStore
from dryheave.workspace_git import case_alias, case_paths, checkpoint
from dryheave.workspaces import Workspace

MAX_RED_GREEN_EVIDENCE_BYTES = 65536
NAME = TypeAdapter(Name)


def _write(path: Path, model: StrictModel) -> None:
    atomic_write(
        path.absolute(),
        (json.dumps(model.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n").encode(),
        replace=False,
    )


def _limits(args: argparse.Namespace) -> ImportLimits:
    return ImportLimits(max_bytes=args.max_bytes, max_events=args.max_events)


def _scan(args: argparse.Namespace, _store: ObjectStore) -> dict[str, JsonValue]:
    limits = _limits(args)
    agent = AgentKind(args.agent)
    parser = parser_for(agent)
    ranked: list[tuple[tuple[int, int, str], JsonValue]] = []
    for path in discover_sources(agent, args.root, limits):
        session = parser(path, limits)
        profile = user_message_profile(session)
        scanned = session_starting_commit(path, session)
        ranked.append(
            (
                (-profile.genuine, -profile.genuine_characters, str(path)),
                {
                    "path": str(path),
                    "source_id": session.source_id,
                    "source_version": session.source_version,
                    "events": len(session.events),
                    "cwd": scanned.cwd,
                    "starting_commit": scanned.starting_commit,
                    "user_messages": profile.model_dump(mode="json"),
                    "warnings": [item.model_dump(mode="json") for item in session.warnings],
                    "candidates": [item.model_dump(mode="json") for item in candidates(session)],
                },
            )
        )
    return {
        "sessions": [session for _, session in sorted(ranked, key=lambda item: item[0])],
        "ranking": "Sessions are ordered by genuine user messages, then by their total genuine characters; short filler such as continue leaves a session near the bottom.",
        "starting_commits": "Each session reports the working directory and starting commit its log recorded; both are null when the log records neither, and neither is inferred. A commit whose parent equals a recorded starting_commit was produced from that session's starting state; collect survey --repo PATH joins that way.",
        "next": "Select several varied sessions with collect select NAME FILE [FILE ...] --agent AGENT; one session rarely holds enough genuine user writing for a voice. A single log can still be imported with collect import PATH --agent AGENT.",
    }


def _import(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    identifier = import_session(store, args.path, AgentKind(args.agent), _limits(args))
    return {
        "id": identifier,
        "next": f"Create a case draft with case draft {identifier} --repo PATH --commit FULL_SHA --out CASE_FOLDER.",
    }


def _show(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    session = store.load(args.reference, Session, kind=ObjectKind.SESSION)
    return {
        "id": store.resolve(args.reference),
        "session": session.model_dump(mode="json"),
        "candidates": [item.model_dump(mode="json") for item in candidates(session)],
    }


def _is_name(value: str) -> bool:
    try:
        NAME.validate_python(value)
    except ValidationError:
        return False
    return True


def _draft_target(args: argparse.Namespace, workspace: Workspace | None, session: str) -> Path:
    if args.out is not None:
        return Path(args.out).absolute()
    if workspace is None:
        raise InputError("Supply --out FOLDER, or run inside a dryheave workspace.")
    if args.name:
        target = workspace.cases_dir / NAME.validate_python(args.name)
        if target.exists():
            raise ConflictError(f"{target} already exists; choose another --name.")
        return target
    stem = f"case-{session[:12]}"
    candidates = (
        workspace.cases_dir / (stem if number == 1 else f"{stem}-{number}") for number in count(1)
    )
    return next(path for path in candidates if not path.exists())


def _voices(workspace: Workspace | None) -> dict[str, str]:
    if workspace is None:
        return {}
    return voice_ids(read_catalog(workspace.path("authoring")))


def _draft_voice(args: argparse.Namespace, workspace: Workspace | None) -> str:
    if args.voice:
        return str(NAME.validate_python(args.voice))
    voices = sorted(_voices(workspace))
    if len(voices) == 1:
        return voices[0]
    known = f" Saved voices: {', '.join(voices)}." if voices else ""
    raise InputError(
        f"Supply --voice NAME: a saved voice name, a name with a voice/NAME alias, or a voice ID.{known}"
    )


def _draft(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    workspace: Workspace | None = args.benchmark_workspace
    target = _draft_target(args, workspace, store.resolve(args.reference))
    if not args.repo or not args.commit:
        raise InputError(
            "Supply --repo PATH and --commit FULL_SHA: a case starts from that snapshot."
        )
    voice = _draft_voice(args, workspace)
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
        "next": f"Write the phases, criteria and grading in {target / CASE_FILE} and record "
        f"where each criterion came from in {target / SOURCE_FILE}, then case validate {target}.",
    }


def _case_folder(path: Path, workspace: Workspace | None) -> Path:
    root = case_root(path)
    if workspace is None or (root / CASE_FILE).exists() or not _is_name(str(path)):
        return root
    named = workspace.cases_dir / str(path)
    return named if (named / CASE_FILE).exists() else root


def _validate(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    root = _case_folder(args.path, args.benchmark_workspace)
    frozen, _ = check_case_folder(store, root, _voices(args.benchmark_workspace))
    return {"valid": True, "next": red_green_next(frozen.case, str(root))}


def _freeze(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    workspace: Workspace | None = args.benchmark_workspace
    root = _case_folder(args.path, workspace)
    identifier = freeze_case(store, root, _voices(workspace), name=case_name(root))
    paths = case_paths(root) if workspace else ()
    committed = checkpoint(workspace, f"case: freeze {root.name}", paths)
    aliased = case_alias(store, workspace, root, identifier)
    return committed | {"id": identifier, "next": FROZEN_NEXT} | aliased


def _case_inspect(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    case = load_frozen_case(store, args.reference)
    return {"id": store.resolve(args.reference), "case": case.model_dump(mode="json")}


def _after_red_green(record: RedGreenRecord, identifier: str, root: Path) -> str:
    inspect = f"Inspect retained evidence with case red-green --show {identifier} --evidence PATH; "
    if record.flagged:
        return inspect + (
            "fix flagged criteria (met on red, the starting snapshot, or unmet on green, the "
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
    if args.show:
        if args.judge:
            raise InputError("--judge runs a red/green check; it cannot be used with --show.")
        return _red_green_show(args, store)
    if args.evidence:
        raise InputError("--evidence reads a retained red/green check; use it with --show.")
    workspace: Workspace | None = args.benchmark_workspace
    root = _case_folder(Path(args.target), workspace)
    judge = (
        claude_role_recipe(parse_role(args.judge), args.claude, JUDGE_BUDGET)
        if args.judge
        else None
    )
    try:
        identifier = run_red_green(store, root, _voices(workspace), judge=judge)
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
        limit = args.limit
        if not 1 <= limit <= MAX_RED_GREEN_EVIDENCE_BYTES or args.offset < 0:
            raise InputError("Evidence byte offset must be nonnegative and limit must be 1-65536.")
        end = min(len(content), args.offset + limit)
        result["evidence"] = {
            "path": args.evidence,
            "sha256": store.get(record.evidence_id).files[args.evidence],
            "bytes": len(content),
            "offset": args.offset,
            "text": content[args.offset : end].decode("utf-8", errors="replace"),
            "next_offset": end if end < len(content) else None,
            "truncated": args.offset > 0 or end < len(content),
        }
    return result


def register_authoring(registry: CommandRegistry) -> None:
    collection = registry.add(
        "collect", help_text="Discover and import bounded coding-agent log evidence."
    )
    commands = collection.add_subparsers(dest="collect_command", required=True)
    for name, handler in (("scan", _scan), ("import", _import)):
        parser = commands.add_parser(name)
        parser.add_argument("--agent", choices=AGENT_CHOICES, required=True)
        parser.add_argument("--max-bytes", type=int, default=16 * 1024 * 1024)
        parser.add_argument("--max-events", type=int, default=20000)
        if name == "scan":
            parser.add_argument("--root", type=Path, required=True)
        else:
            parser.add_argument("path", type=Path)
        registry.handler(parser, handler)
    register_commit_survey(registry, commands)
    show = commands.add_parser("show")
    show.add_argument("reference")
    registry.handler(show, _show)
    register_mining_collection(registry, commands)
    register_mining(registry)
    _register_cases(registry)


def _register_cases(registry: CommandRegistry) -> None:
    cases = registry.add("case", help_text="Curate, validate and freeze reusable benchmark cases.")
    commands = cases.add_subparsers(dest="case_command", required=True)
    draft = commands.add_parser("draft")
    draft.add_argument("reference")
    draft.add_argument("--repo", type=Path)
    draft.add_argument("--commit")
    draft.add_argument("--initial-patch", type=Path)
    draft.add_argument("--start", help="Starting user event ID.")
    draft.add_argument("--end", help="Last included event ID.")
    draft.add_argument(
        "--out",
        type=Path,
        help="Case folder to create (default inside a workspace: cases/NAME).",
    )
    draft.add_argument("--name", help="Case folder name under cases/ (default: case-<session>).")
    draft.add_argument(
        "--voice",
        help="Saved voice name, a name with a voice/NAME alias, or a voice ID (default: the workspace's only voice).",
    )
    registry.handler(draft, _draft)
    for name, handler in (("validate", _validate), ("freeze", _freeze)):
        parser = commands.add_parser(name)
        parser.add_argument("path", type=Path)
        registry.handler(parser, handler)
    inspect = commands.add_parser("inspect")
    inspect.add_argument("reference")
    registry.handler(inspect, _case_inspect)
    red_green = commands.add_parser(
        "red-green",
        help="Red/green check a case folder before freeze: every checked criterion on the "
        "starting snapshot and the solution patch. With --show, validate a retained check "
        "and inspect its evidence.",
    )
    red_green.add_argument("target", metavar="CASE_OR_RED_GREEN_REF")
    red_green.add_argument(
        "--judge",
        metavar="MODEL[@EFFORT]",
        help="Claude judge for criteria without a verifier; one call per side.",
    )
    red_green.add_argument("--claude", default="claude", help="Claude Code executable.")
    red_green.add_argument(
        "--show",
        action="store_true",
        help="Validate the red/green record CASE_OR_RED_GREEN_REF names instead of running a check.",
    )
    red_green.add_argument(
        "--evidence", metavar="PATH", help="With --show, read a path from the evidence_files list."
    )
    red_green.add_argument("--offset", type=int, default=0, help="Evidence byte offset.")
    red_green.add_argument(
        "--limit", type=int, default=4000, help="Evidence byte limit (maximum 65536)."
    )
    registry.handler(red_green, _red_green)
