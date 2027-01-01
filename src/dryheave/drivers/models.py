import re
from typing import Literal, Self

from pydantic import (
    Field,
    JsonValue,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from dryheave.models import ObjectId, StrictModel, TokenUsage


class DriverLimits(StrictModel):
    duration_seconds: float = Field(default=180, gt=0, le=86400)
    command_seconds: float = Field(default=5, gt=0, le=60)
    poll_seconds: float = Field(default=0.1, ge=0.01, le=5)
    cleanup_seconds: float = Field(default=3, gt=0, le=30)
    max_polls: int = Field(default=4000, gt=0, le=100000)
    max_log_bytes: int = Field(default=16 * 1024 * 1024, gt=0, le=128 * 1024 * 1024)
    max_artifact_bytes: int = Field(default=64 * 1024 * 1024, gt=0, le=512 * 1024 * 1024)
    max_events: int = Field(default=20000, gt=0, le=100000)
    max_files: int = Field(default=256, gt=0, le=10000)
    max_depth: int = Field(default=12, gt=0, le=32)
    max_input_bytes: int = Field(default=32000, gt=0, le=65536)
    max_command_bytes: int = Field(default=1024 * 1024, gt=0, le=8 * 1024 * 1024)
    max_processes: int = Field(default=256, gt=0, le=4096)

    @classmethod
    def for_duration(cls, seconds: float) -> "DriverLimits":
        return cls(
            duration_seconds=seconds, max_polls=min(100_000, max(4000, int(seconds / 0.1) + 1000))
        )


class Screen(StrictModel):
    text: str
    exited: int | None
    cols: int = Field(default=120, gt=0, le=1000)
    rows: int = Field(default=40, gt=0, le=1000)
    ready: bool = False
    cwd: str | None = None
    cursor: dict[str, JsonValue] = Field(default_factory=dict)


class FileCursor(StrictModel):
    device: int
    inode: int
    offset: int
    line: int


class EventCursor(StrictModel):
    sequence: int = 0
    files: dict[str, FileCursor] = Field(default_factory=dict)


class NativeEvent(StrictModel):
    sequence: int = 0
    source: str = ""
    line: int = 0
    kind: Literal[
        "metadata",
        "accepted",
        "started",
        "assistant",
        "completed",
        "aborted",
        "usage",
        "tool",
        "hook",
        "unsupported",
    ]
    session_id: str | None = None
    parent_session_id: str | None = None
    thread_id: str | None = None
    turn_id: str | None = None
    root_turn_id: str | None = None
    native_id: str | None = None
    parent_id: str | None = None
    text: str = ""
    data: dict[str, JsonValue] = Field(default_factory=dict)


COMMAND_DISPLAY_CHARS = 240


class StalledCall(StrictModel):
    tool_call_id: str
    tool_name: str
    command: str = Field(max_length=COMMAND_DISPLAY_CHARS)
    thread_id: str
    parent_thread_id: str | None = None
    agent_kind: Literal["main", "subagent"] = "main"
    agent_name: str | None = None
    agent_type: str | None = None
    status: Literal["open", "finished"]
    reported_after_seconds: float | None = Field(default=None, ge=0)
    duration_seconds: float = Field(ge=0)
    at_timeout: bool = False

    @model_serializer(mode="wrap")
    def serialized(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        value: dict[str, object] = handler(self)
        for name in ("parent_thread_id", "agent_name", "agent_type", "reported_after_seconds"):
            if getattr(self, name) is None:
                value.pop(name, None)
        if not self.at_timeout:
            value.pop("at_timeout", None)
        return value


class NativeUsage(StrictModel):
    identity: str
    session_id: str | None
    thread_id: str | None
    turn_id: str | None
    root_turn_id: str | None
    response_id: str | None
    source: str
    line: int
    accounting: Literal["response", "cumulative", "superseded", "unknown"]
    usage: TokenUsage | None
    raw: dict[str, JsonValue]


class Submission(StrictModel):
    submission_id: str
    prompt_sha256: ObjectId
    cursor: EventCursor
    root_session_id: str | None
    policy: Literal["conversation", "curated-native-command"] = "conversation"


class UsageObservation(StrictModel):
    records: tuple[NativeUsage, ...]
    unattributed: tuple[NativeUsage, ...]
    session_graph: dict[str, str | None]
    missing_session_usage: tuple[str, ...]
    coverage: Literal["partial"] = "partial"
    reason: str = "Native logs do not establish an exhaustive descendant or usage inventory; unknown usage remains unknown."


class Observation(StrictModel):
    state: Literal[
        "starting",
        "ready",
        "working",
        "accepted",
        "completed",
        "question",
        "structured_input",
        "approval",
        "unsupported",
        "cancelled",
        "timeout",
        "exited",
        "delivery_uncertain",
        "partial_input",
        "error",
    ]
    reason: str
    submission_id: str | None = None
    session_id: str | None = None
    turn_id: str | None = None
    accepted_id: str | None = None
    text: str = ""
    evidence: tuple[int, ...] = ()


class ProcessIdentity(StrictModel):
    pid: int
    created: float
    parent_pid: int | None = None


# The terminal is gone and its tree stopped, but this attempt's evidence may be incomplete.
CLOSED_WITH_LOSS = frozenset({"terminal_close_unfinished", "terminal_process_died"})


class CleanupReport(StrictModel):
    terminal_closed: bool
    known_writers_stopped: bool
    logs_drained: bool = False
    owned: tuple[ProcessIdentity, ...] = ()
    survivors: tuple[ProcessIdentity, ...] = ()
    errors: tuple[str, ...] = ()
    coverage: Literal["partial-native", "fixture"] = "partial-native"
    limitation: str = "Unobserved descendants that detach between process scans remain outside cleanup visibility."


class LaunchObservation(StrictModel):
    transport: str
    transport_version: str
    session: str
    runtime: str
    requested_profile_id: ObjectId
    requested_argv: tuple[str, ...]
    requested_cwd: str
    observed_session_id: str | None = None
    observed_version: str | None = None
    observed_model: str | None = None
    observed_effort: str | None = None
    observed_cwd: str | None = None
    effective_permissions: str | None = None
    daemon: ProcessIdentity | None = None


class DialogRow(StrictModel):
    kind: Literal["option", "text", "submit"]
    label: str
    checked: bool | None = None


class QuestionDialog(StrictModel):
    kind: Literal["question", "review"]
    question: str
    rows: tuple[DialogRow, ...] = Field(min_length=1)
    focused: int | None
    multi_select: bool = False
    tabbed: bool = False
    complete: bool = True

    @property
    def options(self) -> tuple[str, ...]:
        return tuple(row.label for row in self.rows if row.kind == "option")

    @property
    def allows_text(self) -> bool:
        return any(row.kind == "text" for row in self.rows)


class DialogSelection(StrictModel):
    choices: tuple[str, ...] = ()
    text: str | None = None


ScreenKey = Literal["Up", "Down", "Space", "Enter", "1", "2", "3", "4", "5", "6", "7", "8", "9"]
MAX_SCREEN_TEXT = 2000


class ScreenAction(StrictModel):
    key: ScreenKey | None = None
    text: str | None = Field(default=None, min_length=1, max_length=MAX_SCREEN_TEXT)

    @model_serializer(mode="wrap")
    def serialized(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        value: dict[str, object] = handler(self)
        return {name: item for name, item in value.items() if item is not None}

    @model_validator(mode="after")
    def single(self) -> Self:
        if (self.key is None) == (self.text is None):
            raise ValueError("a screen action presses one key or types one text")
        if self.text is not None and (
            not self.text.strip()
            or re.search(r"[\x00-\x1f\x7f]", self.text)
            or self.text.lstrip().startswith(("/", "!", "$"))
        ):
            raise ValueError(
                "screen text is one line without control characters or native commands"
            )
        return self
