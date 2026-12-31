from collections.abc import Iterable
from pathlib import Path
from typing import ClassVar, Literal

from pydantic import Field

from dryheave.drivers.models import ProcessIdentity
from dryheave.models import StrictModel

type Operation = Literal["prepare", "run", "state", "type", "press", "close"]

STDERR_LOG = "terminal-stderr.log"
# Files a terminal process leaves in the runtime, for a dryheave that has to pick up after both.
LAUNCHING_MARKER = "terminal-launching"
ENDED_MARKER = "terminal-ended"
# Exit code of a terminal process whose recording, trace or process tree was not finished.
UNFINISHED_EXIT = 3


class Request(StrictModel):
    operation: ClassVar[Operation]


class Prepare(Request):
    operation = "prepare"


class Run(Request):
    operation = "run"
    argv: tuple[str, ...] = Field(min_length=1, strict=False)
    cwd: str
    cols: int
    rows: int
    environment: dict[str, str]


class State(Request):
    operation = "state"
    # Processes seen by dryheave, which the terminal process then ends as well.
    owned: tuple[ProcessIdentity, ...] = Field(default=(), strict=False)


class Type(Request):
    operation = "type"
    text: str


class Press(Request):
    operation = "press"
    key: str


class Close(Request):
    operation = "close"


def terminal_loss(runtime: Path) -> str | None:
    if not (runtime / LAUNCHING_MARKER).exists():
        return None
    try:
        closed = (runtime / ENDED_MARKER).read_text() == "closed"
    except FileNotFoundError:
        return "terminal_process_died"
    return None if closed else "terminal_close_unfinished"


def agent_unaccounted(
    runtime: Path, terminal: ProcessIdentity, owned: Iterable[ProcessIdentity]
) -> bool:
    return (
        (runtime / LAUNCHING_MARKER).exists()
        and not (runtime / ENDED_MARKER).exists()
        and not any(identity.parent_pid == terminal.pid for identity in owned)
    )
