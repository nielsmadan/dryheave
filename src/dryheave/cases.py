from collections.abc import Mapping
from pathlib import Path
from typing import Literal, NamedTuple, Self

from pydantic import Field, model_validator

from dryheave.case_file import (
    CASE_FILE,
    DEFAULT_RUBRIC_IDS,
    GRADER_FILE_LIMIT,
    GRADERS_DIR,
    OPENING_PROMPT,
    SOLUTION_PATCH,
    SOURCE_FILE,
    CaseFile,
    CaseSource,
    Criterion,
    Quote,
    Start,
    Verifier,
    after_run_places,
    case_folder_files,
    digest_fingerprint,
    folder_file_limit,
    follow_up_id,
    is_placeholder,
    parse_exclude_file,
    phase_places,
    read_case_folder,
    referenced_files,
    write_case_folder,
)
from dryheave.errors import InputError
from dryheave.filesystem import read_bytes
from dryheave.logs.base import LogEvent, Session
from dryheave.models import Name, ObjectId, ObjectKind, RelativePath, StrictModel
from dryheave.repositories import load_repository
from dryheave.storage import ObjectStore
from dryheave.voices import load_frozen_voice, resolve_voice_id

MIN_RUBRIC_LENGTH = 20
MAX_RUBRIC_LENGTH = 16000
MAX_DRAFT_TITLE = 120
STARTING_CHANGES = "starting_changes.patch"


class SavedFilesLimits(StrictModel):
    max_files: int = Field(default=20000, gt=0, le=100000)
    max_bytes: int = Field(default=64 * 1024 * 1024, gt=0, le=256 * 1024 * 1024)
    max_depth: int = Field(default=32, gt=0, le=64)
    exclude: tuple[RelativePath, ...] = ()
    include_ignored: tuple[RelativePath, ...] = ()


class Rubric(StrictModel):
    criterion_id: Name
    rubric: str = Field(min_length=1, max_length=MAX_RUBRIC_LENGTH)


class GradedCriterion(NamedTuple):
    phase: str | None
    criterion: Criterion


class FollowUpStep(NamedTuple):
    follow_up_id: str
    phase: str
    prompt: str
    if_asked: str | None

    @property
    def slash(self) -> bool:
        return is_slash(self.prompt)

    @property
    def skill_name(self) -> str | None:
        return self.prompt.split(maxsplit=1)[0].removeprefix("/") if self.slash else None


def is_slash(prompt: str) -> bool:
    return prompt.lstrip().startswith("/")


def phase_names(case: CaseFile) -> tuple[str, ...]:
    return tuple(phase.name for phase in case.phase)


def phase_criteria(case: CaseFile) -> tuple[GradedCriterion, ...]:
    return tuple(
        GradedCriterion(phase.name, criterion)
        for phase in case.phase
        for criterion in phase.criterion
    )


def must_criteria(case: CaseFile) -> tuple[GradedCriterion, ...]:
    return tuple(item for item in phase_criteria(case) if item.criterion.must)


def judged_criteria(case: CaseFile) -> tuple[GradedCriterion, ...]:
    return tuple(item for item in phase_criteria(case) if item.criterion.verifier is None)


def after_run_checks(case: CaseFile) -> tuple[GradedCriterion, ...]:
    return tuple(
        GradedCriterion(None, Criterion(id=item.id, pass_if=item.pass_if, verifier=item.verifier))
        for item in case.after_the_run.criterion
        if item.rubric_file is None
    )


def verifier_criteria(case: CaseFile) -> tuple[GradedCriterion, ...]:
    return tuple(
        item
        for item in (*phase_criteria(case), *after_run_checks(case))
        if item.criterion.verifier is not None
    )


def user_criteria(case: CaseFile) -> tuple[Criterion, ...]:
    return tuple(
        item.criterion for item in phase_criteria(case) if item.criterion.user_knows is not None
    )


def criterion_verifier(item: GradedCriterion) -> Verifier:
    if item.criterion.verifier is None:
        raise InputError(f"Criterion {item.criterion.id} has no verifier.")
    return item.criterion.verifier


def follow_ups(case: CaseFile) -> tuple[FollowUpStep, ...]:
    return tuple(
        FollowUpStep(follow_up_id(phase.name, index), phase.name, item.prompt, item.if_asked)
        for phase in case.phase
        for index, item in enumerate(phase.follow_up, 1)
    )


def needs_judge(case: CaseFile) -> bool:
    return bool(judged_criteria(case)) or any(
        item.verifier is None for item in case.after_the_run.criterion
    )


class FrozenCase(StrictModel):
    schema_version: Literal[3] = 3
    case: CaseFile
    source: CaseSource
    voice_id: ObjectId
    red_green_id: ObjectId | None
    files: tuple[RelativePath, ...]

    @model_validator(mode="after")
    def closed_files(self) -> Self:
        if tuple(sorted(set(self.files))) != self.files:
            raise ValueError("files must be sorted and unique")
        missing = sorted(set(referenced_files(self.case)) - set(self.files))
        if missing:
            raise ValueError(f"referenced files are missing: {', '.join(missing)}")
        return self


class DraftFolder(NamedTuple):
    case: CaseFile
    source: CaseSource
    starting_changes: bytes | None


def case_references(case: FrozenCase) -> tuple[str, ...]:
    extra = (case.red_green_id,) if case.red_green_id else ()
    return tuple(sorted({case.source.repository, case.voice_id, *extra}))


def load_frozen_case(store: ObjectStore, reference: str) -> FrozenCase:
    with store.verified_once():
        case, manifest = store.load_with_manifest(reference, FrozenCase, kind=ObjectKind.CASE)
        if manifest.references != case_references(case):
            raise InputError("Frozen case reference closure does not match its runtime inputs.")
        if tuple(sorted(manifest.files)) != case.files:
            raise InputError("Frozen case blob list does not match its declared files.")
        load_repository(store, case.source.repository)
        load_frozen_voice(store, case.voice_id)
        if case.red_green_id is not None:
            store.get(case.red_green_id, kind=ObjectKind.RED_GREEN)
    return case


def frozen_fingerprint(store: ObjectStore, case_id: str) -> str:
    with store.verified_once():
        frozen = load_frozen_case(store, case_id)
        return digest_fingerprint(frozen.case, frozen.source, store.get(case_id).files)


class LoadedCase(NamedTuple):
    frozen: FrozenCase
    rubrics: tuple[Rubric, ...]
    exclude: tuple[str, ...]


def case_blob_names(frozen: FrozenCase) -> tuple[str, ...]:
    rubric_files = (item.rubric_file for item in frozen.case.after_the_run.criterion)
    named = (*rubric_files, frozen.case.saved_files.exclude_file)
    return tuple(sorted({name for name in named if name is not None}))


def loaded_case(frozen: FrozenCase, blobs: Mapping[str, bytes]) -> LoadedCase:
    exclude = frozen.case.saved_files.exclude_file
    return LoadedCase(
        frozen=frozen,
        rubrics=tuple(
            Rubric(
                criterion_id=item.id,
                rubric=blobs[item.rubric_file].decode("utf-8").strip()
                if item.rubric_file is not None
                else item.pass_if or "",
            )
            for item in frozen.case.after_the_run.criterion
            if item.verifier is None
        ),
        exclude=parse_exclude_file(exclude, blobs[exclude]) if exclude else (),
    )


def load_case(store: ObjectStore, reference: str) -> LoadedCase:
    case_id = store.resolve(reference)
    frozen = load_frozen_case(store, case_id)
    blobs = {
        name: store.read_blob_bounded(case_id, name, limit=GRADER_FILE_LIMIT)
        for name in case_blob_names(frozen)
    }
    return loaded_case(frozen, blobs)


def grader_files(frozen: FrozenCase) -> tuple[str, ...]:
    return tuple(path for path in frozen.files if path.startswith(f"{GRADERS_DIR}/"))


def solution_patch(frozen: FrozenCase) -> str | None:
    return SOLUTION_PATCH if SOLUTION_PATCH in frozen.files else None


def saved_files_limits(case: LoadedCase) -> SavedFilesLimits:
    return SavedFilesLimits(
        exclude=case.exclude, include_ignored=case.frozen.case.saved_files.include_ignored
    )


def _user_event(session: Session, start: str | None) -> LogEvent:
    user = next(
        (
            event
            for event in session.events
            if event.kind == "user"
            and event.text.strip()
            and (start is None or event.event_id == start)
        ),
        None,
    )
    if user is None:
        raise InputError("Select a starting event containing a user message.")
    return user


def draft_case(
    store: ObjectStore,
    session_reference: str,
    *,
    repository_id: str,
    voice: str,
    start: str | None = None,
    end: str | None = None,
) -> DraftFolder:
    session_id = store.resolve(session_reference)
    session = store.load(session_id, Session, kind=ObjectKind.SESSION)
    user = _user_event(session, start)
    finish = (
        next((event for event in session.events if event.event_id == end), None)
        if end
        else session.events[-1]
    )
    if finish is None or session.events.index(finish) < session.events.index(user):
        raise InputError("End event must exist at or after the starting event.")
    repository = load_repository(store, repository_id)
    patch = store.read_blob(repository_id, repository.patch_file) if repository.patch_file else None
    text = user.text.strip()
    case = CaseFile(
        title=text.splitlines()[0][:MAX_DRAFT_TITLE],
        voice=voice,
        start=Start(
            starting_commit=repository.commit[:40],
            starting_changes=STARTING_CHANGES if patch is not None else None,
            opening_prompt=user.text[:32000],
        ),
    )
    source = CaseSource(
        schema_version=3,
        repository=repository_id,
        session=session_id,
        from_event=user.event_id,
        to_event=finish.event_id,
        path_hash=session.source_path_hash,
        quotes={OPENING_PROMPT: (Quote(event=user.event_id, text=text[:8000]),)},
    )
    return DraftFolder(case, source, patch)


def write_draft(root: Path, draft: DraftFolder) -> None:
    extra = {} if draft.starting_changes is None else {STARTING_CHANGES: draft.starting_changes}
    write_case_folder(root, draft.case, draft.source, extra)


def resolve_voice(store: ObjectStore, name: str, voices: Mapping[str, str]) -> str:
    try:
        return resolve_voice_id(store, name, voices)
    except InputError as error:
        raise InputError(f"{CASE_FILE}: voice: {error}") from error


def _source_problems(source: CaseSource, session: Session) -> list[str]:
    if source.path_hash != session.source_path_hash:
        return [
            (
                f"{SOURCE_FILE}: path_hash {source.path_hash} does not match the session's "
                f"{session.source_path_hash}"
            )
        ]
    ids = [event.event_id for event in session.events]
    if (
        source.from_event not in ids
        or source.to_event not in ids
        or ids.index(source.from_event) > ids.index(source.to_event)
    ):
        return [
            (
                f"{SOURCE_FILE}: from_event {source.from_event} to to_event {source.to_event} "
                "is not an event range of the session"
            )
        ]
    selected = {
        event.event_id: event.text
        for event in session.events[ids.index(source.from_event) : ids.index(source.to_event) + 1]
    }
    problems: list[str] = []
    for key, quotes in source.quotes.items():
        for index, quote in enumerate(quotes, 1):
            place = f"{SOURCE_FILE}: quotes.{key}[{index}]"
            if quote.event not in selected:
                problems.append(
                    f"{place}: event {quote.event} is outside "
                    f"{source.from_event}..{source.to_event}"
                )
            elif quote.text not in selected[quote.event]:
                problems.append(f"{place}: the text is not in event {quote.event}")
    return problems


def _start_problems(
    start: Start, commit: str, patch: bytes | None, files: dict[str, bytes]
) -> list[str]:
    problems: list[str] = []
    if not commit.startswith(start.starting_commit):
        problems.append(
            f"{CASE_FILE}: start.starting_commit {start.starting_commit} is not the snapshot's "
            f"commit {commit}"
        )
    changes = files.get(start.starting_changes) if start.starting_changes else None
    if patch is None and changes is not None:
        problems.append(
            f"{CASE_FILE}: start.starting_changes is set but the snapshot has no starting changes"
        )
    elif patch is not None and changes is None:
        problems.append(
            f"{CASE_FILE}: start.starting_changes is missing; the snapshot starts from "
            "uncommitted changes"
        )
    elif patch != changes:
        problems.append(
            f"{CASE_FILE}: start.starting_changes differs from the snapshot's starting changes"
        )
    return problems


def _text_problems(case: CaseFile, files: dict[str, bytes]) -> list[str]:
    problems: list[str] = []
    for location, criterion in after_run_places(case):
        place = f"{CASE_FILE}: {location}"
        if criterion.rubric_file is not None:
            try:
                text = files[criterion.rubric_file].decode("utf-8").strip()
            except UnicodeDecodeError:
                problems.append(f"{place}: {criterion.rubric_file} is not UTF-8 text")
                continue
            if not MIN_RUBRIC_LENGTH <= len(text) <= MAX_RUBRIC_LENGTH or is_placeholder(text):
                problems.append(
                    f"{place}: {criterion.rubric_file} needs {MIN_RUBRIC_LENGTH} to "
                    f"{MAX_RUBRIC_LENGTH} characters of rubric text, not a placeholder"
                )
    if case.saved_files.exclude_file is not None:
        try:
            parse_exclude_file(case.saved_files.exclude_file, files[case.saved_files.exclude_file])
        except InputError as error:
            problems.append(str(error))
    problems.extend(
        f"{CASE_FILE}: {path} is empty"
        for path in referenced_files(case)
        if path in files and not files[path].strip()
    )
    if SOLUTION_PATCH in files and not files[SOLUTION_PATCH].strip():
        problems.append(f"{SOLUTION_PATCH} is empty; write the fix as a diff or delete the file")
    return problems


def _grading_problems(case: CaseFile) -> list[str]:
    if not case.phase:
        return [f"{CASE_FILE}: add at least one [[phase]]"]
    problems = [
        f"{CASE_FILE}: phase[{index}] ({phase.name}) has no criterion with must = true"
        for index, phase in enumerate(case.phase, 1)
        if not any(criterion.must for criterion in phase.criterion)
    ]
    defaults = set(DEFAULT_RUBRIC_IDS) - set(case.after_the_run.skip_defaults)
    problems.extend(
        f"{CASE_FILE}: {place}: {criterion.id} is a default "
        "rubric id; rename it or list it in after_the_run.skip_defaults"
        for place, criterion in phase_places(case)
        if criterion.id in defaults
    )
    return problems


def check_case_folder(
    store: ObjectStore, root: Path, voices: Mapping[str, str]
) -> tuple[FrozenCase, dict[str, bytes]]:
    folder = read_case_folder(root)
    paths = case_folder_files(folder)
    files = {
        path: read_bytes(root / path, limit=folder_file_limit(folder.case, path)) for path in paths
    }
    session = store.load(folder.source.session, Session, kind=ObjectKind.SESSION)
    repository = load_repository(store, folder.source.repository)
    patch = (
        store.read_blob(folder.source.repository, repository.patch_file)
        if repository.patch_file
        else None
    )
    problems = [
        *_grading_problems(folder.case),
        *_text_problems(folder.case, files),
        *_source_problems(folder.source, session),
        *_start_problems(folder.case.start, repository.commit, patch, files),
    ]
    if problems:
        raise InputError("; ".join(problems))
    frozen = FrozenCase(
        case=folder.case,
        source=folder.source,
        voice_id=resolve_voice(store, folder.case.voice, voices),
        red_green_id=None,
        files=paths,
    )
    return frozen, files


def put_frozen_case(store: ObjectStore, frozen: FrozenCase, files: Mapping[str, bytes]) -> str:
    return store.put(ObjectKind.CASE, frozen, files=files, references=case_references(frozen))
