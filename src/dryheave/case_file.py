import codecs
import json
import math
import os
import re
import shutil
import stat
import tomllib
from collections.abc import Mapping
from itertools import pairwise
from pathlib import Path
from typing import Annotated, Literal, NamedTuple, Self
from uuid import uuid4

from pydantic import (
    AfterValidator,
    Field,
    JsonValue,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from dryheave.constants import CLAUDE_CREDENTIALS
from dryheave.errors import ConflictError, InputError, LimitError, PathError
from dryheave.filesystem import atomic_write, directory_fd, publish_directory, read_bytes
from dryheave.models import (
    CommandSpec,
    EnvironmentReference,
    EnvName,
    Name,
    ObjectId,
    RelativePath,
    StrictModel,
    validate_relative_path,
)
from dryheave.serialization import canonical_json, digest, parse_json

CASE_FILE = "case.toml"
SOURCE_FILE = "source.json"
SOLUTION_PATCH = "solution.patch"
GRADERS_DIR = "graders"
IGNORED_FILE = ".DS_Store"
CASE_FILE_LIMIT = 512 * 1024
GRADER_FILE_LIMIT = 4 * 1024 * 1024
PATCH_FILE_LIMIT = 16 * 1024 * 1024
MAX_GRADER_FILES = 200
MAX_EXCLUDE_PATHS = 20000
MAX_SETUP_SECONDS = 3600
SAVED_FILES_PREFIXES = ("workspace/", "git/", "evidence/")
SAVED_FILES_NAMES = ("final.patch", "git-inventory.txt")
MAX_SETUP_OUTPUT_BYTES = 16 * 1024 * 1024
ALLOWED_SCRIPT_FLAGS = ("-I", "-B", "-E", "-s", "-S", "-u", "-bb")
DEFAULT_RUBRIC_IDS = ("code-quality", "codebase-consistency", "test-quality")
REFUSED_PASS_ENV = frozenset({*CLAUDE_CREDENTIALS, "OPENAI_API_KEY", "CODEX_API_KEY"})
NO_TURN_COMMANDS = (
    "/clear",
    "/compact",
    "/exit",
    "/quit",
    "/resume",
    "/rewind",
    "/login",
    "/logout",
)
PLACEHOLDER = re.compile(r"(?:todo|placeholder|fill in)(?:\s*:|\s*-(?:\s|$)|$)")
MAX_BACKGROUND_LINE = 8000
MAX_NAME_LENGTH = 128
MIN_MEASURES_LENGTH = 10
INLINE_ARRAY_WIDTH = 80
CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")
MULTI_LINE_QUOTES = frozenset({'"""', "'''"})
OPENING_PROMPT = "opening_prompt"
SCRIPT_ROOT = "{verifier}"
HEADER = (
    "#",
    "# Who sees what:",
    "#   agent under test   the [start] section and follow-up prompts",
    "#   simulated user     user_knows, background, if_asked (and talks in your voice)",
    "#   graders only       pass_if, verifier, rubric, [graders], metrics",
    "# Only criteria with must = true can fail the run.",
    f"# Where each item came from: {SOURCE_FILE}",
)


def _not_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be blank")
    return value


def is_placeholder(text: str) -> bool:
    lowered = text.strip().lower()
    return not lowered or PLACEHOLDER.match(lowered) is not None


def _substantive(value: str) -> str:
    if is_placeholder(value):
        raise ValueError("must be substantive text, not blank or a placeholder")
    return value


def _graders_path(value: str) -> str:
    if not value.startswith(f"{GRADERS_DIR}/"):
        raise ValueError(f"must be a file under {GRADERS_DIR}/")
    return value


def _script_run(value: tuple[str, ...]) -> tuple[str, ...]:
    holders = [index for index, argument in enumerate(value) if "{script}" in argument]
    if len(holders) != 1 or value[holders[0]] != "{script}":
        raise ValueError("must contain {script} exactly once, as an argument of its own")
    if not value[0].strip() or any("\x00" in argument for argument in value):
        raise ValueError("needs an executable and cannot contain NUL bytes")
    flags = [argument for argument in value[1 : holders[0]] if argument not in ALLOWED_SCRIPT_FLAGS]
    if flags:
        raise ValueError(
            f"only {' '.join(ALLOWED_SCRIPT_FLAGS)} may come before {{script}}, not {flags[0]}"
        )
    return value


def _pass_env(value: tuple[str, ...]) -> tuple[str, ...]:
    if len(set(value)) != len(value):
        raise ValueError("names must be unique")
    refused = sorted(REFUSED_PASS_ENV.intersection(value))
    if refused:
        raise ValueError(f"cannot pass agent credentials to graders: {', '.join(refused)}")
    return value


def _setup_command(value: CommandSpec) -> CommandSpec:
    if value.timeout_seconds > MAX_SETUP_SECONDS:
        raise ValueError(f"timeout_seconds must be at most {MAX_SETUP_SECONDS}")
    if value.max_output_bytes > MAX_SETUP_OUTPUT_BYTES:
        raise ValueError(f"max_output_bytes must be at most {MAX_SETUP_OUTPUT_BYTES}")
    refused = sorted(REFUSED_PASS_ENV.intersection(item.name for item in value.environment))
    if refused:
        raise ValueError(f"cannot pass agent credentials to setup: {', '.join(refused)}")
    return value


def _starting_changes(value: str) -> str:
    if value in {CASE_FILE, SOURCE_FILE, SOLUTION_PATCH} or value.startswith(f"{GRADERS_DIR}/"):
        raise ValueError(f"must be its own file, outside {GRADERS_DIR}/")
    if value in SAVED_FILES_NAMES or value.startswith(SAVED_FILES_PREFIXES):
        raise ValueError(
            "must not use a name the saved files use: "
            + ", ".join((*SAVED_FILES_PREFIXES, *SAVED_FILES_NAMES))
        )
    return value


NotBlank = Annotated[str, AfterValidator(_not_blank)]
Substantive = Annotated[str, AfterValidator(_substantive)]
GradersPath = Annotated[RelativePath, AfterValidator(_graders_path)]
ScriptRun = Annotated[tuple[str, ...], Field(min_length=1), AfterValidator(_script_run)]
PassEnv = Annotated[tuple[EnvName, ...], AfterValidator(_pass_env)]
SetupCommand = Annotated[CommandSpec, AfterValidator(_setup_command)]


class Verifier(StrictModel):
    script: GradersPath
    run: ScriptRun
    pass_marker: NotBlank = Field(min_length=1, max_length=1000)
    fail_marker: NotBlank | None = Field(default=None, min_length=1, max_length=1000)
    timeout_seconds: int = Field(default=300, gt=0, le=7200)
    pass_env: PassEnv = ()
    suite: Name | None = None


def script_command(
    run: tuple[str, ...], script: str, timeout_seconds: int, pass_env: tuple[str, ...]
) -> CommandSpec:
    return CommandSpec(
        argv=tuple(f"{SCRIPT_ROOT}/{script}" if item == "{script}" else item for item in run),
        timeout_seconds=timeout_seconds,
        environment=tuple(EnvironmentReference(name=name) for name in pass_env),
    )


def verifier_command(verifier: Verifier) -> CommandSpec:
    return script_command(
        verifier.run, verifier.script, verifier.timeout_seconds, verifier.pass_env
    )


class Criterion(StrictModel):
    id: Name
    must: bool = False
    user_knows: Substantive | None = Field(default=None, min_length=1, max_length=8000)
    user_volunteers: bool = False
    pass_if: Substantive | None = Field(default=None, min_length=1, max_length=4000)
    verifier: Verifier | None = None

    @model_validator(mode="after")
    def valid_shape(self) -> Self:
        if (self.pass_if is None) == (self.verifier is None):
            raise ValueError(f"criterion {self.id} needs exactly one of pass_if or verifier")
        if self.user_knows is None and self.must:
            raise ValueError(f"must criterion {self.id} needs user_knows")
        if self.user_knows is None and self.user_volunteers:
            raise ValueError(f"criterion {self.id} sets user_volunteers but has no user_knows")
        return self


class FollowUp(StrictModel):
    prompt: NotBlank = Field(min_length=1, max_length=32000)
    if_asked: str | None = Field(default=None, max_length=2000)

    @model_validator(mode="after")
    def sendable(self) -> Self:
        command = self.prompt.split(maxsplit=1)[0]
        if command.startswith(("$", "!")):
            raise ValueError(
                f"prompt starts with {command[0]!r}: write skill prompts as /name; "
                "Codex receives them as $name"
            )
        if command in NO_TURN_COMMANDS:
            raise ValueError(f"prompt uses a command with no model turn: {command}")
        return self


def follow_up_id(phase: str, index: int) -> str:
    return f"{phase}-follow-up-{index}"


class Phase(StrictModel):
    name: Name
    criterion: tuple[Criterion, ...] = ()
    follow_up: tuple[FollowUp, ...] = ()

    @model_validator(mode="after")
    def follow_up_ids_fit(self) -> Self:
        if self.follow_up and len(follow_up_id(self.name, len(self.follow_up))) > MAX_NAME_LENGTH:
            raise ValueError(
                f"phase name {self.name} is too long for its follow-up ids "
                f"(at most {MAX_NAME_LENGTH} characters including '-follow-up-N')"
            )
        return self


class Start(StrictModel):
    starting_commit: str = Field(pattern=r"^[0-9a-f]{7,40}$")
    starting_changes: Annotated[RelativePath, AfterValidator(_starting_changes)] | None = None
    opening_prompt: NotBlank = Field(min_length=1, max_length=32000)
    required_tools: tuple[NotBlank, ...] = ()
    setup: tuple[SetupCommand, ...] = ()


class User(StrictModel):
    background: tuple[Annotated[NotBlank, Field(max_length=MAX_BACKGROUND_LINE)], ...] = ()


class Graders(StrictModel):
    context: NotBlank | None = Field(default=None, max_length=16000)


class AfterRunCriterion(StrictModel):
    id: Name
    pass_if: Substantive | None = Field(default=None, min_length=1, max_length=4000)
    verifier: Verifier | None = None
    rubric_file: GradersPath | None = None

    @model_validator(mode="after")
    def one_grader(self) -> Self:
        if sum(item is not None for item in (self.pass_if, self.verifier, self.rubric_file)) != 1:
            raise ValueError(
                f"after-the-run criterion {self.id} needs exactly one of "
                "pass_if, verifier or rubric_file"
            )
        return self


class Metric(StrictModel):
    id: Name
    measures: Substantive = Field(max_length=4000)
    script: GradersPath
    run: ScriptRun
    timeout_seconds: int = Field(default=600, gt=0, le=7200)
    pass_env: PassEnv = ()

    @model_validator(mode="after")
    def described(self) -> Self:
        if len(self.measures.strip()) < MIN_MEASURES_LENGTH:
            raise ValueError(f"metric {self.id} measures must say what it measures")
        return self


def metric_command(metric: Metric) -> CommandSpec:
    return script_command(metric.run, metric.script, metric.timeout_seconds, metric.pass_env)


class AfterTheRun(StrictModel):
    criterion: tuple[AfterRunCriterion, ...] = ()
    metric: tuple[Metric, ...] = ()
    skip_defaults: tuple[Name, ...] = ()

    @model_validator(mode="after")
    def valid_identifiers(self) -> Self:
        metric_ids = [item.id for item in self.metric]
        if len(set(metric_ids)) != len(metric_ids):
            raise ValueError("metric ids must be unique")
        if len(set(self.skip_defaults)) != len(self.skip_defaults):
            raise ValueError("skip_defaults must be unique")
        unknown = sorted(set(self.skip_defaults) - set(DEFAULT_RUBRIC_IDS))
        if unknown:
            raise ValueError(
                f"skip_defaults names default rubrics only ({', '.join(DEFAULT_RUBRIC_IDS)}), "
                f"not {', '.join(unknown)}"
            )
        overridden = sorted(set(self.skip_defaults) & {item.id for item in self.criterion})
        if overridden:
            raise ValueError(
                f"skip_defaults cannot skip a default this case replaces: {', '.join(overridden)}"
            )
        return self


class Limits(StrictModel):
    agent_seconds: int = Field(default=180, gt=0, le=86400)
    setup_seconds: int = Field(default=120, gt=0, le=3600)


class SavedFilesSection(StrictModel):
    exclude_file: GradersPath | None = None
    include_ignored: tuple[RelativePath, ...] = ()


def phase_places(case: "CaseFile") -> list[tuple[str, Criterion]]:
    return [
        (f"phase[{phase_index}].criterion[{index}]", criterion)
        for phase_index, phase in enumerate(case.phase, 1)
        for index, criterion in enumerate(phase.criterion, 1)
    ]


def after_run_places(case: "CaseFile") -> list[tuple[str, AfterRunCriterion]]:
    return [
        (f"after_the_run.criterion[{index}]", criterion)
        for index, criterion in enumerate(case.after_the_run.criterion, 1)
    ]


def _criterion_places(case: "CaseFile") -> list[tuple[str, str]]:
    return [(place, criterion.id) for place, criterion in phase_places(case)] + [
        (place, criterion.id) for place, criterion in after_run_places(case)
    ]


class CaseFile(StrictModel):
    title: NotBlank = Field(min_length=1, max_length=300)
    voice: Name
    start: Start
    user: User = Field(default_factory=User)
    phase: tuple[Phase, ...] = ()
    graders: Graders = Field(default_factory=Graders)
    after_the_run: AfterTheRun = Field(default_factory=AfterTheRun)
    limits: Limits = Field(default_factory=Limits)
    saved_files: SavedFilesSection = Field(default_factory=SavedFilesSection)

    @model_validator(mode="after")
    def unique_names(self) -> Self:
        names = [phase.name for phase in self.phase]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError(f"phase names must be unique: {', '.join(duplicates)}")
        places = _criterion_places(self)
        for place, criterion_id in places:
            if criterion_id == OPENING_PROMPT:
                raise ValueError(f"{place}: {OPENING_PROMPT} is reserved and cannot be an id")
            others = [other for other, other_id in places if other_id == criterion_id]
            if len(others) > 1:
                raise ValueError(f"criterion id {criterion_id} is used by {' and '.join(others)}")
        return self


class Quote(StrictModel):
    event: Name
    text: NotBlank = Field(min_length=1, max_length=8000)


class CaseSource(StrictModel):
    schema_version: Literal[3]
    repository: ObjectId
    session: ObjectId
    from_event: Name
    to_event: Name
    path_hash: ObjectId
    quotes: dict[str, tuple[Quote, ...]] = Field(default_factory=dict)
    written_by_hand: tuple[Name, ...] = ()

    @model_validator(mode="after")
    def tidy(self) -> Self:
        empty = sorted(key for key, quotes in self.quotes.items() if not quotes)
        if empty:
            raise ValueError(f"quotes need at least one quote: {', '.join(empty)}")
        return self

    @field_validator("written_by_hand", mode="after")
    @classmethod
    def sorted_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("ids must be unique")
        return tuple(sorted(value))


class CaseFolder(NamedTuple):
    root: Path
    case: CaseFile
    source: CaseSource


def _place(location: tuple[int | str, ...]) -> str:
    text = ""
    for part in location:
        if isinstance(part, int):
            text += f"[{part + 1}]"
        else:
            text += f".{part}" if text else part
    return text


def _invalid(name: str, error: ValidationError) -> InputError:
    messages = [
        ": ".join(
            part
            for part in (name, _place(item["loc"]), item["msg"].removeprefix("Value error, "))
            if part
        )
        for item in error.errors(include_url=False, include_context=False, include_input=False)
    ]
    return InputError("; ".join(messages))


def _decode(name: str, content: bytes) -> str:
    if content.startswith(codecs.BOM_UTF8):
        raise InputError(f"{name}: remove the UTF-8 byte order mark at the start of the file")
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError as error:
        raise InputError(f"{name}: not valid UTF-8 at byte {error.start}") from error


def _plain(value: object, location: tuple[int | str, ...]) -> JsonValue:
    match value:
        case dict():
            return {key: _plain(item, (*location, key)) for key, item in value.items()}
        case list():
            return [_plain(item, (*location, index)) for index, item in enumerate(value)]
        case float() if not math.isfinite(value):
            raise InputError(f"{CASE_FILE}: {_place(location)}: numbers must be finite")
        case str() | int() | float():
            return value
        case _:
            raise InputError(
                f"{CASE_FILE}: {_place(location)}: TOML dates and times are not allowed; "
                "quote the value"
            )


def _scan_line(line: str, state: str | None, depth: int) -> tuple[str | None, int]:
    index = 0
    while index < len(line):
        char = line[index]
        if state is None:
            if char == "#":
                break
            opener = line[index : index + 3]
            if opener in MULTI_LINE_QUOTES:
                state = opener
                index += 3
                continue
            state = char if char in {'"', "'"} else None
            depth += 1 if char in "[{" else -1 if char in "]}" else 0
        elif char == "\\" and state[0] == '"':
            index += 1
        elif state in MULTI_LINE_QUOTES and line.startswith(state, index):
            index += 3
            while index < len(line) and line[index] == state[0]:
                index += 1
            state = None
            continue
        elif char == state:
            state = None
        index += 1
    return (None if state in {'"', "'"} else state), depth


def _header_root(line: str) -> str:
    return next(iter(tomllib.loads(line)))


def _headers(text: str) -> list[tuple[int, str, str]]:
    headers: list[tuple[int, str, str]] = []
    state: str | None = None
    depth = 0
    for number, raw in enumerate(text.split("\n"), 1):
        line = raw.removesuffix("\r").strip()
        if state is None and depth == 0 and line.startswith("["):
            headers.append((number, _header_root(line), line))
        else:
            state, depth = _scan_line(line, state, depth)
    return headers


def _check_table_order(text: str) -> None:
    headers = _headers(text)
    positions = [index for index, (_, root, _) in enumerate(headers) if root == "phase"]
    for before, after in pairwise(positions):
        if after != before + 1:
            number, _, header = headers[after]
            other_number, _, other = headers[after - 1]
            raise InputError(
                f"{CASE_FILE}: line {number}: {header} comes after {other} on line "
                f"{other_number}; keep every phase table together in one block"
            )


def _parse_case(content: bytes) -> CaseFile:
    text = _decode(CASE_FILE, content)
    try:
        data = tomllib.loads(text)
        _check_table_order(text)
        payload = json.dumps(_plain(data, ()), ensure_ascii=False)
    except tomllib.TOMLDecodeError as error:
        raise InputError(f"{CASE_FILE}: {error}") from error
    except RecursionError as error:
        raise InputError(f"{CASE_FILE}: nested too deeply") from error
    try:
        return CaseFile.model_validate_json(payload)
    except ValidationError as error:
        raise _invalid(CASE_FILE, error) from error


def _parse_source(content: bytes) -> CaseSource:
    _decode(SOURCE_FILE, content)
    try:
        parse_json(content)
    except InputError as error:
        raise InputError(f"{SOURCE_FILE}: {error}") from error
    try:
        return CaseSource.model_validate_json(content)
    except ValidationError as error:
        raise _invalid(SOURCE_FILE, error) from error


def _check_source(case: CaseFile, source: CaseSource) -> None:
    places = [(criterion.id, place) for place, criterion in phase_places(case)]
    phase_ids = {criterion_id for criterion_id, _ in places}
    problems = [
        *(
            f"{SOURCE_FILE}: quotes.{key}: not a phase criterion id or {OPENING_PROMPT}"
            for key in sorted(set(source.quotes) - phase_ids - {OPENING_PROMPT})
        ),
        *(
            f"{SOURCE_FILE}: written_by_hand: {key} is not a phase criterion id"
            for key in sorted(set(source.written_by_hand) - phase_ids)
        ),
        *(
            f"{SOURCE_FILE}: {criterion_id} ({CASE_FILE} {place}) is in neither quotes "
            "nor written_by_hand"
            for criterion_id, place in places
            if criterion_id not in source.quotes and criterion_id not in source.written_by_hand
        ),
    ]
    if problems:
        raise InputError("; ".join(problems))


def _references(case: CaseFile) -> list[tuple[str, str | None]]:
    phase_scripts = [
        (f"{place}.verifier.script", criterion.verifier.script if criterion.verifier else None)
        for place, criterion in phase_places(case)
    ]
    after = [
        reference
        for place, criterion in after_run_places(case)
        for reference in (
            (
                f"{place}.verifier.script",
                criterion.verifier.script if criterion.verifier else None,
            ),
            (f"{place}.rubric_file", criterion.rubric_file),
        )
    ]
    metrics = [
        (f"after_the_run.metric[{index}].script", metric.script)
        for index, metric in enumerate(case.after_the_run.metric, 1)
    ]
    return [
        ("start.starting_changes", case.start.starting_changes),
        *phase_scripts,
        *after,
        *metrics,
        ("saved_files.exclude_file", case.saved_files.exclude_file),
    ]


def referenced_files(case: CaseFile) -> tuple[str, ...]:
    return tuple(sorted({path for _, path in _references(case) if path is not None}))


def _mode(root: Path, relative: str) -> int | None:
    path = root / relative
    try:
        with directory_fd(path.parent) as descriptor:
            return os.stat(path.name, dir_fd=descriptor, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return None


def _regular_file(root: Path, relative: str) -> bool:
    mode = _mode(root, relative)
    if mode is not None and not stat.S_ISREG(mode):
        raise PathError(f"Expected a regular file: {root / relative}")
    return mode is not None


def _grader_files(root: Path) -> list[str]:
    if _mode(root, GRADERS_DIR) is None:
        return []
    files: list[str] = []
    pending = [GRADERS_DIR]
    visited = 0
    while pending:
        directory = pending.pop()
        visited += 1
        with directory_fd(root / directory) as descriptor:
            for name in sorted(os.listdir(descriptor)):
                if name == IGNORED_FILE:
                    continue
                if len(files) > MAX_GRADER_FILES or visited + len(pending) > MAX_GRADER_FILES:
                    raise LimitError(
                        f"{root / GRADERS_DIR} holds more than {MAX_GRADER_FILES} files or folders"
                    )
                relative = f"{directory}/{name}"
                try:
                    validate_relative_path(relative)
                except ValueError as error:
                    raise PathError(
                        f"Unsupported file name in the case folder: {relative!r}"
                    ) from error
                mode = os.stat(name, dir_fd=descriptor, follow_symlinks=False).st_mode
                if stat.S_ISDIR(mode):
                    pending.append(relative)
                elif stat.S_ISREG(mode):
                    files.append(relative)
                else:
                    raise PathError(f"Expected a regular file or directory: {root / relative}")
    if len(files) > MAX_GRADER_FILES:
        raise LimitError(
            f"{root / GRADERS_DIR} holds more than {MAX_GRADER_FILES} files or folders"
        )
    return files


def case_folder_files(folder: CaseFolder) -> tuple[RelativePath, ...]:
    extras = [
        path
        for path in (SOLUTION_PATCH, folder.case.start.starting_changes)
        if path is not None and _regular_file(folder.root, path)
    ]
    return tuple(sorted({*_grader_files(folder.root), *extras}))


def folder_file_limit(case: CaseFile, path: str) -> int:
    if path in (SOLUTION_PATCH, case.start.starting_changes):
        return PATCH_FILE_LIMIT
    return GRADER_FILE_LIMIT


def case_root(path: Path) -> Path:
    absolute = path.absolute()
    return absolute.parent if absolute.name == CASE_FILE else absolute


def _read(path: Path) -> bytes:
    try:
        return read_bytes(path, limit=CASE_FILE_LIMIT)
    except FileNotFoundError as error:
        raise InputError(f"Missing case file: {path}") from error


def read_case_folder(root: Path) -> CaseFolder:
    case = _parse_case(_read(root / CASE_FILE))
    source = _parse_source(_read(root / SOURCE_FILE))
    _check_source(case, source)
    folder = CaseFolder(root, case, source)
    files = set(case_folder_files(folder))
    missing = [
        f"{CASE_FILE}: {place}: {path} is not a file in the case folder"
        for place, path in _references(case)
        if path is not None and path not in files
    ]
    if missing:
        raise InputError("; ".join(missing))
    return folder


EXCLUDE_LIST = TypeAdapter(Annotated[tuple[RelativePath, ...], Field(max_length=MAX_EXCLUDE_PATHS)])


def parse_exclude_file(name: str, content: bytes) -> tuple[str, ...]:
    text = _decode(name, content)
    try:
        return EXCLUDE_LIST.validate_json(text)
    except ValidationError as error:
        raise _invalid(name, error) from error


def fingerprint(case: CaseFile, source: CaseSource, files: Mapping[str, bytes]) -> str:
    return digest_fingerprint(
        case, source, {path: digest(content) for path, content in files.items()}
    )


def digest_fingerprint(case: CaseFile, source: CaseSource, digests: Mapping[str, str]) -> str:
    files: dict[str, JsonValue] = dict(digests)
    return digest(
        canonical_json(
            {
                "case": case.model_dump(mode="json"),
                "source": source.model_dump(mode="json"),
                "files": files,
            }
        )
    )


def case_fingerprint(folder: CaseFolder) -> str:
    files = {
        path: read_bytes(folder.root / path, limit=folder_file_limit(folder.case, path))
        for path in case_folder_files(folder)
    }
    return fingerprint(folder.case, folder.source, files)


def _literal_safe(value: str) -> bool:
    return (
        "\n" in value
        and "'''" not in value
        and not value.endswith("'")
        and not CONTROL_CHARACTERS.search(value.replace("\t", "").replace("\n", ""))
    )


def _string(value: str) -> str:
    if any("\ud800" <= char <= "\udfff" for char in value):
        raise InputError("Case text contains a lone surrogate, which TOML cannot store.")
    if _literal_safe(value):
        return f"'''\n{value}'''"
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _value(value: object, indent: str) -> str:
    match value:
        case str():
            return _string(value)
        case tuple():
            items = [_string(str(item)) for item in value]
            inline = f"[{', '.join(items)}]"
            if "\n" not in inline and len(inline) <= INLINE_ARRAY_WIDTH:
                return inline
            return "[\n" + "".join(f"{indent}  {item},\n" for item in items) + f"{indent}]"
        case _:
            return json.dumps(value)


def _nested(value: object) -> bool:
    return isinstance(value, StrictModel) or (
        isinstance(value, tuple) and any(isinstance(item, StrictModel) for item in value)
    )


def _keys(model: StrictModel, indent: str) -> list[str]:
    values = [(name, getattr(model, name)) for name in type(model).model_fields]
    return [
        f"{indent}{name} = {_value(value, indent)}"
        for name, value in values
        if not _nested(value) and value is not None and value is not False and value != ()
    ]


def _commented(line: str, comment: str) -> str:
    return f"{line.ljust(36)} # {comment}"


def _comment_text(value: str) -> str:
    return " ".join(CONTROL_CHARACTERS.sub(" ", value).split())


def _start(start: Start) -> list[str]:
    lines = [_commented("[start]", "what the agent under test starts from"), *_keys(start, "")]
    for command in start.setup:
        lines += ["", "[[start.setup]]", *_keys(command, "")]
        for reference in command.environment:
            lines += ["[[start.setup.environment]]", *_keys(reference, "")]
    return lines


def _section(header: str, comment: str, model: StrictModel) -> list[str]:
    keys = _keys(model, "")
    return [_commented(header, comment), *keys] if keys else []


def _verifier(table: str, verifier: Verifier | None) -> list[str]:
    return ["", f"  [{table}.verifier]", *_keys(verifier, "  ")] if verifier else []


def _phase(phase: Phase) -> list[str]:
    lines = ["[[phase]]", *_keys(phase, "")]
    for criterion in phase.criterion:
        keys = _keys(criterion, "  ")
        first = keys[0] if criterion.must else _commented(keys[0], "nice-to-have")
        lines += ["", "  [[phase.criterion]]", first, *keys[1:]]
        lines += _verifier("phase.criterion", criterion.verifier)
    for follow_up in phase.follow_up:
        lines += [
            "",
            _commented("  [[phase.follow_up]]", "sent once everything above is met"),
            *_keys(follow_up, "  "),
        ]
    return lines


def _after_the_run(after: AfterTheRun) -> list[str]:
    if after == AfterTheRun():
        return []
    lines = [
        _commented("[after_the_run]", "judged on the final files only; can't fail the run"),
        *_keys(after, ""),
    ]
    for criterion in after.criterion:
        lines += ["", "  [[after_the_run.criterion]]", *_keys(criterion, "  ")]
        lines += _verifier("after_the_run.criterion", criterion.verifier)
    for metric in after.metric:
        lines += ["", "  [[after_the_run.metric]]", *_keys(metric, "  ")]
    return lines


def write_case_toml(case: CaseFile) -> str:
    blocks = [
        [f"# Case: {_comment_text(case.title)}", *HEADER],
        _keys(case, ""),
        _start(case.start),
        _section("[user]", "the simulated user knows these; never graded", case.user),
        *(_phase(phase) for phase in case.phase),
        _section("[graders]", "graders only: given to every judge call", case.graders),
        _after_the_run(case.after_the_run),
        ["[limits]", *_keys(case.limits, "")],
        _section("[saved_files]", "what's kept of the agent's final files", case.saved_files),
    ]
    return "\n\n".join("\n".join(block) for block in blocks if block) + "\n"


def _source_json(source: CaseSource) -> bytes:
    text = json.dumps(source.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n"
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError as error:
        raise InputError(f"{SOURCE_FILE}: text contains a lone surrogate") from error


def write_case_folder(
    root: Path, case: CaseFile, source: CaseSource, extra_files: Mapping[str, bytes] | None = None
) -> None:
    _check_source(case, source)
    case_bytes = write_case_toml(case).encode("utf-8")
    source_bytes = _source_json(source)
    if _mode(root.parent, root.name) is not None:
        raise ConflictError(f"Case folder already exists: {root}")
    staged = root.parent / f".{root.name}.{uuid4().hex}.tmp"
    try:
        atomic_write(staged / CASE_FILE, case_bytes, replace=False)
        atomic_write(staged / SOURCE_FILE, source_bytes, replace=False)
        for name, content in (extra_files or {}).items():
            atomic_write(staged / name, content, replace=False)
        publish_directory(staged, root)
    except FileExistsError as error:
        raise ConflictError(f"Case folder already exists: {root}") from error
    finally:
        shutil.rmtree(staged, ignore_errors=True)
