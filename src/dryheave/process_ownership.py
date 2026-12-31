import threading
import time
from collections.abc import Callable
from contextlib import suppress

import psutil

from dryheave.drivers.models import CleanupReport, ProcessIdentity
from dryheave.errors import DryheaveError, LimitError

PUBLISH_INTERVAL = 1.0
STOP_POLL_SECONDS = 0.05


class ProcessOwner:
    def __init__(
        self,
        *,
        max_processes: int = 256,
        max_observations: int = 20000,
        interval: float = 0.05,
        publish_interval: float = PUBLISH_INTERVAL,
    ) -> None:
        self.max_processes = max_processes
        self.max_observations = max_observations
        self.interval = interval
        self.publish_interval = publish_interval
        self.processes: dict[ProcessIdentityKey, psutil.Process] = {}
        self.identities: dict[ProcessIdentityKey, ProcessIdentity] = {}
        self.unpublished: dict[ProcessIdentityKey, ProcessIdentity] = {}
        self.published_at: float | None = None
        self.errors: set[str] = set()
        self.publish_errors: set[str] = set()
        self.lock = threading.RLock()
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self._monitor, daemon=True)
        self.thread.start()

    def add(self, process: psutil.Process) -> ProcessIdentity:
        with self.lock:
            identity = ProcessIdentity(
                pid=process.pid, created=process.create_time(), parent_pid=process.ppid()
            )
            key = (identity.pid, identity.created)
            if key not in self.processes:
                self._prune()
                if (
                    len(self.processes) >= self.max_processes
                    or len(self.identities) >= self.max_observations
                ):
                    self.errors.add("process_limit")
                    raise LimitError("Owned process observation limit exceeded.")
                self.processes[key] = process
                self.identities[key] = identity
                self.unpublished[key] = identity
            return identity

    def snapshot(self) -> tuple[ProcessIdentity, ...]:
        with self.lock:
            return tuple(self.identities.values())

    def publish(
        self, on_identities: Callable[[tuple[ProcessIdentity, ...]], None], *, force: bool = False
    ) -> None:
        with self.lock:
            due = (
                force
                or self.published_at is None
                or time.monotonic() - self.published_at >= self.publish_interval
            )
            if not self.unpublished or not due:
                return
            batch = tuple(self.unpublished.values())
        on_identities(batch)
        with self.lock:
            for identity in batch:
                self.unpublished.pop((identity.pid, identity.created), None)
            self.published_at = time.monotonic()

    def flush(self, on_identities: Callable[[tuple[ProcessIdentity, ...]], None]) -> None:
        try:
            self.publish(on_identities, force=True)
        except (DryheaveError, OSError):
            with self.lock:
                self.publish_errors.add("process_identity_publish_failed")

    def scan(self) -> None:
        with self.lock:
            self._prune()
            pending = list(self.processes.values())
            seen: set[psutil.Process] = set()
            while pending:
                process = pending.pop()
                if process in seen:
                    continue
                seen.add(process)
                try:
                    if not process.is_running():
                        continue
                    children = process.children()
                    for child in children:
                        self._track(child)
                    pending.extend(children)
                except psutil.NoSuchProcess:
                    continue
                except (psutil.AccessDenied, PermissionError):
                    self.errors.add("process_visibility_denied")

    def _track(self, process: psutil.Process) -> None:
        try:
            self.add(process)
        except psutil.NoSuchProcess:
            return
        except (psutil.AccessDenied, PermissionError):
            self.errors.add("process_visibility_denied")

    def _prune(self) -> None:
        for key, process in tuple(self.processes.items()):
            try:
                if not process.is_running() or process.status() == psutil.STATUS_ZOMBIE:
                    del self.processes[key]
            except psutil.NoSuchProcess:
                del self.processes[key]
            except (psutil.AccessDenied, PermissionError):
                self.errors.add("process_visibility_denied")

    def _monitor(self) -> None:
        while not self.stopping.wait(self.interval):
            try:
                self.scan()
            except LimitError:
                return

    def _alive(self) -> list[psutil.Process]:
        result = []
        for process in self.processes.values():
            try:
                if process.is_running() and process.status() != psutil.STATUS_ZOMBIE:
                    result.append(process)
            except psutil.NoSuchProcess:
                continue
            except (psutil.AccessDenied, PermissionError):
                self.errors.add("process_visibility_denied")
                result.append(process)
        return result

    def stop(self, *, timeout: float, terminal_closed: bool) -> CleanupReport:
        self.stopping.set()
        self.thread.join(timeout=timeout)
        if self.thread.is_alive():
            self.errors.add("process_monitor_did_not_stop")
        deadline = time.monotonic() + timeout
        with self.lock:
            with suppress(LimitError):
                self.scan()
            for hard in (False, True):
                alive = self._alive()
                for process in reversed(alive):
                    try:
                        if hard:
                            process.kill()
                        else:
                            process.terminate()
                    except psutil.NoSuchProcess:
                        continue
                    except (psutil.AccessDenied, PermissionError):
                        self.errors.add("process_signal_denied")
                remaining = max(0.0, deadline - time.monotonic())
                wait_deadline = time.monotonic() + remaining / (1 if hard else 2)
                while self._alive() and time.monotonic() < wait_deadline:
                    time.sleep(min(STOP_POLL_SECONDS, max(0, wait_deadline - time.monotonic())))
            survivors = {(p.pid, p.create_time()) for p in self._alive()}
            return CleanupReport(
                terminal_closed=terminal_closed,
                known_writers_stopped=not survivors and not self.errors,
                owned=tuple(self.identities.values()),
                survivors=tuple(self.identities[key] for key in survivors),
                errors=tuple(sorted(self.errors | self.publish_errors)),
            )


type ProcessIdentityKey = tuple[int, float]
