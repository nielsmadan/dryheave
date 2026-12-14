import os
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import uuid4

import psutil
from pydantic import AwareDatetime

from dryheave.drivers.models import CleanupReport, ProcessIdentity
from dryheave.errors import InputError
from dryheave.filesystem import (
    atomic_write,
    directory_fd,
    directory_names,
    file_lock,
    publish_directory,
    read_bytes,
    same_path,
)
from dryheave.models import Name, ObjectId, RunId, StrictModel
from dryheave.process_ownership import ProcessOwner
from dryheave.serialization import canonical_json, parse_model
from dryheave.storage import ObjectStore


class RedGreenOperation(StrictModel):
    schema_version: Literal[1] = 1
    operation_id: RunId
    case_name: Name
    store_root: str
    created_at: AwareDatetime
    owned: tuple[ProcessIdentity, ...] = ()
    cleanup: CleanupReport | None = None
    result_id: ObjectId | None = None


class RedGreenOwnership:
    def __init__(self, root: Path, state: RedGreenOperation) -> None:
        self.root = root
        self.state = state

    @classmethod
    def create(cls, root: Path, case_name: str) -> "RedGreenOwnership":
        owner = cls(
            root,
            RedGreenOperation(
                operation_id=root.name,
                case_name=case_name,
                store_root=str(root.parent.parent),
                created_at=datetime.now(UTC),
            ),
        )
        staged = root.parent / f".pending-{uuid4().hex}"
        with directory_fd(root.parent, create=True) as descriptor:
            os.mkdir(staged.name, mode=0o700, dir_fd=descriptor)
            try:
                os.fsync(descriptor)
                atomic_write(staged / "operation.json", canonical_json(owner.state), replace=False)
                publish_directory(staged, root)
            finally:
                if staged.exists():
                    shutil.rmtree(staged)
        return owner

    def save(self) -> None:
        atomic_write(self.root / "operation.json", canonical_json(self.state))

    def own(self, identities: tuple[ProcessIdentity, ...]) -> None:
        fresh = tuple(
            dict.fromkeys(identity for identity in identities if identity not in self.state.owned)
        )
        if fresh:
            self.state = self.state.model_copy(
                update={"owned": (*self.state.owned, *fresh), "cleanup": None}
            )
            self.save()

    def reconcile(self) -> None:
        owner = ProcessOwner()
        errors = []
        try:
            for identity in self.state.owned:
                try:
                    process = psutil.Process(identity.pid)
                    if process.create_time() != identity.created:
                        continue
                    if same_path(self.state.store_root, self.root.parent.parent):
                        owner.add(process)
                    else:
                        errors.append("recorded_process_outside_store")
                except psutil.NoSuchProcess:
                    continue
                except psutil.AccessDenied:
                    errors.append("recovery_process_visibility_denied")
            owner.publish(self.own, force=True)
        finally:
            report = owner.stop(timeout=3, terminal_closed=True)
            owner.publish(self.own, force=True)
        cleanup = report.model_copy(
            update={
                "known_writers_stopped": report.known_writers_stopped and not errors,
                "errors": tuple(dict.fromkeys((*report.errors, *errors))),
            }
        )
        self.state = self.state.model_copy(update={"cleanup": cleanup})
        self.save()
        if not cleanup.known_writers_stopped or cleanup.errors:
            raise InputError(
                f"Red/green check {self.root.name} has unresolved owned writers: {self.root}"
            )


def reconcile_red_green(store: ObjectStore) -> None:
    root = store.root / "red-green"
    try:
        names = directory_names(root)
    except FileNotFoundError:
        return
    for name in sorted(names):
        if not re.fullmatch(r"[0-9a-f]{32}", name):
            continue
        with file_lock(store.root / "locks" / ("red-green-" + name + ".lock")):
            state = parse_model(
                read_bytes(root / name / "operation.json", limit=16 * 1024 * 1024),
                RedGreenOperation,
            )
            if state.operation_id != name:
                raise InputError("Red/green recovery identity differs from its directory.")
            if (
                state.cleanup is None
                or not state.cleanup.known_writers_stopped
                or state.cleanup.errors
            ):
                RedGreenOwnership(root / name, state).reconcile()
