from collections.abc import Mapping


class DryheaveError(Exception):
    code = "dryheave_error"
    exit_code = 1
    data: Mapping[str, object] | None = None


class InputError(DryheaveError):
    code = "invalid_input"
    exit_code = 2


class IntegrityError(DryheaveError):
    code = "integrity_error"


class NotFoundError(DryheaveError):
    code = "not_found"


class ConflictError(DryheaveError):
    code = "conflict"


class CleanError(DryheaveError):
    code = "clean_failed"

    def __init__(self, message: str, data: Mapping[str, object]) -> None:
        super().__init__(message)
        self.data = data


class LockBusyError(ConflictError):
    code = "lock_busy"


class PathError(InputError):
    code = "unsafe_path"


class LimitError(InputError):
    code = "limit_exceeded"


class MissingSkillError(InputError):
    code = "missing_skill"


class SnapshotChangedError(IntegrityError):
    code = "snapshot_changed"


class CancelledError(DryheaveError):
    code = "cancelled"
    exit_code = 130
