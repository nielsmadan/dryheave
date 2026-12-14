import os
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from pydantic import JsonValue

from dryheave.attempt_layout import GRADING, REGRADES, WORKSPACE
from dryheave.drivers.models import CleanupReport, ProcessIdentity
from dryheave.errors import InputError
from dryheave.filesystem import same_path
from dryheave.journals import RunJournal
from dryheave.models import JournalEvent, StrictModel, TrialStage
from dryheave.result_models import RegradeRecord
from dryheave.runner_models import (
    MAX_OWNED_PER_EVENT,
    AttemptCheckpoint,
    AttemptState,
    OwnedProcesses,
    RunLocation,
    RunOptions,
)
from dryheave.serialization import canonical_json, parse_model

STAGE_TRANSITIONS = {
    TrialStage.RESERVED: {TrialStage.PREPARING, TrialStage.STOPPING},
    TrialStage.PREPARING: {TrialStage.LAUNCHING, TrialStage.STOPPING},
    TrialStage.LAUNCHING: {TrialStage.INTERACTING, TrialStage.STOPPING},
    TrialStage.INTERACTING: {TrialStage.STOPPING},
    TrialStage.STOPPING: {TrialStage.CAPTURED},
    TrialStage.CAPTURED: {TrialStage.CHECKED},
    TrialStage.CHECKED: {TrialStage.GRADING},
    TrialStage.GRADING: {TrialStage.FINISHED},
    TrialStage.FINISHED: set(),
}

CLEANUP_EVENTS = {
    "cleanup",
    "recovery-cleanup",
    "grading-recovery-cleanup",
    "ownership-reconciled",
}

GRADING_EVENTS = frozenset(
    {
        "criterion-intent",
        "criterion-result",
        "criterion-judge-intent",
        "criterion-grade",
        "rubric-intent",
        "metrics-intent",
        "metrics-result",
        "judge-intent",
        "judge-result",
    }
)
REGRADE_KEY = "regrade_id"
LEGACY_OWNED_EVENT = "owned-process"
OWNED_EVENT = "owned-processes"
OWNERSHIP_EVENTS = frozenset({LEGACY_OWNED_EVENT, OWNED_EVENT})
LOCATION_EVENT = "run-location"
SCRATCH_DIRECTORY = "scratch"
SCRATCH_PATTERN = re.compile(rf"{SCRATCH_DIRECTORY}/done-check-[0-9a-f]{{32}}")


def attempt_workspace(attempt_id: str) -> str:
    return f"attempts/{attempt_id}/{WORKSPACE}"


def _identity_key(identity: ProcessIdentity) -> tuple[int, float]:
    return identity.pid, identity.created


def open_regrade(events: tuple[JournalEvent, ...]) -> RegradeRecord | None:
    started: dict[str, RegradeRecord] = {}
    for event in events:
        if event.event in {"regrade-start", "regrade-finished"}:
            record = parse_model(canonical_json(event.data), RegradeRecord)
            if event.event == "regrade-start":
                started[record.regrade_id] = record
            else:
                started.pop(record.regrade_id, None)
    return next(reversed(started.values()), None)


def _owned_identities(event: JournalEvent) -> tuple[ProcessIdentity, ...]:
    if event.event == LEGACY_OWNED_EVENT:
        return (parse_model(canonical_json(event.data), ProcessIdentity),)
    return parse_model(canonical_json(event.data), OwnedProcesses).identities


def _regrade_scope(event: JournalEvent) -> str | None:
    value = event.data.get(REGRADE_KEY)
    return value if isinstance(value, str) else None


def _unscoped(event: JournalEvent) -> JournalEvent:
    data = {key: value for key, value in event.data.items() if key != REGRADE_KEY}
    return event.model_copy(update={"data": data}, deep=True)


class ExecutionJournal:
    def __init__(self, journal: RunJournal, *, regrade_id: str | None = None) -> None:
        self.journal = journal
        self.regrade_id = regrade_id
        self.options: RunOptions | None = None
        self.attempts: dict[str, AttemptState] = {}
        self.cleanup_reports: dict[str, CleanupReport] = {}
        self.unreconciled: set[str] = set()
        self.locations: list[tuple[int, RunLocation]] = [
            (0, RunLocation(store_root=journal.metadata.store_root))
        ]
        self._host_root = journal.metadata.store_root
        self._recorded_at: dict[tuple[int, float], int] = {}
        self._grading_events: dict[tuple[str, str | None, str], list[JournalEvent]] = {}
        events = journal.events
        self._indexed_sequence = len(events)
        self._index_grading_events(events)
        for event in events:
            if event.event == "run-options":
                if self.options is not None:
                    raise InputError("Run options may only be frozen once.")
                self.options = parse_model(canonical_json(event.data), RunOptions)
            elif event.event == LOCATION_EVENT:
                self._located(event.sequence, parse_model(canonical_json(event.data), RunLocation))
            elif event.event == "attempt-state":
                state = parse_model(canonical_json(event.data), AttemptState)
                if "owned" not in event.data and state.attempt_id in self.attempts:
                    state = state.model_copy(
                        update={"owned": self.attempts[state.attempt_id].owned}
                    )
                if (event.attempt_id, event.trial_id) != (state.attempt_id, state.trial_id):
                    raise InputError("Attempt journal envelope differs from its payload.")
                self._validate(state)
                self.attempts[state.attempt_id] = state
                self._recorded(state, event.sequence)
            elif event.event in OWNERSHIP_EVENTS:
                owned_state = self.attempts.get(event.attempt_id or "")
                if owned_state is None or event.trial_id != owned_state.trial_id:
                    raise InputError("Process ownership event has no matching attempt.")
                identities = _owned_identities(event)
                self.attempts[owned_state.attempt_id] = owned_state.model_copy(
                    update={"owned": (*owned_state.owned, *identities)}
                )
                self._record_identities(identities, event.sequence)
                self.unreconciled.add(owned_state.attempt_id)
            elif event.event in CLEANUP_EVENTS:
                cleanup_state = self.attempts.get(event.attempt_id or "")
                if cleanup_state is None or event.trial_id != cleanup_state.trial_id:
                    raise InputError("Cleanup event has no matching attempt.")
                report = parse_model(canonical_json(event.data), CleanupReport)
                self.cleanup_reports[cleanup_state.attempt_id] = report
                self._record_identities(report.owned, event.sequence)
                self.unreconciled.discard(cleanup_state.attempt_id)

    def _located(self, sequence: int, location: RunLocation) -> None:
        self.locations.append((sequence, location))
        if self.options is not None and location.runtime_root is not None:
            self._host_root = location.store_root
            self.options = self.options.model_copy(
                update={"runtime_root": location.runtime_root, "transport": location.transport}
            )

    def _record_identities(self, identities: Iterable[ProcessIdentity], sequence: int) -> None:
        for identity in identities:
            self._recorded_at.setdefault(_identity_key(identity), sequence)

    def _recorded(self, state: AttemptState, sequence: int) -> None:
        if state.launch is not None and state.launch.daemon is not None:
            self._record_identities((state.launch.daemon,), sequence)

    @property
    def store_root(self) -> Path:
        return self.journal.path.parent.parent

    @property
    def location(self) -> RunLocation:
        return self.locations[-1][1]

    def host_paths_moved(self) -> bool:
        return not same_path(self._host_root, self.store_root)

    def locate(
        self,
        *,
        case_folders: tuple[str, ...] | None = None,
        runtime_root: str | None = None,
        transport: str | None = None,
    ) -> None:
        current = self.location
        recorded = self.options or RunOptions()
        hosted = runtime_root is not None and (
            (runtime_root, transport) != (recorded.runtime_root, recorded.transport)
            or self.host_paths_moved()
        )
        folders = current.case_folders if case_folders is None else case_folders
        if (
            str(self.store_root) == current.store_root
            and folders == current.case_folders
            and not hosted
        ):
            return
        location = RunLocation(
            store_root=str(self.store_root),
            case_folders=folders,
            runtime_root=runtime_root if hosted else None,
            transport=transport if hosted else None,
        )
        self.journal.append(LOCATION_EVENT, location.model_dump(mode="json"))
        self._located(self.journal.sequence, location)

    def store_roots(self) -> tuple[Path, ...]:
        recorded = (Path(location.store_root) for _, location in self.locations)
        return tuple(dict.fromkeys((*recorded, self.store_root)))

    def case_folders(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(
                folder for _, location in self.locations for folder in location.case_folders
            )
        )

    def foreign(self, identity: ProcessIdentity) -> bool:
        sequence = self._recorded_at.get(_identity_key(identity))
        if sequence is None:
            return any(not same_path(root, self.store_root) for root in self.store_roots())
        recorded = next(
            location for start, location in reversed(self.locations) if start < sequence
        )
        return not same_path(recorded.store_root, self.store_root)

    def original_workspaces(self, state: AttemptState) -> tuple[Path, ...]:
        current = self.workspace_path(state)
        run = self.journal.metadata.run_id
        return tuple(
            dict.fromkeys(
                (*(root / "runs" / run / state.workspace for root in self.store_roots()), current)
            )
        )

    def rebase(self, state: AttemptState, recorded: str) -> Path | None:
        path = Path(os.path.normpath(recorded))
        for workspace in self.original_workspaces(state):
            if path.is_relative_to(workspace.parent):
                return self.attempt_root(state) / path.relative_to(workspace.parent)
        return None

    def scratch_path(self, recorded: str) -> Path | None:
        if not SCRATCH_PATTERN.fullmatch(recorded):
            return None
        return self.store_root / recorded

    def _index_grading_events(self, events: tuple[JournalEvent, ...]) -> None:
        for event in events:
            if event.attempt_id and event.event in GRADING_EVENTS:
                key = (event.attempt_id, _regrade_scope(event), event.event)
                self._grading_events.setdefault(key, []).append(event)

    def events_for(self, attempt_id: str, *names: str) -> tuple[JournalEvent, ...]:
        fresh = self.journal.events_since(self._indexed_sequence)
        self._index_grading_events(fresh)
        self._indexed_sequence += len(fresh)
        events = (
            event
            for name in names
            for event in self._grading_events.get((attempt_id, self.regrade_id, name), ())
        )
        return tuple(_unscoped(event) for event in sorted(events, key=lambda item: item.sequence))

    def _scoped(self, name: str, data: dict[str, JsonValue]) -> dict[str, JsonValue]:
        if self.regrade_id is None or name not in GRADING_EVENTS:
            return data
        return {**data, REGRADE_KEY: self.regrade_id}

    def record(self, state: AttemptState, name: str, data: dict[str, JsonValue]) -> None:
        self.journal.append(
            name,
            self._scoped(name, data),
            trial_id=state.trial_id,
            attempt_id=state.attempt_id,
        )

    def own(self, state: AttemptState, identities: Iterable[ProcessIdentity]) -> AttemptState:
        known = {(identity.pid, identity.created) for identity in state.owned}
        fresh = tuple(
            {
                (identity.pid, identity.created): identity
                for identity in identities
                if (identity.pid, identity.created) not in known
            }.values()
        )
        for start in range(0, len(fresh), MAX_OWNED_PER_EVENT):
            batch = fresh[start : start + MAX_OWNED_PER_EVENT]
            self.journal.append(
                OWNED_EVENT,
                OwnedProcesses(identities=batch).model_dump(mode="json"),
                trial_id=state.trial_id,
                attempt_id=state.attempt_id,
            )
            state = state.model_copy(update={"owned": (*state.owned, *batch)})
            self.attempts[state.attempt_id] = state
            self._record_identities(batch, self.journal.sequence)
            self.unreconciled.add(state.attempt_id)
        return state

    def _validate(self, state: AttemptState) -> None:
        previous = self.attempts.get(state.attempt_id)
        if previous is None:
            if state.stage != TrialStage.RESERVED:
                raise InputError("New attempt must begin reserved.")
            if state.workspace != attempt_workspace(state.attempt_id):
                raise InputError("Saved attempt workspace is outside its owned run directory.")
            return
        if state.trial_id != previous.trial_id or state.workspace != previous.workspace:
            raise InputError("Attempt identity cannot change.")
        if state.stage != previous.stage and state.stage not in STAGE_TRANSITIONS[previous.stage]:
            raise InputError("Invalid attempt lifecycle transition.")
        if previous.launch_attempted and not state.launch_attempted:
            raise InputError("A durable launch intent cannot be erased.")
        if previous.capture_id is not None and state.capture_id != previous.capture_id:
            raise InputError("A captured attempt cannot replace its frozen output.")

    def configure(self, options: RunOptions) -> None:
        if self.options is not None:
            raise InputError("Run already has frozen execution options.")
        self.journal.append("run-options", options.model_dump(mode="json"))
        self.options = options

    def save(self, state: AttemptState) -> None:
        state = parse_model(canonical_json(state), AttemptState)
        self._validate(state)
        previous = self.attempts.get(state.attempt_id)
        if previous is not None:
            self.own(previous, state.owned)
        self.journal.append(
            "attempt-state",
            state.model_dump(mode="json", exclude={"owned"}),
            trial_id=state.trial_id,
            attempt_id=state.attempt_id,
        )
        self.attempts[state.attempt_id] = state
        self._recorded(state, self.journal.sequence)
        self.journal.checkpoint(
            AttemptCheckpoint(
                attempts={key: value.stage for key, value in self.attempts.items()}
            ).model_dump(mode="json")
        )

    def reserve(self, trial_id: str) -> AttemptState:
        attempt_id = "a-" + uuid4().hex
        state = AttemptState(
            attempt_id=attempt_id,
            trial_id=trial_id,
            created_at=datetime.now(UTC),
            workspace=attempt_workspace(attempt_id),
        )
        self.save(state)
        return state

    def evidence(self, state: AttemptState, name: str, model: StrictModel) -> None:
        self.record(state, name, model.model_dump(mode="json"))
        if name in CLEANUP_EVENTS:
            report = parse_model(canonical_json(model), CleanupReport)
            self.cleanup_reports[state.attempt_id] = report
            self._record_identities(report.owned, self.journal.sequence)
            self.unreconciled.discard(state.attempt_id)

    def workspace_path(self, state: AttemptState) -> Path:
        if state.workspace != attempt_workspace(state.attempt_id):
            raise InputError("Saved attempt workspace is outside its owned run directory.")
        return self.journal.path / state.workspace

    def attempt_root(self, state: AttemptState) -> Path:
        return self.workspace_path(state).parent

    def grading_root(self, state: AttemptState) -> Path:
        root = self.attempt_root(state)
        if self.regrade_id is None:
            return root / GRADING
        return root / REGRADES / self.regrade_id / GRADING
