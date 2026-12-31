import json
import os
import queue
import selectors
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Literal

from pydantic import JsonValue

from dryheave.drivers.terminal_protocol import STDERR_LOG, Request
from dryheave.errors import InputError
from dryheave.logs.base import mapping
from dryheave.serialization import parse_json

CHILD_MODULE = "dryheave.drivers.terminal_child"
WRITE_BYTES = 65536

type Break = Literal["timeout", "ended", "hung_up", "output_limit", "malformed"]
type Outcome = Literal["answered", "refused", "unsent"] | Break


@dataclass(frozen=True)
class Reply:
    outcome: Outcome
    data: dict[str, JsonValue] = field(default_factory=dict)


def child_command(session: str, runtime: Path, cleanup_seconds: float) -> tuple[str, ...]:
    return (sys.executable, "-P", "-m", CHILD_MODULE, session, str(runtime), str(cleanup_seconds))


def child_environment(import_path: Sequence[str]) -> dict[str, str]:
    return {
        "PATH": os.defpath,
        "PYTHONPATH": os.pathsep.join(entry for entry in import_path if os.path.isabs(entry)),
    }


class TerminalLink:
    def __init__(self, command: tuple[str, ...], runtime: Path, *, max_reply_bytes: int) -> None:
        self.max_reply_bytes = max_reply_bytes
        self.sequence = 0
        self.broken: Break | None = None
        with (runtime / STDERR_LOG).open("xb") as errors:
            self.process = subprocess.Popen(
                command,
                cwd=runtime,
                env=child_environment(sys.path),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=errors,
                start_new_session=True,
            )
        if self.process.stdin is None or self.process.stdout is None:
            raise InputError("Failed to allocate terminal pipes.")
        self.pid = self.process.pid
        self.requests = self.process.stdin
        self.output = self.process.stdout
        os.set_blocking(self.requests.fileno(), False)
        self.replies: queue.Queue[dict[str, JsonValue] | Break] = queue.Queue()
        self.reader = threading.Thread(target=self._read, args=(self.output,), daemon=True)
        self.reader.start()

    def _read(self, output: BinaryIO) -> None:
        while line := output.readline(self.max_reply_bytes + 1):
            if len(line) > self.max_reply_bytes:
                self.replies.put("output_limit")
                break
            try:
                self.replies.put(parse_json(line))
            except InputError:
                self.replies.put("malformed")
                break
        else:
            self.replies.put("ended")
        # A child blocked on a full pipe could not see the end of its requests.
        while output.read(WRITE_BYTES):
            pass

    def request(self, request: Request, *, seconds: float) -> Reply:
        if self.broken is not None:
            return Reply("unsent", {"after": self.broken})
        self.sequence += 1
        deadline = time.monotonic() + seconds
        line = json.dumps(
            {
                "id": self.sequence,
                "operation": request.operation,
                "arguments": request.model_dump(),
            }
        ).encode()
        self.broken = self._send(line + b"\n", deadline)
        if self.broken is not None:
            return Reply("unsent", {"after": self.broken})
        while self.broken is None:
            try:
                reply = self.replies.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                return Reply("timeout")
            if isinstance(reply, str):
                self.broken = reply
            elif reply.get("id") == self.sequence:
                if reply.get("ok") is True:
                    return Reply("answered", mapping(reply.get("data")))
                return Reply("refused", mapping(reply.get("error")))
        return Reply(self.broken)

    def _send(self, line: bytes, deadline: float) -> Break | None:
        with selectors.DefaultSelector() as selector:
            selector.register(self.requests, selectors.EVENT_WRITE)
            sent = 0
            while sent < len(line):
                if not selector.select(max(0, deadline - time.monotonic())):
                    return "timeout"
                try:
                    sent += os.write(self.requests.fileno(), line[sent : sent + WRITE_BYTES])
                except BlockingIOError:
                    continue
                except BrokenPipeError:
                    return "ended"
        return None

    def hang_up(self) -> None:
        self.broken = self.broken or "hung_up"
        self.requests.close()

    def terminate(self) -> None:
        self.process.terminate()

    def wait_exit(self, *, within: float) -> int | None:
        with suppress(subprocess.TimeoutExpired):
            self.process.wait(timeout=within)
        return self.process.returncode

    def release(self, *, within: float) -> None:
        deadline = time.monotonic() + within
        self.hang_up()
        if self.wait_exit(within=within) is not None:
            self.reader.join(timeout=max(0, deadline - time.monotonic()))
        if not self.reader.is_alive():
            self.output.close()
