from pathlib import Path

from dryheave.case_file import PATCH_FILE_LIMIT, CaseSource
from dryheave.cases import draft_case, write_draft
from dryheave.errors import ConflictError, InputError
from dryheave.filesystem import read_bytes
from dryheave.log_catalog import (
    LogCatalog,
    LogSet,
    Suggestion,
    SuggestionRequest,
    edit_catalog,
    read_catalog,
    request_for,
    save_catalog,
    set_for,
    suggestion_for,
)
from dryheave.logs.base import Session
from dryheave.logs.service import verify_evidence
from dryheave.models import ObjectKind
from dryheave.repositories import capture_repository
from dryheave.storage import ObjectStore


def request_suggestions(
    root: Path,
    name: str,
    set_reference: str,
    description: str,
    *,
    micro_bug: bool,
    expected_revision: int,
) -> LogCatalog:
    with edit_catalog(root, expected_revision) as catalog:
        if name in catalog.requests or name in catalog.suggestions:
            raise ConflictError("Request name already exists; choose a new name.")
        request = SuggestionRequest(
            name=name,
            set_id=set_for(catalog, set_reference).identifier,
            description=description,
            micro_bug=micro_bug,
        )
        return save_catalog(
            root, catalog.model_copy(update={"requests": catalog.requests | {name: request}})
        )


def _verify_range(store: ObjectStore, log_set: LogSet, suggestion: Suggestion) -> None:
    if suggestion.session_id not in log_set.session_ids:
        raise InputError("Suggestion source is outside the set.")
    session = store.load(suggestion.session_id, Session, kind=ObjectKind.SESSION)
    events = {event.event_id: event for event in session.events}
    ids = list(events)
    if (
        suggestion.start_event not in ids
        or suggestion.end_event not in ids
        or ids.index(suggestion.start_event) > ids.index(suggestion.end_event)
    ):
        raise InputError("Suggestion event range is invalid.")
    start = events[suggestion.start_event]
    if start.kind != "user" or not start.text.strip():
        raise InputError("Suggestion boundary must start with an actual user message.")
    selected = set(ids[ids.index(suggestion.start_event) : ids.index(suggestion.end_event) + 1])
    if any(
        item.session_id != suggestion.session_id or item.event_id not in selected
        for item in suggestion.evidence
    ):
        raise InputError("Suggestion evidence must belong to its session and event range.")
    if not any(
        events[item.event_id].kind == "user" and item.excerpt.strip()
        for item in suggestion.evidence
    ):
        raise InputError("Suggestion evidence requires a nonempty actual user excerpt.")
    verify_evidence(store, suggestion.evidence)


def _replace(root: Path, catalog: LogCatalog, suggestion: Suggestion) -> LogCatalog:
    return save_catalog(
        root,
        catalog.model_copy(
            update={"suggestions": catalog.suggestions | {suggestion.name: suggestion}}
        ),
    )


def _refuse_taken(suggestion: Suggestion) -> None:
    if suggestion.taken:
        raise ConflictError(
            f"Suggestion {suggestion.name} is {suggestion.state} as {suggestion.case_path}; "
            "record a new suggestion name."
        )


def record_suggestion(
    store: ObjectStore, root: Path, suggestion: Suggestion, *, expected_revision: int
) -> LogCatalog:
    if suggestion.state != "recorded":
        raise InputError("Record a suggestion as recorded; reject or accept it afterwards.")
    with edit_catalog(root, expected_revision) as catalog:
        request = request_for(catalog, suggestion.request)
        if suggestion.name in catalog.requests:
            raise ConflictError("A request already has this name; choose a new suggestion name.")
        previous = catalog.suggestions.get(suggestion.name)
        if previous is not None:
            _refuse_taken(previous)
        _verify_range(store, set_for(catalog, request.set_id), suggestion)
        return _replace(root, catalog, suggestion.model_copy(update={"request": request.name}))


def reject_suggestion(root: Path, name: str, reason: str, *, expected_revision: int) -> LogCatalog:
    with edit_catalog(root, expected_revision) as catalog:
        suggestion = suggestion_for(catalog, name)
        _refuse_taken(suggestion)
        rejected = suggestion.model_copy(update={"state": "rejected", "rejection": reason})
        return _replace(root, catalog, rejected)


def _check_scope(suggestion: Suggestion, request: SuggestionRequest) -> None:
    if suggestion.dirty_state == "unknown":
        raise InputError("Resolve the historical dirty state before accepting the suggestion.")
    if (suggestion.dirty_state == "patch") != (suggestion.initial_patch is not None):
        raise InputError(
            "Dirty-state decision must match the snapshot's initial patch: record "
            "--initial-patch exactly when --dirty-state is patch."
        )
    if request.micro_bug and not suggestion.micro_bug_rationale:
        raise InputError(
            "Micro-bug requests require a curator's scope rationale; the flag certifies nothing."
        )


def accept_suggestion(  # noqa: PLR0913
    store: ObjectStore,
    root: Path,
    name: str,
    *,
    voice: str,
    cases_dir: Path,
    workspace_root: Path,
    expected_revision: int,
) -> LogCatalog:
    with edit_catalog(root, expected_revision) as catalog:
        suggestion = suggestion_for(catalog, name)
        if suggestion.state != "recorded":
            raise ConflictError(
                f"Suggestion {name} is {suggestion.state}; only a recorded suggestion can be "
                "accepted."
            )
        request = catalog.requests[suggestion.request]
        taken = sum(
            item.taken and item.request == request.name for item in catalog.suggestions.values()
        )
        if taken >= request.target_maximum:
            raise ConflictError(
                f"Request {request.name} already has {taken} accepted suggestions, its maximum."
            )
        _verify_range(store, set_for(catalog, request.set_id), suggestion)
        _check_scope(suggestion, request)
        target = cases_dir / name
        if target.exists() or target.is_symlink():
            raise ConflictError(f"{target} already exists; record the suggestion under a new name.")
        patch = (
            read_bytes(Path(suggestion.initial_patch), limit=PATCH_FILE_LIMIT)
            if suggestion.initial_patch
            else None
        )
        repository_id = capture_repository(
            store, Path(suggestion.repository), suggestion.starting_commit, initial_patch=patch
        )
        draft = draft_case(
            store,
            suggestion.session_id,
            repository_id=repository_id,
            voice=voice,
            start=suggestion.start_event,
            end=suggestion.end_event,
        )
        write_draft(target, draft)
        accepted = suggestion.model_copy(
            update={
                "state": "accepted",
                "case_path": target.absolute().relative_to(workspace_root.absolute()).as_posix(),
                "repository_id": repository_id,
            }
        )
        return _replace(root, catalog, accepted)


def require_case_provenance(root: Path, case_path: str, source: CaseSource) -> None:
    for item in read_catalog(root).suggestions.values():
        if not item.taken or item.case_path != case_path:
            continue
        if (item.session_id, item.start_event, item.end_event) != (
            source.session,
            source.from_event,
            source.to_event,
        ):
            raise InputError(
                f"Case provenance must match suggestion {item.name}'s session and event range."
            )
        if item.repository_id != source.repository:
            raise InputError(
                f"Case source.json repository must stay the starting snapshot suggestion "
                f"{item.name} was accepted with ({item.repository_id}); its starting commit and "
                "dirty state were checked against that snapshot."
            )


def mark_suggestion_frozen(root: Path, case_path: str, case_id: str) -> str | None:
    catalog = read_catalog(root)
    if not any(item.taken and item.case_path == case_path for item in catalog.suggestions.values()):
        return None
    with edit_catalog(root, catalog.revision) as current:
        suggestion = next(
            (
                item
                for item in current.suggestions.values()
                if item.taken and item.case_path == case_path
            ),
            None,
        )
        if suggestion is None:
            return None
        frozen = suggestion.model_copy(update={"state": "frozen", "case_id": case_id})
        _replace(root, current, frozen)
        return suggestion.name
