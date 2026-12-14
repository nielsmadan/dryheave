import os
import shutil
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Literal, assert_never

import psutil

from dryheave.case_file import (
    ALLOWED_SCRIPT_FLAGS,
    CASE_FILE,
    SCRIPT_ROOT,
    CaseFile,
    Verifier,
    metric_command,
    verifier_command,
)
from dryheave.cases import (
    GradedCriterion,
    LoadedCase,
    criterion_verifier,
    grader_files,
    solution_patch,
    verifier_criteria,
)
from dryheave.drivers.artifacts import ArtifactWriter
from dryheave.drivers.models import ProcessIdentity
from dryheave.errors import DryheaveError, InputError, IntegrityError
from dryheave.filesystem import atomic_write, ensure_directory, read_bytes
from dryheave.models import CommandSpec
from dryheave.process_ownership import ProcessOwner
from dryheave.processes import CommandControl, run_command
from dryheave.red_green_models import criterion_status, execution_verdict
from dryheave.repositories import Git, SnapshotLimits, materialize_repository
from dryheave.result_models import CheckExecution, CriterionResult, Outcome
from dryheave.role_watch import RoleWatch
from dryheave.runner_models import CapturedAttempt
from dryheave.saved_files import materialize_files
from dryheave.saved_files_models import SavedFiles
from dryheave.serialization import canonical_json, digest
from dryheave.storage import ObjectStore

type CheckKind = Literal["red", "green", "final", "starting"]


@dataclass
class VerifierContext:
    store: ObjectStore
    case: LoadedCase
    blobs: dict[str, bytes]
    root: Path
    original_workspace: Path | None
    on_identities: Callable[[tuple[ProcessIdentity, ...]], None]
    cancelled: Event


@dataclass
class GradingContext(VerifierContext):
    capture: CapturedAttempt


def trusted_command(
    spec: CommandSpec, relative: str, hidden: Path, forbidden: tuple[Path, ...]
) -> CommandSpec:
    command, direct = _trusted(spec, relative, hidden, forbidden)
    if direct:
        Path(command.argv[0]).chmod(0o700)
    return command


def command_problems(case: CaseFile, root: Path) -> list[str]:
    commands = [
        *(
            (f"criterion {item.criterion.id}", verifier_command(verifier), verifier.script)
            for item in verifier_criteria(case)
            if (verifier := criterion_verifier(item))
        ),
        *(
            (f"metric {metric.id}", metric_command(metric), metric.script)
            for metric in case.after_the_run.metric
        ),
    ]
    problems: list[str] = []
    for label, spec, script in commands:
        try:
            _trusted(spec, script, root, ())
        except (InputError, OSError) as error:
            problems.append(f"{CASE_FILE}: {label}: {error}")
    return problems


def _trusted(
    spec: CommandSpec, relative: str, hidden: Path, forbidden: tuple[Path, ...]
) -> tuple[CommandSpec, bool]:
    entrypoint = str(hidden / relative)
    argv = tuple(argument.replace(SCRIPT_ROOT, str(hidden)) for argument in spec.argv)
    index = argv.index(entrypoint)
    if index > 0 and not Path(argv[0]).is_absolute() and "/" in argv[0]:
        raise InputError(
            "Verifier executable must be an absolute trusted path or a system executable name."
        )
    path = os.pathsep.join((str(Path(sys.executable).parent), os.defpath))
    executable = entrypoint if index == 0 else shutil.which(argv[0], path=path)
    if executable is None:
        raise InputError("Trusted verifier executable is unavailable.")
    resolved = Path(executable).resolve(strict=True)
    if any(resolved.is_relative_to(root.resolve()) for root in forbidden):
        raise InputError("Verifier executable resolves into agent-owned content.")
    if index > 0 and any(argument not in ALLOWED_SCRIPT_FLAGS for argument in argv[1:index]):
        raise InputError(
            "Verifier must directly invoke its trusted hidden entrypoint; wrappers and inline programs are unsupported."
        )
    return spec.model_copy(update={"argv": (str(resolved), *argv[1:])}), index == 0


def _environment(command: CommandSpec) -> dict[str, str]:
    environment = {
        "PATH": os.pathsep.join((str(Path(sys.executable).parent), os.defpath)),
        "LANG": "C.UTF-8",
        "LC_ALL": "C",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    for reference in command.environment:
        if reference.name not in os.environ:
            raise InputError(
                "Required verifier environment reference is unavailable: " + reference.name
            )
        environment[reference.name] = os.environ[reference.name]
    return environment


def expected_marker(verifier: Verifier, returncode: int) -> str:
    return verifier.fail_marker or verifier.pass_marker if returncode > 0 else verifier.pass_marker


def execute_check(
    item: GradedCriterion,
    workspace: Path,
    hidden: Path,
    artifacts: ArtifactWriter,
    context: VerifierContext,
    deadline: float | None = None,
) -> CheckExecution:
    verifier = criterion_verifier(item)
    spec = verifier_command(verifier)
    started = time.monotonic()
    owner = ProcessOwner()
    watch = RoleWatch(
        artifacts.root,
        context.cancelled,
        max_bytes=artifacts.max_bytes,
        output_bytes=spec.max_output_bytes,
    )

    def own(pid: int) -> None:
        owner.add(psutil.Process(pid))
        publish(force=True)

    def publish(*, force: bool = False) -> None:
        owner.publish(context.on_identities, force=force)

    try:
        if context.cancelled.is_set():
            raise KeyboardInterrupt
        forbidden = (
            workspace,
            *((context.original_workspace,) if context.original_workspace else ()),
        )
        command = trusted_command(spec, verifier.script, hidden, forbidden)
        artifacts.record("command", command)
        executable = Path(command.argv[0])
        artifacts.record(
            "executable", {"sha256": digest(read_bytes(executable, limit=256 * 1024 * 1024))}
        )
        launched = time.monotonic()
        result = run_command(
            command,
            workspace,
            environment=_environment(command),
            on_start=own,
            control=CommandControl(cancelled=watch.cancelled, deadline=deadline, on_poll=publish),
        )
        artifacts.append("stdout.bin", result.stdout)
        artifacts.append("stderr.bin", result.stderr)
        marker = expected_marker(verifier, result.returncode).encode() in result.stdout
        cut_short = (
            result.outcome == "timeout"
            and deadline is not None
            and deadline <= launched + command.timeout_seconds
        )
        outcome: Outcome = (
            "error"
            if result.outcome != "exited" or result.returncode < 0 or not marker
            else "fail"
            if result.returncode
            else "pass"
        )
        execution = CheckExecution(
            outcome=outcome,
            execution_observed=marker,
            returncode=result.returncode,
            process_outcome=result.outcome,
            elapsed_seconds=time.monotonic() - started,
            stdout_sha256=digest(result.stdout),
            stderr_sha256=digest(result.stderr),
            error="deadline_exhausted"
            if cut_short
            else "expected_execution_evidence_missing"
            if not marker
            else None,
        )
    except (DryheaveError, OSError, ValueError) as error:
        artifacts.record("error", {"type": type(error).__name__, "message": str(error)})
        execution = CheckExecution(
            outcome="error", error=type(error).__name__, elapsed_seconds=time.monotonic() - started
        )
    finally:
        owner.flush(context.on_identities)
        cleanup = owner.stop(timeout=3, terminal_closed=True)
        watch.close()
        publish(force=True)
        artifacts.record("cleanup", cleanup)
    if not cleanup.known_writers_stopped or cleanup.errors or watch.error:
        execution = execution.model_copy(
            update={"outcome": "error", "error": "verifier_cleanup_failed"}
        )
    artifacts.record("execution", execution)
    if context.cancelled.is_set():
        raise KeyboardInterrupt
    return execution


def hidden_inputs(context: VerifierContext, root: Path) -> Path:
    hidden = root / "hidden"
    names = grader_files(context.case.frozen)
    if not hidden.exists():
        for name in names:
            atomic_write(hidden / name, context.blobs[name], replace=False)
    for name in names:
        if read_bytes(hidden / name, limit=256 * 1024 * 1024) != context.blobs[name]:
            raise IntegrityError("Materialized hidden verifier input changed.")
    return hidden


def check_path(item: GradedCriterion, kind: CheckKind) -> Path:
    suite = criterion_verifier(item).suite
    return Path("suites" if suite else "criteria") / (suite or item.criterion.id) / kind


def evidence_writer(item: GradedCriterion, root: Path) -> ArtifactWriter:
    return ArtifactWriter(
        root / (item.criterion.id + "-evidence"),
        max(65536, 8 * verifier_command(criterion_verifier(item)).max_output_bytes),
    )


def check_copy(context: VerifierContext, item: GradedCriterion, kind: CheckKind) -> CheckExecution:
    root = context.root / check_path(item, kind)
    ensure_directory(root)
    artifacts = evidence_writer(item, root)

    def materialize(workspace: Path) -> None:
        if not workspace.exists():
            materialize_check(context, kind, workspace)

    return _run_copy(context, item, root, artifacts, materialize, None)


def check_snapshot(
    context: VerifierContext,
    item: GradedCriterion,
    snapshot: SavedFiles,
    deadline: float,
) -> tuple[CheckExecution, Path]:
    root = context.root / "criteria" / item.criterion.id / "final"
    if root.exists():
        raise InputError("Snapshot verification requires a fresh directory.")
    ensure_directory(root)
    artifacts = evidence_writer(item, root)

    def materialize(workspace: Path) -> None:
        materialize_files(
            workspace, snapshot.files, context.blobs, directories=snapshot.directories
        )

    return _run_copy(context, item, root, artifacts, materialize, deadline), artifacts.root


def _run_copy(
    context: VerifierContext,
    item: GradedCriterion,
    root: Path,
    artifacts: ArtifactWriter,
    materialize: Callable[[Path], None],
    deadline: float | None,
) -> CheckExecution:
    try:
        workspace = root / "workspace"
        materialize(workspace)
        hidden = hidden_inputs(context, root)
        execution = execute_check(item, workspace, hidden, artifacts, context, deadline)
    except (DryheaveError, OSError) as error:
        artifacts.record("error", {"type": type(error).__name__, "message": str(error)})
        execution = CheckExecution(outcome="error", error=type(error).__name__)
    try:
        hidden_inputs(context, root)
    except (DryheaveError, OSError):
        if execution.error != "verifier_cleanup_failed":
            execution = execution.model_copy(
                update={"outcome": "error", "error": "hidden_verifier_changed"}
            )
    atomic_write(artifacts.root / "result.json", canonical_json(execution), replace=False)
    return execution


def materialize_check(context: VerifierContext, kind: CheckKind, workspace: Path) -> None:
    match kind:
        case "final":
            if not isinstance(context, GradingContext):
                raise InputError("Final grading requires a captured workspace.")
            materialize_files(
                workspace,
                context.capture.workspace.files,
                context.blobs,
                directories=context.capture.workspace.directories,
            )
        case "red" | "starting":
            materialize_repository(context.store, context.case.frozen.source.repository, workspace)
        case "green":
            patch_name = solution_patch(context.case.frozen)
            if patch_name is None:
                raise InputError("The green side of a red/green check requires a solution patch.")
            materialize_repository(context.store, context.case.frozen.source.repository, workspace)
            Git(workspace, SnapshotLimits()).run(
                "apply",
                "--binary",
                "--whitespace=nowarn",
                "-",
                input_bytes=context.blobs[patch_name],
            )
        case _:
            assert_never(kind)


def grade_verifier(context: GradingContext, item: GradedCriterion) -> CriterionResult:
    try:
        final = check_copy(context, item, "final")
    except (DryheaveError, OSError) as error:
        final = CheckExecution(outcome="error", error=type(error).__name__)
    red = green = None
    try:
        red = check_copy(context, item, "red")
        if solution_patch(context.case.frozen):
            green = check_copy(context, item, "green")
    except (DryheaveError, OSError) as error:
        green = CheckExecution(outcome="error", error=type(error).__name__)
    return CriterionResult(
        criterion_id=item.criterion.id,
        phase=item.phase,
        must=item.criterion.must,
        source="verifier",
        outcome=final.outcome,
        execution=final,
        red_green=criterion_status(
            execution_verdict(red), None if green is None else execution_verdict(green)
        ),
    )
