import argparse
from pathlib import Path

from pydantic import JsonValue

from dryheave.catalog_cli import logs_root
from dryheave.commands import CommandRegistry
from dryheave.errors import ConflictError
from dryheave.filesystem import atomic_write, free_path, read_bytes
from dryheave.log_catalog import (
    TriageEvidence,
    VoiceEvidence,
    read_catalog,
    set_for,
    voice_for,
)
from dryheave.log_sets import sampling_warnings
from dryheave.serialization import canonical_json, parse_model
from dryheave.storage import ObjectStore
from dryheave.voice_evidence import (
    delete_voice,
    resolve_voice_name,
    save_voice,
    save_voice_without_catalog,
    show_voice,
    voice_and_triage,
)
from dryheave.voices import Voice, voice_alias
from dryheave.workspace_git import checkpoint
from dryheave.workspaces import Workspace, initialized_workspace


def _truncation_warnings(evidence: VoiceEvidence) -> list[JsonValue]:
    if evidence.omitted_candidates == 0:
        return []
    return [
        (
            f"Evidence lists {len(evidence.candidates)} of {evidence.genuine} genuine "
            f"candidates; {evidence.omitted_candidates} were left out and are counted but "
            "not listed. Pick a narrower set to inspect them."
        )
    ]


def _shortfall_warnings(evidence: VoiceEvidence) -> list[JsonValue]:
    if evidence.sufficient:
        return []
    coverage = "; ".join(f"{item.session_id}: {item.genuine}" for item in evidence.sessions)
    return [
        (
            f"Evidence below threshold: {evidence.genuine} genuine user messages from "
            f"{evidence.user_events} user-role events, against a threshold of {evidence.threshold}. "
            f"Genuine messages per session in the set ({len(evidence.sessions)} in the set): "
            f"{coverage}. Name the sessions this voice was drawn from and add more varied "
            "sessions with logs pick NAME FILE [FILE ...] --agent AGENT. "
            "Report the shortfall and do not assert voice traits the retained excerpts do not show."
        )
    ]


def _warnings(evidence: VoiceEvidence | None, triage: TriageEvidence | None) -> list[JsonValue]:
    measured = (
        [] if evidence is None else _shortfall_warnings(evidence) + _truncation_warnings(evidence)
    )
    return measured + (sampling_warnings(triage) if triage else [])


def _free_voice_path(workspace: Workspace, name: str) -> Path:
    return free_path(workspace.voices_dir, name, ".json")


def _draft(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    workspace = initialized_workspace()
    catalog = read_catalog(workspace.path("logs"))
    log_set = set_for(catalog, args.set)
    name = resolve_voice_name(catalog, args.name)
    if args.name is not None and name in catalog.voices:
        raise ConflictError(f"A voice named {name!r} already exists; choose another --name.")
    draft = Voice(
        name=name,
        instructions="",
        disclosure_policy="",
        unknown_answer_policy="",
        set_id=log_set.identifier,
    )
    path = args.out or _free_voice_path(workspace, name)
    atomic_write(path.absolute(), draft.model_dump_json(indent=2).encode() + b"\n", replace=False)
    evidence, triage = voice_and_triage(store, catalog, log_set)
    return {
        "path": str(path),
        "name": name,
        "revision": catalog.revision,
        "set_id": log_set.identifier,
        "evidence": evidence.model_dump(mode="json"),
        "warnings": _warnings(evidence, triage),
        "triage": triage.model_dump(mode="json"),
        "next": "Use dryheave-create-voice to curate policies, exact user excerpts and safety_review, then voice save PATH --expect-revision REVISION; give NAME before PATH to save it under another name.",
    }


def _save(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    voice = parse_model(read_bytes(args.path, limit=1024 * 1024), Voice)
    if args.name is not None:
        voice = parse_model(canonical_json(voice.model_copy(update={"name": args.name})), Voice)
    if args.no_workspace:
        identifier = save_voice_without_catalog(store, voice)
        return {"name": voice.name, "id": identifier, "alias": voice_alias(voice.name)}
    workspace = initialized_workspace()
    catalog = save_voice(
        store, workspace.path("logs"), voice, expected_revision=args.expect_revision
    )
    name = voice.name
    record = catalog.voices[name]
    return checkpoint(workspace, f"voice: save {name}", (args.path,)) | {
        "revision": catalog.revision,
        "name": name,
        "id": record.voice_id,
        "alias": voice_alias(name),
        "evidence": record.evidence.model_dump(mode="json") if record.evidence else None,
        "warnings": _warnings(record.evidence, record.triage),
        "triage": record.triage.model_dump(mode="json") if record.triage else None,
    }


def _delete(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    catalog, record, alias_removed = delete_voice(
        store, logs_root(), args.name, expected_revision=args.expect_revision
    )
    alias = voice_alias(record.name)
    alias_note = (
        f"Its {alias} alias was removed."
        if alias_removed
        else f"The {alias} alias points at another voice and was kept."
    )
    return {
        "revision": catalog.revision,
        "name": record.name,
        "id": record.voice_id,
        "deleted": True,
        "alias_removed": alias_removed,
        "next": f"The catalog entry was removed. {alias_note} The frozen voice object {record.voice_id} stays in the store, so every case and bench that froze it keeps its original behavior. Curate a replacement with voice draft --set NAME_OR_ID --name NEW_NAME.",
    }


def _show(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    catalog = read_catalog(logs_root())
    if args.name is None:
        return {
            "revision": catalog.revision,
            "voices": [item.model_dump(mode="json") for item in catalog.voices.values()],
        }
    result = show_voice(store, catalog, args.name)
    record = voice_for(catalog, args.name)
    result["warnings"] = _warnings(record.evidence, record.triage)
    return result


def register_voices(registry: CommandRegistry) -> None:
    voice = registry.group(
        "voice",
        help_text="Curate a reusable voice from your actual user messages.",
        audiences=("agent",),
    )
    draft = voice.add(
        "draft",
        help_text="Draft a voice file from a set's user messages.",
        audiences=("agent",),
        skills=("create-voice",),
        scenario="The user wants the simulated user to sound like them, drawn from a picked set.",
    )
    draft.add_argument("--set", required=True)
    draft.add_argument("--name")
    draft.add_argument("--out", type=Path)
    registry.handler(draft, _draft)
    save = voice.add(
        "save",
        help_text="Freeze a reviewed voice file and record it in the catalog.",
        audiences=("agent",),
        skills=("create-voice",),
        scenario="The user approved a drafted or hand-written voice file.",
    )
    save.add_argument("name", nargs="?")
    save.add_argument("path", type=Path)
    target = save.add_mutually_exclusive_group(required=True)
    target.add_argument("--expect-revision", type=int)
    target.add_argument(
        "--no-workspace",
        action="store_true",
        help="Save a hand-written voice without a set as the voice/NAME alias only.",
    )
    registry.handler(save, _save)
    show = voice.add(
        "show",
        help_text="List the workspace's saved voices, or show one.",
        audiences=("agent",),
        skills=("create-voice",),
        scenario="The user asks which voices exist, or a saved voice needs reading back before "
        "it is reused or replaced.",
    )
    show.add_argument("name", nargs="?", metavar="NAME")
    registry.handler(show, _show)
    delete = voice.add(
        "delete",
        help_text="Discard a catalog voice entry and its alias; the frozen voice is retained.",
        audiences=("agent",),
        skills=("create-voice",),
        scenario="The user no longer wants a saved voice offered for new cases.",
    )
    delete.add_argument("name")
    delete.add_argument("--expect-revision", type=int, required=True)
    registry.handler(delete, _delete)
