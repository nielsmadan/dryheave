import argparse
from pathlib import Path

from pydantic import JsonValue

from dryheave.catalog_cli import expected_revision, import_limits, logs_root
from dryheave.commands import CommandGroup, CommandRegistry
from dryheave.commits import session_starting_commit
from dryheave.commits_cli import register_commit_commands
from dryheave.errors import InputError
from dryheave.log_catalog import read_catalog, set_for
from dryheave.log_sets import (
    EvidenceQuery,
    LogSetInputs,
    MetadataQuery,
    evidence_page,
    metadata_page,
    pick_logs,
    record_triage,
    sampling_warnings,
    triage_decision,
    triage_evidence,
)
from dryheave.logs.base import Session, candidates, recorded_cwd
from dryheave.logs.service import AGENT_CHOICES, discover_sources, import_session, parser_for
from dryheave.models import AgentKind, ObjectKind
from dryheave.storage import ObjectStore
from dryheave.voice_evidence import user_message_profile

EVENT_KINDS = ("all", "user", "assistant", "tool_call", "tool_result", "lifecycle")


def _scan(args: argparse.Namespace) -> dict[str, JsonValue]:
    limits = import_limits(args)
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
        "starting_commits": "Each session reports the working directory and starting commit its log recorded; both are null when the log records neither, and neither is inferred. A commit whose parent equals a recorded starting_commit was produced from that session's starting state; logs find-commits --repo PATH joins that way.",
        "next": "Pick several varied sessions with logs pick NAME FILE [FILE ...] --agent AGENT; one session rarely holds enough genuine user writing for a voice. A single log can still be imported with logs find --file PATH --agent AGENT.",
    }


def _find(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    if args.root is not None:
        return _scan(args)
    identifier = import_session(store, args.file, AgentKind(args.agent), import_limits(args))
    return {
        "id": identifier,
        "next": f"Create a case draft with case draft {identifier} --repo PATH --commit FULL_SHA --out CASE_FOLDER.",
    }


def _pick(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    root = logs_root()
    catalog = pick_logs(
        store,
        root,
        args.name,
        LogSetInputs(
            paths=tuple(args.files),
            sessions=tuple(args.session),
            agent=AgentKind(args.agent) if args.agent else None,
            limits=import_limits(args),
        ),
        expected_revision=expected_revision(args, root),
    )
    log_set = catalog.sets[args.name]
    return {
        "set": log_set.model_dump(mode="json"),
        "id": log_set.identifier,
        "revision": catalog.revision,
        "next": f"Read the set with logs show {args.name}, then build a voice with dryheave-create-voice or a case with dryheave-create-case.",
    }


def _session(store: ObjectStore, reference: str) -> dict[str, JsonValue]:
    session = store.load(reference, Session, kind=ObjectKind.SESSION)
    return {
        "id": store.resolve(reference),
        "session": session.model_dump(mode="json"),
        "candidates": [item.model_dump(mode="json") for item in candidates(session)],
    }


def _sets() -> dict[str, JsonValue]:
    catalog = read_catalog(logs_root())
    return {
        "revision": catalog.revision,
        "sets": [
            {"name": item.name, "id": item.identifier, "sessions": len(item.session_ids)}
            for item in catalog.sets.values()
        ],
    }


def _set(store: ObjectStore, reference: str) -> dict[str, JsonValue]:
    catalog = read_catalog(logs_root())
    log_set = set_for(catalog, reference)
    rows: dict[str, dict[str, JsonValue]] = {}
    for identifier in log_set.session_ids:
        session = store.load(identifier, Session, kind=ObjectKind.SESSION)
        rows[identifier] = {
            "id": identifier,
            "agent": session.agent.value,
            "events": len(session.events),
            "source_id": session.source_id,
            "repository": recorded_cwd(session),
            "warnings": [item.model_dump(mode="json") for item in session.warnings[:20]],
            "warning_count": len(session.warnings),
            "metadata_command": f"dryheave logs read {log_set.identifier} --session {identifier} --kind metadata --json",
        }
    repositories = {
        identifier: repository if isinstance(repository := row["repository"], str) else None
        for identifier, row in rows.items()
    }
    triage = triage_evidence(store, catalog, log_set, repositories)
    decided = {item.session_id: item.model_dump(mode="json") for item in triage.entries}
    sessions: list[JsonValue] = [
        row | {"triage": decided.get(identifier)} for identifier, row in rows.items()
    ]
    return {
        "revision": catalog.revision,
        "id": log_set.identifier,
        "set": log_set.model_dump(mode="json"),
        "sessions": sessions,
        "triage": triage.model_dump(mode="json"),
        "warnings": [*sampling_warnings(triage)],
    }


def _show(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    if args.session is not None:
        if args.set is not None:
            raise InputError("Name a set or give --session, not both.")
        return _session(store, args.session)
    return _sets() if args.set is None else _set(store, args.set)


def _read(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    log_set = set_for(read_catalog(logs_root()), args.set)
    if args.kind == "metadata":
        if args.event is not None:
            raise InputError("--event reads one event; --kind metadata reads session metadata.")
        return metadata_page(
            store,
            log_set,
            args.session,
            MetadataQuery(key=args.key, text_offset=args.text_offset, text_limit=args.text_limit),
        )
    if args.key is not None:
        raise InputError("--key reads one metadata key; use it with --kind metadata.")
    return evidence_page(
        store,
        log_set,
        args.session,
        EvidenceQuery(
            offset=args.offset,
            limit=args.limit,
            text_offset=args.text_offset,
            text_limit=args.text_limit,
            kind=args.kind,
            event_id=args.event,
        ),
    )


def _triage(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    root = logs_root()
    catalog = record_triage(
        store,
        root,
        args.set,
        triage_decision(
            store.resolve(args.session),
            args.kind,
            args.grade,
            chosen=args.decision == "chosen",
            reason=args.reason,
        ),
        expected_revision=args.expect_revision,
    )
    log_set = set_for(catalog, args.set)
    triage = triage_evidence(store, catalog, log_set)
    return {
        "revision": catalog.revision,
        "id": log_set.identifier,
        "name": log_set.name,
        "triage": triage.model_dump(mode="json"),
        "warnings": [*sampling_warnings(triage)],
        "next": "Triage every examined session, then derive the voice from the chosen ones with dryheave-create-voice.",
    }


def _limit_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--max-bytes", type=int, default=16 * 1024 * 1024)
    parser.add_argument("--max-events", type=int, default=20000)


def _register_find(logs: CommandGroup, registry: CommandRegistry) -> None:
    find = logs.add(
        "find",
        help_text="List a log folder's sessions ranked by genuine user writing (--root), or "
        "import one log (--file).",
        audiences=("agent",),
        skills=("create-voice", "create-case"),
        scenario="The user wants a voice or a case from their own past sessions and their "
        "agent's log folder needs searching.",
    )
    find.add_argument("--agent", choices=AGENT_CHOICES, required=True)
    source = find.add_mutually_exclusive_group(required=True)
    source.add_argument("--root", type=Path, help="Log folder to scan.")
    source.add_argument(
        "--file",
        type=Path,
        help="One log to import into the store as a session (unlike --root, this writes).",
    )
    _limit_arguments(find)
    registry.handler(find, _find)
    pick = logs.add(
        "pick",
        help_text="Save chosen logs or imported sessions as a named, immutable set.",
        audiences=("agent",),
        skills=("create-voice", "create-case"),
        scenario="The user chose which sessions a voice or a suggested case should come from.",
    )
    pick.add_argument("name")
    pick.add_argument("files", type=Path, nargs="*")
    pick.add_argument("--session", action="append", default=[])
    pick.add_argument("--agent", choices=AGENT_CHOICES)
    _limit_arguments(pick)
    pick.add_argument("--expect-revision", type=int)
    registry.handler(pick, _pick)


def register_logs(registry: CommandRegistry) -> None:
    logs = registry.group(
        "logs",
        help_text="Find, pick and read your past coding-agent sessions.",
        audiences=("agent",),
    )
    _register_find(logs, registry)
    show = logs.add(
        "show",
        help_text="List the sets, show one set with its sessions and triage, or show one "
        "imported session (--session).",
        audiences=("agent",),
        skills=("create-voice", "create-case"),
        scenario="A picked set or an imported session needs reading back before triage, a "
        "voice draft or a suggestion.",
    )
    show.add_argument("set", nargs="?", metavar="SET")
    show.add_argument("--session", help="Imported session ID or alias.")
    registry.handler(show, _show)
    read = logs.add(
        "read",
        help_text="Page a set session's events, actual user messages and tool context, or its "
        "recorded metadata (--kind metadata).",
        audiences=("agent",),
        skills=("create-voice", "create-case"),
        scenario="The user's own words, requests or recorded starting commit need reading from "
        "a picked set.",
    )
    read.add_argument("set", metavar="SET")
    read.add_argument("--session", required=True)
    read.add_argument(
        "--kind",
        choices=[*EVENT_KINDS, "metadata"],
        default="all",
        help="Event kind to page, or metadata for the session's recorded metadata.",
    )
    read.add_argument("--offset", type=int, default=0)
    read.add_argument("--limit", type=int, default=20)
    read.add_argument("--event")
    read.add_argument("--key", help="With --kind metadata, read one metadata key.")
    read.add_argument("--text-offset", type=int, default=0)
    read.add_argument("--text-limit", type=int, default=4000)
    registry.handler(read, _read)
    triage = logs.add(
        "triage",
        help_text="Record one set session's judged kind and a chosen/rejected sampling decision.",
        audiences=("agent",),
        skills=("create-voice",),
        scenario="A session in the set was examined and the voice's sampling frame needs it "
        "recorded as chosen or rejected.",
    )
    triage.add_argument("set", metavar="SET")
    triage.add_argument("--session", required=True)
    triage.add_argument(
        "--kind",
        choices=["config_change", "feature", "bugfix", "extraneous"],
        required=True,
        help="What kind of work the session is.",
    )
    triage.add_argument(
        "--grade",
        choices=["small", "medium", "large", "easy", "hard"],
        help="The session's size (small, medium, large) or difficulty (easy, hard).",
    )
    triage.add_argument("--decision", choices=["chosen", "rejected"], required=True)
    triage.add_argument("--reason", required=True)
    triage.add_argument("--expect-revision", type=int, required=True)
    registry.handler(triage, _triage)
    register_commit_commands(logs, registry)
