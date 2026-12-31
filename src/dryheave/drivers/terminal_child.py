import argparse
import asyncio
import dataclasses
import json
import os
import signal
import sys
import threading
import time
import traceback
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import BinaryIO

import psutil
import tui_test
from pydantic import JsonValue, ValidationError

from dryheave.drivers.models import ProcessIdentity
from dryheave.drivers.terminal_protocol import (
    ENDED_MARKER,
    LAUNCHING_MARKER,
    UNFINISHED_EXIT,
    Close,
    Prepare,
    Press,
    Request,
    Run,
    State,
    Type,
)
from dryheave.errors import InputError, LimitError
from dryheave.logs.base import mapping
from dryheave.process_ownership import ProcessOwner
from dryheave.serialization import parse_json, validation_message

SCAN_SECONDS = 1.0
MAX_PROCESSES = 4096
MAX_OBSERVATIONS = 100_000

type Data = dict[str, JsonValue]
type Handler = Callable[[Mapping[str, JsonValue]], Awaitable[Data]]


def _handler[T: Request](
    model: type[T], operation: Callable[[T], Awaitable[Data]]
) -> tuple[str, Handler]:
    async def handle(arguments: Mapping[str, JsonValue]) -> Data:
        try:
            parsed = model.model_validate(arguments)
        except ValidationError as error:
            raise InputError(validation_message(error)) from error
        return await operation(parsed)

    return model.operation, handle


class TerminalChild:
    def __init__(self, session: str, runtime: Path, cleanup_seconds: float) -> None:
        self.runtime = runtime
        self.cleanup_seconds = cleanup_seconds
        self.close_failed = False
        self.terminal = tui_test.TuiTest(
            session,
            recording=tui_test.AutomaticRecording(directory=str(runtime / "recordings")),
            trace=tui_test.TraceOptions(mode="on", directory=str(runtime / "traces")),
        )
        self.owner = ProcessOwner(
            max_processes=MAX_PROCESSES, max_observations=MAX_OBSERVATIONS, interval=SCAN_SECONDS
        )
        self.handlers: dict[str, Handler] = dict(
            (
                _handler(Prepare, self.prepare),
                _handler(Run, self.run),
                _handler(State, self.state),
                _handler(Type, self.type),
                _handler(Press, self.press),
                _handler(Close, self.close),
            )
        )

    async def prepare(self, _request: Prepare) -> Data:
        # Loads the native library before `run` replaces the environment it is located through.
        await tui_test.sessions()
        return {"version": tui_test.__version__}

    async def run(self, request: Run) -> Data:
        program, *rest = request.argv
        (self.runtime / LAUNCHING_MARKER).touch()
        os.environ.clear()
        os.environ.update(request.environment)
        try:
            opened = await self.terminal.run(
                program,
                *rest,
                cwd=request.cwd,
                cols=request.cols,
                rows=request.rows,
                wait_ready=False,
            )
        finally:
            self.claim_children()
        return {"shell_pid": opened["shell_pid"], "recording": opened["recording"]}

    async def state(self, request: State) -> Data:
        self.claim(request.owned)
        return dataclasses.asdict(await self.terminal.state())

    async def type(self, request: Type) -> Data:
        await self.terminal.type(request.text)
        return {}

    async def press(self, request: Press) -> Data:
        await self.terminal.press(request.key)
        return {}

    async def close(self, _request: Close) -> Data:
        with suppress(LimitError):
            self.owner.scan()
        try:
            await self.terminal.close()
        except tui_test.NoSessionError:
            pass
        except tui_test.TuiTestError:
            # The library forgets the session, so a second close would succeed.
            self.close_failed = True
            traceback.print_exc()
            raise
        return {}

    def claim(self, identities: Iterable[ProcessIdentity]) -> None:
        for identity in identities:
            with suppress(LimitError, OSError, psutil.Error):
                process = psutil.Process(identity.pid)
                if process.pid != os.getpid() and process.create_time() == identity.created:
                    self.owner.add(process)

    def claim_children(self) -> None:
        with suppress(LimitError, OSError, psutil.Error):
            for process in psutil.Process().children(recursive=True):
                with suppress(psutil.NoSuchProcess):
                    self.owner.add(process)

    async def answer(self, request: Data) -> Data:
        try:
            operation = self.handlers.get(str(request.get("operation")))
            if operation is None:
                raise InputError("Unknown terminal operation.")
            data = await operation(mapping(request.get("arguments")))
        except Exception as error:  # noqa: BLE001
            return {
                "id": request.get("id"),
                "ok": False,
                "error": {"kind": type(error).__name__, "message": str(error)},
            }
        return {"id": request.get("id"), "ok": True, "data": data}

    async def end(self, unanswered: set[asyncio.Task[None]]) -> bool:
        share = self.cleanup_seconds / 4
        deadline = time.monotonic() + self.cleanup_seconds
        closed = False
        try:
            async with asyncio.timeout(self.cleanup_seconds - share):
                if unanswered:
                    await asyncio.wait(unanswered, timeout=share)
                self.claim_children()
                await self.close(Close())
                closed = True
        except TimeoutError:
            traceback.print_exc()
        except tui_test.TuiTestError:
            pass
        finally:
            self.claim_children()
            stopped = self.owner.stop(
                timeout=max(share, deadline - time.monotonic()), terminal_closed=closed
            ).known_writers_stopped
        closed = closed and not self.close_failed
        if stopped:
            (self.runtime / ENDED_MARKER).write_text("closed" if closed else "unfinished")
        return closed and stopped


def _read(stream: BinaryIO, deliver: Callable[[bytes | None], None]) -> None:
    for line in stream:
        deliver(line)
    deliver(None)


async def serve(child: TerminalChild, requests: BinaryIO, replies: BinaryIO) -> bool:
    loop = asyncio.get_running_loop()
    lines: asyncio.Queue[bytes | None] = asyncio.Queue()
    loop.add_signal_handler(signal.SIGTERM, lines.put_nowait, None)
    threading.Thread(
        target=_read,
        args=(requests, lambda line: loop.call_soon_threadsafe(lines.put_nowait, line)),
        daemon=True,
    ).start()
    unanswered: set[asyncio.Task[None]] = set()

    async def respond(request: Data) -> None:
        reply = await child.answer(request)
        with suppress(BrokenPipeError):
            replies.write(json.dumps(reply).encode() + b"\n")
            replies.flush()

    try:
        while (line := await lines.get()) is not None:
            try:
                request = mapping(parse_json(line))
            except InputError:
                break
            task = asyncio.create_task(respond(request))
            unanswered.add(task)
            task.add_done_callback(unanswered.discard)
    finally:
        closed = await child.end(unanswered)
    return closed


async def _serve_and_exit(child: TerminalChild, replies: BinaryIO) -> None:
    code = 1
    try:
        code = 0 if await serve(child, sys.stdin.buffer, replies) else UNFINISHED_EXIT
    except Exception:  # noqa: BLE001
        traceback.print_exc()
    sys.stderr.flush()
    # A hung native call must not keep this process alive through loop or interpreter shutdown.
    os._exit(code)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("session")
    parser.add_argument("runtime", type=Path)
    parser.add_argument("cleanup_seconds", type=float)
    arguments = parser.parse_args()
    # Python ignores this signal, and the agent would inherit that.
    signal.signal(signal.SIGXFSZ, signal.SIG_DFL)
    # The native library may print; only replies belong on the pipe.
    replies = os.fdopen(os.dup(sys.stdout.fileno()), "wb")
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    child = TerminalChild(arguments.session, arguments.runtime, arguments.cleanup_seconds)
    asyncio.run(_serve_and_exit(child, replies))


if __name__ == "__main__":
    main()
