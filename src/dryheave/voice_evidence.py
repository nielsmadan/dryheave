from collections.abc import Iterator
from pathlib import Path
from statistics import median_low

from pydantic import JsonValue

from dryheave.errors import ConflictError, InputError
from dryheave.log_catalog import (
    MAX_VOICE_CANDIDATES,
    MAX_VOICE_EVIDENCE_EVENTS,
    VOICE_PREVIEW_LIMIT,
    ExcludedUserEvent,
    LogCatalog,
    LogSet,
    SessionEvidence,
    TriageEvidence,
    UserMessageProfile,
    VoiceCandidate,
    VoiceEvidence,
    VoiceRecord,
    edit_catalog,
    save_catalog,
    set_for,
    voice_for,
)
from dryheave.log_sets import triage_evidence
from dryheave.logs.base import EvidenceExcerpt, LogEvent, Session, recorded_cwd
from dryheave.logs.user_events import Classification, InjectionReason, classify_user_event
from dryheave.models import ObjectKind, checked_name
from dryheave.storage import ObjectStore
from dryheave.voices import Voice, check_voice, freeze_voice, load_frozen_voice, voice_alias

MAX_VOICE_EXAMPLES = 32
VOICE_EVIDENCE_THRESHOLD = 8
DEFAULT_VOICE_NAME = "default"


def verify_voice(log_set: LogSet, examples: tuple[EvidenceExcerpt, ...]) -> None:
    if not examples or len(examples) > MAX_VOICE_EXAMPLES:
        raise InputError("Log-derived voices require 1-32 reviewed actual user excerpts.")
    if any(item.session_id not in log_set.session_ids for item in examples):
        raise InputError("Voice example is outside the set's imported sessions.")


def classified_user_events(
    session: Session,
) -> Iterator[tuple[LogEvent, Classification, tuple[InjectionReason, ...], str]]:
    for event in session.events:
        if event.kind == "user":
            classification, reasons, remainder = classify_user_event(event.text)
            yield event, classification, reasons, remainder


def _profile(counts: dict[str, int], lengths: list[int]) -> UserMessageProfile:
    return UserMessageProfile(
        user_events=sum(counts.values()),
        genuine=counts["genuine"],
        harness_injected=counts["harness_injected"],
        unclassified=counts["unclassified"],
        genuine_characters=sum(lengths),
        median_genuine_characters=median_low(lengths) if lengths else 0,
    )


def user_message_profile(session: Session) -> UserMessageProfile:
    counts = {"genuine": 0, "harness_injected": 0, "unclassified": 0}
    lengths: list[int] = []
    for _, classification, _, remainder in classified_user_events(session):
        counts[classification] += 1
        if classification == "genuine":
            lengths.append(len(remainder))
    return _profile(counts, lengths)


def _loaded(store: ObjectStore, log_set: LogSet) -> Iterator[tuple[str, Session]]:
    for identifier in log_set.session_ids:
        yield identifier, store.load(identifier, Session, kind=ObjectKind.SESSION)


def voice_evidence(store: ObjectStore, log_set: LogSet) -> VoiceEvidence:
    return _voice_evidence(_loaded(store, log_set))


def voice_and_triage(
    store: ObjectStore, catalog: LogCatalog, log_set: LogSet
) -> tuple[VoiceEvidence, TriageEvidence]:
    repositories: dict[str, str | None] = {}

    def remembered() -> Iterator[tuple[str, Session]]:
        for identifier, session in _loaded(store, log_set):
            repositories[identifier] = recorded_cwd(session)
            yield identifier, session

    evidence = _voice_evidence(remembered())
    return evidence, triage_evidence(store, catalog, log_set, repositories)


def _voice_evidence(loaded: Iterator[tuple[str, Session]]) -> VoiceEvidence:
    candidates: list[VoiceCandidate] = []
    excluded: list[ExcludedUserEvent] = []
    sessions: list[SessionEvidence] = []
    for identifier, session in loaded:
        counts = {"genuine": 0, "harness_injected": 0, "unclassified": 0}
        lengths: list[int] = []
        for event, classification, reasons, remainder in classified_user_events(session):
            counts[classification] += 1
            if classification == "genuine":
                lengths.append(len(remainder))
                if len(candidates) < MAX_VOICE_CANDIDATES:
                    candidates.append(
                        VoiceCandidate(
                            session_id=identifier,
                            event_id=event.event_id,
                            characters=len(remainder),
                            preview=" ".join(remainder.split())[:VOICE_PREVIEW_LIMIT],
                        )
                    )
            elif len(excluded) < MAX_VOICE_EVIDENCE_EVENTS:
                excluded.append(
                    ExcludedUserEvent(
                        session_id=identifier,
                        event_id=event.event_id,
                        classification=classification,
                        reasons=reasons,
                    )
                )
        sessions.append(
            SessionEvidence(session_id=identifier, **_profile(counts, lengths).model_dump())
        )
    genuine = sum(item.genuine for item in sessions)
    listed = sum(item.harness_injected + item.unclassified for item in sessions)
    return VoiceEvidence(
        threshold=VOICE_EVIDENCE_THRESHOLD,
        user_events=genuine + listed,
        genuine=genuine,
        harness_injected=sum(item.harness_injected for item in sessions),
        unclassified=sum(item.unclassified for item in sessions),
        sufficient=genuine >= VOICE_EVIDENCE_THRESHOLD,
        candidates=tuple(candidates),
        excluded=tuple(excluded),
        sessions=tuple(sessions),
        truncated=len(candidates) < genuine or len(excluded) < listed,
        omitted_candidates=genuine - len(candidates),
    )


def resolve_voice_name(catalog: LogCatalog, name: str | None) -> str:
    if name is not None:
        return checked_name("Voice name", name)
    if DEFAULT_VOICE_NAME in catalog.voices:
        raise InputError(
            f"A voice named {DEFAULT_VOICE_NAME} already exists; name this voice explicitly."
        )
    return DEFAULT_VOICE_NAME


def save_voice(
    store: ObjectStore, root: Path, voice: Voice, *, expected_revision: int
) -> LogCatalog:
    with edit_catalog(root, expected_revision) as catalog:
        if voice.name in catalog.voices:
            raise ConflictError("Voice name already exists; preserve it and choose a new name.")
        if voice.set_id is None:
            raise InputError("Name the set this voice was drawn from in set_id; see voice draft.")
        log_set = set_for(catalog, voice.set_id)
        check_voice(voice)
        verify_voice(log_set, voice.examples)
        identifier = freeze_voice(store, voice, replace_alias=False)
        evidence, triage = voice_and_triage(store, catalog, log_set)
        record = VoiceRecord(name=voice.name, voice_id=identifier, evidence=evidence, triage=triage)
        return save_catalog(
            root, catalog.model_copy(update={"voices": catalog.voices | {voice.name: record}})
        )


def save_voice_without_catalog(store: ObjectStore, voice: Voice) -> str:
    if voice.set_id is not None:
        raise InputError("A voice drawn from a set is saved in its workspace; drop --no-workspace.")
    return freeze_voice(store, voice, replace_alias=False)


def delete_voice(
    store: ObjectStore, root: Path, name: str, *, expected_revision: int
) -> tuple[LogCatalog, VoiceRecord, bool]:
    with edit_catalog(root, expected_revision) as catalog:
        record = catalog.voices.get(name)
        if record is None:
            raise InputError("Unknown voice; list the voices with voice show.")
        alias_removed = store.aliases().get(voice_alias(name)) == record.voice_id
        if alias_removed:
            store.delete_alias(voice_alias(name))
        remaining = {key: item for key, item in catalog.voices.items() if key != name}
        saved = save_catalog(root, catalog.model_copy(update={"voices": remaining}))
        return saved, record, alias_removed


def show_voice(store: ObjectStore, catalog: LogCatalog, reference: str) -> dict[str, JsonValue]:
    record = voice_for(catalog, reference)
    return {
        "name": record.name,
        "id": record.voice_id,
        "voice": load_frozen_voice(store, record.voice_id).model_dump(mode="json"),
        "evidence": record.evidence.model_dump(mode="json") if record.evidence else None,
        "triage": record.triage.model_dump(mode="json") if record.triage else None,
        "revision": catalog.revision,
    }
