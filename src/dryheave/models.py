import re
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Annotated, Literal, Self, get_args

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SerializerFunctionWrapHandler,
    StringConstraints,
    field_validator,
    model_serializer,
    model_validator,
)

from dryheave.constants import MAX_RELATIVE_PATH_LENGTH
from dryheave.errors import InputError

ObjectId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
RunId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
NAME_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$"
Name = Annotated[str, StringConstraints(pattern=NAME_PATTERN)]
EnvName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]
AliasName = Annotated[
    str,
    StringConstraints(pattern=r"^(?:[a-z][a-z0-9-]{0,31}/)?[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$"),
]
PositiveInt = Annotated[int, Field(gt=0)]
NonnegativeInt = Annotated[int, Field(ge=0)]


def validate_relative_path(value: str) -> str:
    parts = value.split("/")
    if (
        not value
        or len(value) > MAX_RELATIVE_PATH_LENGTH
        or any(part in {"", ".", ".."} for part in parts)
        or "\\" in value
        or ":" in value
        or re.search(r"[\x00-\x1f\x7f]", value)
        or PurePosixPath(value).is_absolute()
    ):
        raise ValueError("expected a normalized relative POSIX file path")
    return value


RelativePath = Annotated[str, AfterValidator(validate_relative_path)]


def is_name(value: str) -> bool:
    return re.fullmatch(NAME_PATTERN, value) is not None


def text_window(length: int, offset: int, limit: int) -> tuple[int, int | None, bool]:
    end = min(length, offset + limit)
    return end, end if end < length else None, offset > 0 or end < length


def checked_name(noun: str, value: str) -> str:
    if not is_name(value):
        raise InputError(
            f"{noun} {value!r} must start with a letter or digit and use only letters, digits, "
            "'.', '_' and '-' (at most 128 characters)."
        )
    return value


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)

    @field_validator("schema_version", mode="before", check_fields=False)
    @classmethod
    def integer_schema_version(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("schema version must be an integer")
        return value


class ObjectKind(StrEnum):
    SESSION = "session"
    REPOSITORY = "repository"
    VOICE = "voice"
    CASE = "case"
    PROFILE = "profile"
    BENCH = "bench"
    SIMULATED_USER = "simulated-user"
    SCORING = "scoring"
    RESULT = "result"
    CAPTURE = "capture"
    QUARANTINE = "quarantine"
    GRADING_EVIDENCE = "grading-evidence"
    RED_GREEN = "red-green"
    RED_GREEN_EVIDENCE = "red-green-evidence"
    PORTABLE_REPORT = "portable-report"


class AgentKind(StrEnum):
    CLAUDE = "claude"
    CODEX = "codex"
    DROID = "droid"
    PI = "pi"
    OPENCODE = "opencode"


Effort = Literal["minimal", "low", "medium", "high", "xhigh", "max", "ultra"]
EFFORTS: tuple[str, ...] = get_args(Effort)
ROLE = re.compile(r"^([^@,\s]+)(?:@([a-z]+))?$")


def role_problem(text: str, efforts: tuple[str, ...] = EFFORTS) -> str | None:
    match = ROLE.fullmatch(text.strip())
    if match is None:
        return f"expected MODEL or MODEL@EFFORT, got {text!r}"
    if match[2] is not None and match[2] not in efforts:
        return f"effort {match[2]!r} is not one of {', '.join(efforts)}"
    return None


class TrialStage(StrEnum):
    RESERVED = "reserved"
    PREPARING = "preparing"
    LAUNCHING = "launching"
    INTERACTING = "interacting"
    STOPPING = "stopping"
    CAPTURED = "captured"
    CHECKED = "checked"
    GRADING = "grading"
    FINISHED = "finished"


class Manifest(StrictModel):
    schema_version: Literal[1] = 1
    kind: ObjectKind
    payload: dict[str, JsonValue]
    files: dict[RelativePath, ObjectId] = Field(default_factory=dict)
    references: tuple[ObjectId, ...] = ()

    @field_validator("files")
    @classmethod
    def no_file_ancestors(cls, value: dict[str, str]) -> dict[str, str]:
        names = set(value)
        for name in names:
            if any(str(parent) in names for parent in PurePosixPath(name).parents):
                raise ValueError("file paths overlap as ancestors")
        return value

    @field_validator("references")
    @classmethod
    def ordered_unique_references(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if tuple(sorted(set(value))) != value:
            raise ValueError("references must be unique and sorted")
        return value


class AliasIndex(StrictModel):
    schema_version: Literal[1] = 1
    aliases: dict[AliasName, ObjectId] = Field(default_factory=dict)


class EnvironmentReference(StrictModel):
    name: EnvName
    source: Literal["inherited"] = "inherited"


class CommandSpec(StrictModel):
    argv: tuple[str, ...] = Field(min_length=1)
    cwd: RelativePath | Literal["."] = "."
    timeout_seconds: PositiveInt = 60
    max_output_bytes: PositiveInt = 1024 * 1024
    environment: tuple[EnvironmentReference, ...] = ()

    @field_validator("argv")
    @classmethod
    def valid_arguments(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value[0].strip() or any("\x00" in argument for argument in value):
            raise ValueError("argv needs an executable and cannot contain NUL bytes")
        return value

    @field_validator("environment")
    @classmethod
    def distinct_environment(
        cls, value: tuple[EnvironmentReference, ...]
    ) -> tuple[EnvironmentReference, ...]:
        if len({item.name for item in value}) != len(value):
            raise ValueError("environment reference names must be unique")
        return value


class EvidenceReference(StrictModel):
    session_id: ObjectId
    event_id: Name
    visibility: Literal["agent", "curator", "judge"]


class TokenUsage(StrictModel):
    uncached_input: NonnegativeInt | None = None
    cache_read: NonnegativeInt | None = None
    cache_write: NonnegativeInt | None = None
    cache_write_1h: NonnegativeInt | None = None
    output: NonnegativeInt | None = None
    reasoning: NonnegativeInt | None = None
    provenance: str = Field(min_length=1)

    @model_validator(mode="after")
    def reasoning_is_subset(self) -> Self:
        if self.reasoning is not None and self.output is not None and self.reasoning > self.output:
            raise ValueError("reasoning tokens exceed output tokens")
        return self

    @model_validator(mode="after")
    def cache_write_1h_is_subset(self) -> Self:
        if (
            self.cache_write_1h is not None
            and self.cache_write is not None
            and self.cache_write_1h > self.cache_write
        ):
            raise ValueError("1-hour cache-write tokens exceed cache-write tokens")
        return self

    @model_serializer(mode="wrap")
    def serialized(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        value: dict[str, object] = handler(self)
        if self.cache_write_1h is None:
            value.pop("cache_write_1h", None)
        return value


class RunMetadata(StrictModel):
    schema_version: Literal[1] = 1
    run_id: RunId
    bench_id: ObjectId
    created_at: AwareDatetime
    store_root: str = Field(min_length=1)


class JournalEvent(StrictModel):
    schema_version: Literal[1] = 1
    sequence: PositiveInt
    previous_hash: ObjectId | None
    timestamp: AwareDatetime
    event: Name
    trial_id: Name | None = None
    attempt_id: Name | None = None
    data: dict[str, JsonValue] = Field(default_factory=dict)


class RunCheckpoint(StrictModel):
    schema_version: Literal[1] = 1
    run_id: RunId
    bench_id: ObjectId
    sequence: NonnegativeInt
    event_hash: ObjectId | None
    state: dict[str, JsonValue]

    @model_validator(mode="after")
    def sequence_has_hash(self) -> Self:
        if (self.sequence == 0) != (self.event_hash is None):
            raise ValueError("a nonzero sequence requires an event hash")
        return self


def object_id(value: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("expected a lowercase SHA-256 object ID")
    return value
