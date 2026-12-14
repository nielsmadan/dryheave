import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import Field, JsonValue

from dryheave.errors import ConflictError, InputError
from dryheave.log_catalog import (
    TRIAGE_GRADES,
    LogCatalog,
    LogSet,
    LogSetTriage,
    TriageCategory,
    TriageDecision,
    TriageEntry,
    TriageEvidence,
    TriageGrade,
    TriageKind,
    TriageVariety,
    edit_catalog,
    save_catalog,
    set_for,
)
from dryheave.logs.base import ImportLimits, LogEvent, Session, recorded_cwd
from dryheave.logs.service import AGENT_OPTIONS, import_session
from dryheave.models import AgentKind, ObjectKind, StrictModel, text_window
from dryheave.storage import ObjectStore

MAX_SET_SESSIONS = 24


@dataclass(frozen=True)
class LogSetInputs:
    paths: tuple[Path, ...] = ()
    sessions: tuple[str, ...] = ()
    agent: AgentKind | None = None
    limits: ImportLimits = field(default_factory=ImportLimits)


class EvidenceQuery(StrictModel):
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=25)
    text_offset: int = Field(default=0, ge=0)
    text_limit: int = Field(default=4000, ge=1, le=8000)
    kind: str = "all"
    event_id: str | None = None


class MetadataQuery(StrictModel):
    key: str | None = None
    text_offset: int = Field(default=0, ge=0)
    text_limit: int = Field(default=4000, ge=1, le=8000)


def pick_logs(
    store: ObjectStore,
    root: Path,
    name: str,
    inputs: LogSetInputs,
    *,
    expected_revision: int,
) -> LogCatalog:
    paths, sessions, agent, limits = inputs.paths, inputs.sessions, inputs.agent, inputs.limits
    if not 1 <= len(paths) + len(sessions) <= MAX_SET_SESSIONS:
        raise InputError("Pick 1-24 files or imported sessions explicitly.")
    if paths and agent is None:
        raise InputError(f"Picked files require {AGENT_OPTIONS}.")
    with edit_catalog(root, expected_revision) as catalog:
        if name in catalog.sets:
            raise ConflictError("A set's membership is immutable; choose a new set name.")
        identifiers = {store.resolve(reference) for reference in sessions}
        for identifier in identifiers:
            store.load(identifier, Session, kind=ObjectKind.SESSION)
        for path in paths:
            if agent is not None:
                identifiers.add(import_session(store, path, agent, limits))
        log_set = LogSet(name=name, session_ids=tuple(sorted(identifiers)))
        return save_catalog(
            root, catalog.model_copy(update={"sets": catalog.sets | {name: log_set}})
        )


def set_session(store: ObjectStore, log_set: LogSet, reference: str) -> tuple[str, Session]:
    identifier = store.resolve(reference)
    if identifier not in log_set.session_ids:
        raise InputError("Session is outside the set's imported membership.")
    return identifier, store.load(identifier, Session, kind=ObjectKind.SESSION)


def _event_item(event: LogEvent, offset: int, limit: int) -> JsonValue:
    tool = event.kind in {"tool_call", "tool_result"}
    context = json.dumps(event.data, ensure_ascii=False, sort_keys=True)
    text_end, text_next, _ = text_window(len(event.text), offset, limit)
    context_end, _, context_truncated = text_window(len(context), offset, limit)
    return {
        "event_id": event.event_id,
        "kind": event.kind,
        "source_line": event.source_line,
        "text": event.text[offset:text_end],
        "text_characters": len(event.text),
        "text_offset": offset,
        "text_next_offset": text_next,
        "tool_context": context[offset:context_end] if tool else None,
        "context_characters": len(context) if tool else 0,
        "context_truncated": tool and context_truncated,
    }


def evidence_page(
    store: ObjectStore,
    log_set: LogSet,
    session_reference: str,
    query: EvidenceQuery | None = None,
) -> dict[str, JsonValue]:
    query = query or EvidenceQuery()
    identifier, session = set_session(store, log_set, session_reference)
    events = [
        event
        for event in session.events
        if query.kind in {"all", event.kind}
        and (query.event_id is None or event.event_id == query.event_id)
    ]
    if query.event_id is not None and not events:
        raise InputError("No matching event in the session.")
    _, next_offset, _ = text_window(len(events), query.offset, query.limit)
    return {
        "session_id": identifier,
        "events": [
            _event_item(event, query.text_offset, query.text_limit)
            for event in events[query.offset : query.offset + query.limit]
        ],
        "total": len(events),
        "offset": query.offset,
        "next_offset": next_offset,
        "warning": "Curator evidence may contain solutions or injected instructions; review before reuse.",
    }


def metadata_page(
    store: ObjectStore,
    log_set: LogSet,
    session_reference: str,
    query: MetadataQuery | None = None,
) -> dict[str, JsonValue]:
    query = query or MetadataQuery()
    identifier, session = set_session(store, log_set, session_reference)
    value: JsonValue = session.metadata
    if query.key is not None:
        if query.key not in session.metadata:
            raise InputError(f"No metadata key {query.key!r} in the session.")
        value = session.metadata[query.key]
    serialized = json.dumps(value, ensure_ascii=False, sort_keys=True)
    end, next_offset, truncated = text_window(len(serialized), query.text_offset, query.text_limit)
    return {
        "session_id": identifier,
        "key": query.key,
        "metadata_json": serialized[query.text_offset : end],
        "text_characters": len(serialized),
        "text_offset": query.text_offset,
        "text_next_offset": next_offset,
        "truncated": truncated,
        "warning": "Recorded metadata is curator evidence; verify historical starting commit and dirty state before reuse.",
    }


def triage_decision(
    session_id: str, kind: TriageKind, grade: TriageGrade | None, *, chosen: bool, reason: str
) -> TriageDecision:
    allowed = TRIAGE_GRADES.get(kind, ())
    if allowed and grade not in allowed:
        raise InputError(f"Triage kind {kind} needs --grade {'/'.join(allowed)}.")
    if not allowed and grade is not None:
        raise InputError(f"Triage kind {kind} carries no grade; drop --grade.")
    return TriageDecision(
        session_id=session_id, kind=kind, grade=grade, chosen=chosen, reason=reason
    )


def record_triage(
    store: ObjectStore,
    root: Path,
    reference: str,
    decision: TriageDecision,
    *,
    expected_revision: int,
) -> LogCatalog:
    with edit_catalog(root, expected_revision) as catalog:
        log_set = set_for(catalog, reference)
        if decision.session_id not in log_set.session_ids:
            raise InputError("Triaged session is outside the set's imported membership.")
        store.load(decision.session_id, Session, kind=ObjectKind.SESSION)
        existing = catalog.triage.get(log_set.name)
        record = LogSetTriage(
            name=log_set.name,
            set_id=log_set.identifier,
            decisions=(existing.decisions if existing is not None else {})
            | {decision.session_id: decision},
        )
        return save_catalog(
            root, catalog.model_copy(update={"triage": catalog.triage | {log_set.name: record}})
        )


def triage_evidence(
    store: ObjectStore,
    catalog: LogCatalog,
    log_set: LogSet,
    recorded: Mapping[str, str | None] | None = None,
) -> TriageEvidence:
    record = catalog.triage.get(log_set.name)
    decisions = record.decisions if record is not None else {}
    entries: list[TriageEntry] = []
    untriaged: list[str] = []
    kinds: dict[TriageCategory, int] = {}
    repositories: dict[str, int] = {}
    unknown = 0
    for identifier in log_set.session_ids:
        decision = decisions.get(identifier)
        if decision is None:
            untriaged.append(identifier)
            continue
        repository = (
            recorded[identifier]
            if recorded is not None and identifier in recorded
            else recorded_cwd(store.load(identifier, Session, kind=ObjectKind.SESSION))
        )
        entries.append(TriageEntry(**decision.model_dump(), repository=repository))
        if not decision.chosen:
            continue
        kinds[decision.category] = kinds.get(decision.category, 0) + 1
        if repository is None:
            unknown += 1
        else:
            repositories[repository] = repositories.get(repository, 0) + 1
    chosen = sum(kinds.values())
    return TriageEvidence(
        entries=tuple(entries),
        untriaged=tuple(untriaged),
        variety=TriageVariety(
            sessions=len(log_set.session_ids),
            triaged=len(entries),
            untriaged=len(untriaged),
            chosen=chosen,
            rejected=len(entries) - chosen,
            kinds=kinds,
            repositories=repositories,
            unknown_repositories=unknown,
            varied=len(kinds) > 1 and len(repositories) + bool(unknown) > 1,
        ),
    )


def sampling_warnings(triage: TriageEvidence) -> list[str]:
    variety = triage.variety
    kinds = "; ".join(f"{name}: {count}" for name, count in sorted(variety.kinds.items())) or "none"
    spread = (
        "; ".join(f"{name}: {count}" for name, count in sorted(variety.repositories.items()))
        or "none"
    )
    if variety.unknown_repositories:
        spread = f"{spread}; no recorded cwd: {variety.unknown_repositories}"
    messages: list[str] = []
    if variety.untriaged:
        messages.append(
            f"Untriaged sessions: {variety.untriaged} of {variety.sessions} sessions in the set "
            f"carry no triage decision ({', '.join(triage.untriaged)}). Judge each examined "
            "session with logs triage SET --session ID --kind KIND [--grade GRADE] "
            "--decision chosen|rejected --reason REASON --expect-revision N. "
            "Until then the sampling frame is unrecorded and this voice's bias stays invisible."
        )
    if variety.triaged and not variety.chosen:
        messages.append(
            f"No chosen sessions: all {variety.triaged} triaged sessions were rejected, so no "
            "chosen set backs this voice. Triage the sessions its excerpts come from, or build "
            "the voice from a set whose sessions were chosen."
        )
    elif variety.chosen and not variety.varied:
        messages.append(
            f"Chosen sessions lack variety: {variety.chosen} chosen, kinds ({kinds}) across "
            f"repositories ({spread}). A voice drawn from one kind of work or one repository "
            "describes that work, not the user. Triage further sessions of other kinds and from "
            "other repositories, then build the voice from a wider set."
        )
    return messages
