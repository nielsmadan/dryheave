import argparse
import os
from pathlib import Path
from uuid import uuid4

from pydantic import JsonValue

from dryheave.cases import load_frozen_case
from dryheave.commands import CommandRegistry
from dryheave.journals import RunStore
from dryheave.log_catalog import read_catalog, voice_ids
from dryheave.replay import ReplayOverrides, render_replay, replay_attempt
from dryheave.runner_state import ExecutionJournal
from dryheave.storage import ObjectStore
from dryheave.transcript import load_material, render_lanes, review_lanes, run_refs
from dryheave.transcript_models import RunTranscript
from dryheave.voices import load_frozen_voice, resolve_voice_id
from dryheave.workspaces import Workspace


def _transcript(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    execution = ExecutionJournal(RunStore(store.root).inspect(args.run_id))
    attempts = (args.attempt,) if args.attempt else tuple(execution.attempts)
    events = execution.journal.events
    transcript = RunTranscript(
        run_id=execution.journal.metadata.run_id,
        attempts=tuple(
            review_lanes(load_material(store, run_refs(store, execution, attempt_id), events))
            for attempt_id in attempts
        ),
    )
    if args.json:
        return transcript.model_dump(mode="json")
    if not transcript.attempts:
        return {"text": f"Run {transcript.run_id} has no attempts yet."}
    return {"text": "\n\n".join(render_lanes(item) for item in transcript.attempts)}


def _voice(store: ObjectStore, workspace: Workspace | None, reference: str) -> str:
    voices = voice_ids(read_catalog(workspace.path("logs"))) if workspace else {}
    return resolve_voice_id(store, reference, voices)


def _overrides(args: argparse.Namespace, store: ObjectStore) -> ReplayOverrides:
    voice_id = _voice(store, args.benchmark_workspace, args.voice) if args.voice else None
    case_id = store.resolve(args.case) if args.case else None
    return ReplayOverrides(
        voice_id=voice_id,
        voice=load_frozen_voice(store, voice_id) if voice_id else None,
        case_id=case_id,
        case=load_frozen_case(store, case_id).case if case_id else None,
    )


def _default_replay(workspace: Workspace | None) -> Path:
    identifier = uuid4().hex[:12]
    if workspace is None:
        return Path.cwd() / f"replay-{identifier}"
    return workspace.replays_dir / identifier


def _replay(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    workspace = args.benchmark_workspace
    out = args.out or _default_replay(workspace)
    report = replay_attempt(
        store,
        args.run_id,
        args.attempt,
        call_id=args.call,
        overrides=_overrides(args, store),
        out=out,
        inherited=os.environ,
    )
    if args.json:
        return report.model_dump(mode="json")
    return {"text": render_replay(report)}


def register_transcript(registry: CommandRegistry) -> None:
    transcript = registry.add(
        "transcript",
        help_text="Print an attempt's conversation, what happened behind the scenes, and the "
        "gaps left at the end; reads the run without taking its lock.",
        audiences=("agent",),
        skills=("run-baseline", "explain-results"),
        scenario="A baseline run finished and the case needs checking against what happened, "
        "or the user asks why an attempt passed or failed.",
    )
    transcript.add_argument("run_id", metavar="RUN", help="Run ID.")
    transcript.add_argument("--attempt", help="Only this attempt (default: every attempt).")
    registry.handler(transcript, _transcript)
    replay = registry.add(
        "replay",
        help_text="Re-send stored simulated user or done-check judge requests of an attempt, optionally with "
        "another voice or case, and show old output next to new. Writes only to --out.",
        audiences=("agent",),
        skills=("run-baseline",),
        scenario="A baseline transcript shows the simulated user or judge misbehaving, and a "
        "changed voice or case needs trying without a new run.",
    )
    replay.add_argument("run_id", metavar="RUN", help="Run ID.")
    replay.add_argument("--attempt", required=True, help="Attempt whose calls are re-sent.")
    selection = replay.add_mutually_exclusive_group(required=True)
    selection.add_argument(
        "--call", help="One simulated user (c-…) or done-check judge (j-…) call ID."
    )
    selection.add_argument(
        "--all-simulated-user",
        action="store_true",
        help="Every simulated user call of the attempt.",
    )
    replay.add_argument(
        "--voice",
        help="Voice name, voice ID or voice/NAME alias that replaces the simulated user's voice.",
    )
    replay.add_argument(
        "--case",
        help="Case ID or alias whose criteria replace the stored ones (done-check judge: criterion checks).",
    )
    replay.add_argument(
        "--out",
        type=Path,
        help="New output directory (default: replays/<id> in a workspace, else ./replay-<id>); "
        "must not exist and must be outside the store.",
    )
    registry.handler(replay, _replay)
