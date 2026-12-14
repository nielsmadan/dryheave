import os
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from dryheave.attempt_layout import AGENT_HOME, GRADING, REGRADES, WORKSPACE
from dryheave.bench_models import FrozenBench
from dryheave.errors import DryheaveError, InputError, LockBusyError
from dryheave.journals import RunStore
from dryheave.models import ObjectKind, TrialStage
from dryheave.runner_models import AttemptState
from dryheave.runner_state import ExecutionJournal, open_regrade
from dryheave.storage import ObjectStore

WORKING_DIRECTORIES = (WORKSPACE, GRADING, REGRADES)
PRUNED_PROFILE_DIRECTORY_NAMES = frozenset({"plugins", "skills", "cache"})
PROFILE_CREDENTIAL_NAMES = frozenset({"auth.json", ".credentials.json"})
COMPACTION_INTENT_EVENT = "compaction-intent"
COMPACTED_EVENT = "compacted"
FAILED_LAUNCHES = "failed-launches"
SKIP_LOCK_BUSY = "run lock busy"
SKIP_OPEN_REGRADE = "open regrade"
SKIP_UNFINISHED = "unfinished run"
SKIP_UNRESOLVED = "unresolved cleanup"


@dataclass(frozen=True)
class Compaction:
    run_id: str
    attempts: int
    removed: tuple[str, ...]
    bytes_freed: int
    skipped: str | None = None


@dataclass(frozen=True)
class FailedLaunches:
    status: Literal["pruned", "busy"]
    removed: tuple[str, ...] = ()
    bytes_freed: int = 0


def _size(path: Path) -> int:
    total = 0
    for root, directories, files in os.walk(path, followlinks=False):
        for name in (*directories, *files):
            info = os.lstat(Path(root) / name)
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
    return total


def _unresolved(execution: ExecutionJournal, state: AttemptState) -> bool:
    report = execution.cleanup_reports.get(state.attempt_id)
    stopped = report is not None and report.terminal_closed and report.known_writers_stopped
    return state.attempt_id in execution.unreconciled or (state.launch_attempted and not stopped)


def _skip_reason(store: ObjectStore, execution: ExecutionJournal) -> str | None:
    if open_regrade(execution.journal.events) is not None:
        return SKIP_OPEN_REGRADE
    bench = store.read_payload(
        execution.journal.metadata.bench_id, FrozenBench, kind=ObjectKind.BENCH
    )
    trials = {trial.trial_id for trial in bench.trials}
    states = execution.attempts.values()
    if trials - {state.trial_id for state in states} or any(
        state.stage != TrialStage.FINISHED for state in states
    ):
        return SKIP_UNFINISHED
    if any(_unresolved(execution, state) for state in states):
        return SKIP_UNRESOLVED
    return None


def _require_retained(store: ObjectStore, execution: ExecutionJournal) -> None:
    with store.verified_once():
        _verify_retained(store, execution)


def _verify_retained(store: ObjectStore, execution: ExecutionJournal) -> None:
    for state in execution.attempts.values():
        for identifier in (state.capture_id, state.quarantine_id, state.grading_id):
            if identifier is None:
                continue
            try:
                store.verify(identifier)
            except DryheaveError as error:
                raise InputError(
                    f"Attempt {state.attempt_id} has a retained object that does not verify "
                    f"({identifier}): {error}"
                ) from error


def _profile_removals(profile_root: Path) -> list[Path]:
    found: list[Path] = []
    for current, directories, files in os.walk(profile_root, followlinks=False):
        base = Path(current)
        pruned = {
            name
            for name in directories
            if name in PRUNED_PROFILE_DIRECTORY_NAMES and not (base / name).is_symlink()
        }
        credentials = {
            name
            for name in (*directories, *files)
            if name in PROFILE_CREDENTIAL_NAMES
            and ((base / name).is_symlink() or not (base / name).is_dir())
        }
        chosen = pruned | credentials
        found.extend(base / name for name in chosen)
        directories[:] = [name for name in directories if name not in chosen]
    return sorted(found)


def _require_owned(run: Path, root: Path) -> None:
    linked = next(
        (path for path in (root.parent, root) if path.is_symlink()),
        None,
    )
    if linked is not None:
        raise InputError(
            f"Attempt path {linked.relative_to(run)} is a symlink; compaction refuses to "
            "follow it out of the run directory."
        )


def _attempt_removals(root: Path) -> list[Path]:
    working = [
        root / name
        for name in WORKING_DIRECTORIES
        if (root / name).is_dir() and not (root / name).is_symlink()
    ]
    profile_root = root / AGENT_HOME
    if not profile_root.is_dir() or profile_root.is_symlink():
        return working
    return [*working, *_profile_removals(profile_root)]


def _remove(path: Path) -> int:
    if path.is_symlink() or not path.is_dir():
        info = os.lstat(path)
        path.unlink()
        return info.st_size if stat.S_ISREG(info.st_mode) else 0
    size = _size(path)
    shutil.rmtree(path)
    return size


def compact_run(store: ObjectStore, run_id: str) -> Compaction:
    try:
        with RunStore(store.root).open(run_id) as journal:
            execution = ExecutionJournal(journal)
            skipped = _skip_reason(store, execution)
            if skipped is not None:
                return Compaction(run_id, len(execution.attempts), (), 0, skipped)
            roots = [execution.attempt_root(state) for state in execution.attempts.values()]
            for root in roots:
                _require_owned(journal.path, root)
            paths = [path for root in roots for path in _attempt_removals(root)]
            removed = tuple(str(path.relative_to(journal.path)) for path in paths)
            if not paths:
                return Compaction(run_id, len(execution.attempts), (), 0)
            _require_retained(store, execution)
            journal.append(COMPACTION_INTENT_EVENT, {"removed": list(removed)})
            freed = sum(_remove(path) for path in paths)
            journal.append(COMPACTED_EVENT, {"removed": list(removed), "bytes_freed": freed})
            return Compaction(run_id, len(execution.attempts), removed, freed)
    except LockBusyError:
        return Compaction(run_id, 0, (), 0, SKIP_LOCK_BUSY)


def prune_failed_launches(store: ObjectStore) -> FailedLaunches:
    root = store.root / FAILED_LAUNCHES
    try:
        with store.native_lock():
            if not root.is_dir() or root.is_symlink():
                return FailedLaunches("pruned")
            stale = sorted(
                path for path in root.iterdir() if path.is_dir() and not path.is_symlink()
            )
            freed = sum(_remove(path) for path in stale)
            return FailedLaunches("pruned", tuple(path.name for path in stale), freed)
    except LockBusyError:
        return FailedLaunches("busy")
