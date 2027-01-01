import os
import re
import threading
import time
import uuid
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from types import TracebackType
from typing import Literal, Self

import psutil
from pydantic import JsonValue

from dryheave.constants import MAX_RUNTIME_PATH_BYTES
from dryheave.drivers.artifacts import ArtifactWriter
from dryheave.drivers.base import DeliveryUncertain, TerminalTimeoutError, TransportError
from dryheave.drivers.models import (
    CleanupReport,
    DriverLimits,
    LaunchObservation,
    ProcessIdentity,
    Screen,
)
from dryheave.drivers.terminal_link import TerminalLink, child_command
from dryheave.drivers.terminal_protocol import (
    STDERR_LOG,
    UNFINISHED_EXIT,
    Close,
    Prepare,
    Press,
    Request,
    Run,
    State,
    Type,
    agent_unaccounted,
)
from dryheave.errors import InputError, LimitError
from dryheave.logs.base import mapping, string
from dryheave.models import AgentKind
from dryheave.process_ownership import ProcessOwner
from dryheave.profile_models import LaunchPlan
from dryheave.tui_test_release import (
    TUI_TEST_ACTION,
    TUI_TEST_SUPPORTED,
    packaged_tui_test_version,
    supported_tui_test,
)

COLUMNS = 120
ROWS = 40
START_ALLOWANCE_SECONDS = 15
EXIT_ALLOWANCE_SECONDS = 1
DIALOG_KEYS = frozenset({"Up", "Down", "Space", "Enter", *"123456789"})
TYPING_SECONDS_PER_CHARACTER = 0.05

type CloseFailure = Literal[
    "terminal_close_failed", "terminal_close_unfinished", "terminal_process_died"
]


class TuiTestTerminal:
    def __init__(self, runtime: Path, *, limits: DriverLimits | None = None) -> None:
        self.runtime = runtime.absolute()
        if len(os.fsencode(self.runtime)) > MAX_RUNTIME_PATH_BYTES:
            raise InputError("TUI_TEST_HOME must be at most 70 bytes for portable Unix sockets.")
        self.limits = limits or DriverLimits()
        self.session = "s" + uuid.uuid4().hex[:8]
        self.artifacts = ArtifactWriter(self.runtime, self.limits.max_artifact_bytes)
        self.owner = ProcessOwner(
            max_processes=self.limits.max_processes, max_observations=self.limits.max_events
        )
        self.calls = 0
        self.owner_pid = os.getpid()
        self.deadline_lock = threading.Lock()
        self.deadline = time.monotonic() + self.limits.duration_seconds
        self.shared: set[ProcessIdentity] = set()
        self.hung = False
        self.agent: AgentKind | None = None
        self.link: TerminalLink | None = None
        self.terminal: ProcessIdentity | None = None
        self.closed: CleanupReport | None = None
        self.watchdog_stop = threading.Event()
        self.watchdog_error: str | None = None
        self.watchdog_timed_out = False
        self.watchdog = threading.Thread(target=self._watch, daemon=True)
        self.watchdog.start()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        _kind: type[BaseException] | None,
        _value: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        self.close()

    def extend_deadline(self, seconds: float) -> None:
        if not seconds:
            return
        with self.deadline_lock:
            self.deadline += seconds

    def _deadline(self) -> float:
        with self.deadline_lock:
            return self.deadline

    def _check(self) -> None:
        if os.getpid() != self.owner_pid:
            raise TransportError("Terminal operations require their original persistent owner.")
        if self.closed is not None:
            raise TransportError("Terminal is closed.")
        if self.watchdog_error is not None:
            if self.watchdog_timed_out:
                raise TerminalTimeoutError(self.watchdog_error)
            raise LimitError(self.watchdog_error)
        if time.monotonic() >= self._deadline():
            raise TerminalTimeoutError("Terminal lifetime limit exceeded.")

    def _call(self, request: Request, *, allowance: float = 0) -> dict[str, JsonValue]:
        if self.link is None:
            raise TransportError("Terminal is not started.")
        self._check()
        self.calls += 1
        if self.calls > self.limits.max_polls:
            raise LimitError("Terminal command count exceeded its polling limit.")
        seconds = min(self.limits.command_seconds + allowance, self._deadline() - time.monotonic())
        reply = self.link.request(request, seconds=seconds)
        self.artifacts.record(
            "command",
            {"operation": request.operation, "outcome": reply.outcome, "response": reply.data},
        )
        if reply.outcome == "answered":
            return reply.data
        if self.watchdog_error is not None:
            if self.watchdog_timed_out:
                raise TerminalTimeoutError(self.watchdog_error)
            raise LimitError(self.watchdog_error)
        if self.watchdog_timed_out or time.monotonic() >= self._deadline():
            raise TerminalTimeoutError("Terminal lifetime limit exceeded.")
        if reply.outcome == "refused":
            raise TransportError(
                "Terminal rejected the requested operation; see retained command evidence."
            )
        if reply.outcome == "unsent":
            raise TransportError("The terminal process can no longer be reached.")
        raise DeliveryUncertain(
            f"Terminal command ended without a delivery acknowledgement ({reply.outcome})."
        )

    def start(self, plan: LaunchPlan, environment: Mapping[str, str]) -> LaunchObservation:
        try:
            return self._start(plan, environment)
        except BaseException:
            self.close()
            raise

    def _start(self, plan: LaunchPlan, environment: Mapping[str, str]) -> LaunchObservation:
        self._check()
        if self.link is not None or not plan.launchable:
            raise InputError("Terminal needs one launchable, unused LaunchPlan.")
        packaged = packaged_tui_test_version()
        if packaged is None:
            raise TransportError(f"The tui-test package is missing. {TUI_TEST_ACTION}")
        self.agent = plan.agent
        self.link = TerminalLink(
            child_command(self.session, self.runtime, self.limits.cleanup_seconds),
            self.runtime,
            max_reply_bytes=self.limits.max_command_bytes,
        )
        try:
            self.terminal = self.owner.add(psutil.Process(self.link.pid))
        except psutil.NoSuchProcess as error:
            raise self._not_started(error) from error
        intended = LaunchObservation(
            transport="tui-test",
            transport_version=packaged,
            session=self.session,
            runtime=str(self.runtime),
            requested_profile_id=plan.profile_id,
            requested_argv=plan.argv,
            requested_cwd=plan.cwd,
            daemon=self.terminal,
        )
        self.artifacts.record("launch-intent", intended)
        observed = intended.model_copy(update={"transport_version": self._prepare()})
        self._call(
            Run(
                argv=plan.argv,
                cwd=plan.cwd,
                cols=COLUMNS,
                rows=ROWS,
                environment={**environment, "TUI_TEST_HOME": str(self.runtime)},
            ),
        )
        self.owner.scan()
        self.artifacts.record("launch-observed", observed)
        return observed

    def _prepare(self) -> str:
        try:
            data = self._call(Prepare(), allowance=START_ALLOWANCE_SECONDS)
        except TransportError as error:
            raise self._not_started(error) from error
        version = string(data.get("version"))
        if version is None or not supported_tui_test(version):
            raise TransportError(
                f"The installed tui-test package is not supported ({TUI_TEST_SUPPORTED})."
                f" {TUI_TEST_ACTION}"
            )
        return version

    def _not_started(self, reason: Exception) -> TransportError:
        return TransportError(
            f"The terminal process did not start: {reason} See {self.runtime / STDERR_LOG}."
        )

    def _unshared(self) -> tuple[ProcessIdentity, ...]:
        return tuple(item for item in self.owner.snapshot() if item not in self.shared)

    def _read_state(self) -> dict[str, JsonValue]:
        processes = self._unshared()
        data = self._call(State(owned=processes))
        self.shared.update(processes)
        return data

    def state(self) -> Screen:
        try:
            data = self._read_state()
        except DeliveryUncertain:
            data = self._read_state()
        if (
            not isinstance(data.get("text"), str)
            or (data.get("exited") is not None and type(data.get("exited")) is not int)
            or "exited" not in data
        ):
            raise TransportError("Terminal state is missing valid text or nullable exit status.")
        screen = Screen.model_validate(
            {
                "text": data["text"],
                "exited": data["exited"],
                "cols": data.get("cols", COLUMNS),
                "rows": data.get("rows", ROWS),
                "ready": data.get("ready") is True,
                "cwd": string(data.get("cwd")),
                "cursor": mapping(data.get("cursor")),
            }
        )
        self.owner.scan()
        self.artifacts.record("screen", screen)
        return screen

    def paste(self, text: str) -> None:
        if re.search(r"[\x00-\x08\x0b-\x1f\x7f]", text):
            raise InputError("Terminal text contains control characters.")
        if len(text.encode()) > self.limits.max_input_bytes:
            raise LimitError("Terminal text exceeds its input byte limit.")
        if self.agent != AgentKind.CLAUDE:
            self._type("\x1b[200~" + text + "\x1b[201~")
            return
        # Claude wraps bracketed pastes in pasted_content tags, so type it as a user would.
        for index, line in enumerate(text.split("\n")):
            if index:
                self._call(Press(key="Shift+Enter"))
            if line:
                self._type(line)

    def _type(self, text: str) -> None:
        self._call(Type(text=text), allowance=len(text) * TYPING_SECONDS_PER_CHARACTER)

    def clear_line(self) -> None:
        try:
            self._call(Press(key="Ctrl+U"))
        except TerminalTimeoutError:
            raise
        except (TransportError, InputError, OSError) as error:
            raise DeliveryUncertain(
                "Clear-line delivery needs native-log reconciliation."
            ) from error

    def enter(self) -> None:
        try:
            self._call(Press(key="Enter"))
        except TerminalTimeoutError:
            raise
        except (TransportError, InputError, OSError) as error:
            raise DeliveryUncertain("Enter delivery needs native-log reconciliation.") from error

    def press(self, key: str) -> None:
        if key not in DIALOG_KEYS:
            raise InputError("Terminal key is not an allowed dialog key.")
        try:
            self._call(Press(key=key))
        except TerminalTimeoutError:
            raise
        except (TransportError, InputError, OSError) as error:
            raise DeliveryUncertain(
                "Dialog key delivery needs native-log reconciliation."
            ) from error

    def _watch(self) -> None:
        while not self.watchdog_stop.wait(self.limits.poll_seconds):
            try:
                exceeded = self._artifact_size() > self.limits.max_artifact_bytes
            except (OSError, LimitError):
                exceeded = True
            timed_out = (
                not exceeded and not self.owner.errors and time.monotonic() >= self._deadline()
            )
            if exceeded or self.owner.errors or timed_out:
                self.watchdog_timed_out = timed_out
                self.watchdog_error = (
                    "Terminal lifetime limit exceeded."
                    if timed_out
                    else "Terminal artifact or process limit exceeded."
                )
                if self.link is not None:
                    self.link.terminate()
                    self.hung = self.link.wait_exit(within=self.exit_seconds) is None
                self.owner.stop(timeout=self.limits.cleanup_seconds, terminal_closed=False)
                return
            if self.link is not None and self.link.wait_exit(within=0) is not None:
                self.owner.stop(timeout=self.limits.cleanup_seconds, terminal_closed=True)
                return

    @property
    def exit_seconds(self) -> float:
        return self.limits.cleanup_seconds + EXIT_ALLOWANCE_SECONDS

    def _artifact_size(self) -> int:
        total = count = 0
        for root, dirs, files in os.walk(self.runtime, followlinks=False):
            count += len(dirs) + len(files)
            if count > self.limits.max_files * 100:
                raise LimitError("Transport artifact entry limit exceeded.")
            for name in files:
                with suppress(FileNotFoundError):
                    total += (Path(root) / name).lstat().st_size
        return total

    def close(self) -> CleanupReport:
        if self.closed is not None:
            return self.closed
        self.watchdog_stop.set()
        self.watchdog.join(timeout=self.exit_seconds + 2 * self.limits.cleanup_seconds)
        with suppress(LimitError):
            self.owner.scan()
        failure = None if self.link is None else self._close_terminal(self.link)
        report = self.owner.stop(
            timeout=self.limits.cleanup_seconds,
            terminal_closed=failure != "terminal_close_failed",
        )
        if self.link is not None:
            self.link.release(within=self.limits.poll_seconds)
        if failure is not None:
            report = report.model_copy(update={"errors": (*report.errors, failure)})
        if self.terminal is not None and agent_unaccounted(
            self.runtime, self.terminal, report.owned
        ):
            report = report.model_copy(
                update={
                    "terminal_closed": False,
                    "known_writers_stopped": False,
                    "errors": (*report.errors, "launch_ownership_unobserved"),
                }
            )
        self.closed = report
        with suppress(LimitError, OSError):
            self.artifacts.record("cleanup", report)
        return report

    def _close_terminal(self, link: TerminalLink) -> CloseFailure | None:
        if self.hung:
            return "terminal_close_failed"
        link.request(Close(), seconds=self.limits.command_seconds)
        link.hang_up()
        code = link.wait_exit(within=self.exit_seconds)
        if code is None:
            return "terminal_close_failed"
        if code == UNFINISHED_EXIT:
            return "terminal_close_unfinished"
        return "terminal_process_died" if code else None
