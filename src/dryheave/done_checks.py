import os
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISDIR, S_ISREG
from tempfile import mkdtemp
from threading import Event

from pydantic import Field, JsonValue

from dryheave.cases import (
    GradedCriterion,
    LoadedCase,
    criterion_verifier,
    grader_files,
    saved_files_limits,
)
from dryheave.done_check_scratch import writers_confirmed_stopped
from dryheave.drivers.artifacts import ArtifactWriter
from dryheave.drivers.models import ProcessIdentity
from dryheave.errors import DryheaveError, InputError
from dryheave.filesystem import ensure_directory
from dryheave.judges import (
    CRITERION_OBSERVATION_CHARACTERS,
    CriterionJudgment,
    DoneCheck,
    TranscriptEntry,
    criterion_judge_recipe,
    criterion_projection,
    fit_transcript,
    invoke_criterion_judge,
    judge_files,
)
from dryheave.models import StrictModel
from dryheave.result_models import (
    VERIFIER_HARNESS_ERRORS,
    CheckExecution,
    VerifierVerdict,
    verifier_verdict,
)
from dryheave.role_calls import CallContext
from dryheave.role_models import RoleCall, RoleRecipe
from dryheave.saved_files import save_files
from dryheave.saved_files_models import SavedFiles
from dryheave.serialization import canonical_json, digest
from dryheave.storage import ObjectStore
from dryheave.verifiers import VerifierContext, check_snapshot

DONE_CHECKS_DIR = "done-checks"
SNAPSHOT_ATTEMPTS = 2
JUDGE_ATTEMPTS = 2
CLEANUP_ERRORS = frozenset({"judge_cleanup_failed", "verifier_cleanup_failed"})


class DoneCheckResult(StrictModel):
    check: DoneCheck
    calls: tuple[RoleCall, ...]
    seconds: float = Field(ge=0)


@dataclass(frozen=True)
class DoneCheckRequest:
    store: ObjectStore
    case_id: str
    case: LoadedCase
    criteria: tuple[GradedCriterion, ...]
    workspace: Path
    transcript: tuple[TranscriptEntry, ...]
    recipe: RoleRecipe | None
    scratch: Path
    retained: Path
    call_context: Callable[[float, Path], CallContext]
    deadline: float
    cancelled: Event
    on_identities: Callable[[tuple[ProcessIdentity, ...]], None]
    done_check_id: str
    turn: int
    previous: tuple[DoneCheck, ...] = ()
    private: Path | None = None


class _Unavailable(Exception):
    def __init__(self, error: str, calls: tuple[RoleCall, ...] = ()) -> None:
        super().__init__(error)
        self.error = error
        self.calls = calls


def snapshot_digest(snapshot: SavedFiles) -> str:
    payload: dict[str, JsonValue] = {
        "directories": list(snapshot.directories),
        "files": [[entry.path, entry.mode, entry.sha256] for entry in snapshot.files],
    }
    return digest(canonical_json(payload))


def input_digest(
    snapshot: str,
    transcript: tuple[TranscriptEntry, ...],
    criteria: tuple[GradedCriterion, ...],
    context: str | None = None,
) -> str:
    payload: dict[str, JsonValue] = {
        "snapshot": snapshot,
        "transcript": [entry.model_dump(mode="json") for entry in transcript],
        "criteria": [
            {"phase": item.phase, **item.criterion.model_dump(mode="json")} for item in criteria
        ],
        "context": context,
    }
    return digest(canonical_json(payload))


def unavailable(request: DoneCheckRequest, error: str, snapshot: str | None = None) -> DoneCheck:
    return DoneCheck(
        done_check_id=request.done_check_id,
        turn=request.turn,
        snapshot_digest=snapshot,
        input_digest=None,
        status="unavailable",
        error=error,
    )


def run_done_check(request: DoneCheckRequest) -> DoneCheckResult:
    started = time.monotonic()
    attempt = Path(os.path.realpath(request.workspace)).parent
    if any(
        Path(os.path.realpath(root)).is_relative_to(attempt)
        for root in (request.scratch, request.retained)
    ):
        raise InputError("Done-check material must stay outside the attempt tree.")
    ensure_directory(request.scratch)
    if request.private is not None:
        ensure_directory(request.private)
        private = request.private
    else:
        private = Path(mkdtemp(prefix="done-check-", dir=request.scratch))
    try:
        result = _check(request, private)
    except BaseException:
        if writers_confirmed_stopped(private):
            _remove(private)
        raise
    error = result.check.error
    if error not in CLEANUP_ERRORS and not _remove(private):
        result = result.model_copy(
            update={
                "check": unavailable(
                    request,
                    error or "done_check_cleanup_failed",
                    result.check.snapshot_digest,
                ),
            }
        )
    return result.model_copy(update={"seconds": time.monotonic() - started})


def _remove(private: Path) -> bool:
    try:
        shutil.rmtree(private)
    except OSError:
        return False
    return True


def _check(request: DoneCheckRequest, private: Path) -> DoneCheckResult:
    current: str | None = None
    try:
        snapshot, blobs = _snapshot(request, private)
        current = snapshot_digest(snapshot)
        key = input_digest(
            current, request.transcript, request.criteria, request.case.frozen.case.graders.context
        )
        previous = next(
            (
                item
                for item in reversed(request.previous)
                if item.status == "completed" and item.input_digest == key
            ),
            None,
        )
        if previous is not None:
            return DoneCheckResult(
                check=previous.model_copy(
                    update={"done_check_id": request.done_check_id, "turn": request.turn}
                ),
                calls=(),
                seconds=0,
            )
        verified, crashed = _verify(
            request,
            private,
            tuple(item for item in request.criteria if item.criterion.verifier is not None),
            (snapshot, blobs),
        )
        judged_criteria = tuple(
            item for item in request.criteria if item.criterion.verifier is None
        )
        calls, judged = (
            _judge(request, private, judged_criteria, (snapshot, blobs))
            if judged_criteria
            else ((), {})
        )
    except _Unavailable as failure:
        return DoneCheckResult(
            check=unavailable(request, failure.error, current),
            calls=failure.calls,
            seconds=0,
        )
    settled = verified | judged
    return DoneCheckResult(
        check=DoneCheck(
            done_check_id=request.done_check_id,
            turn=request.turn,
            snapshot_digest=current,
            input_digest=key,
            status="completed",
            judgments=tuple(settled[item.criterion.id] for item in request.criteria),
            crashed=crashed,
        ),
        calls=calls,
        seconds=0,
    )


def _available(request: DoneCheckRequest, calls: tuple[RoleCall, ...] = ()) -> None:
    if request.cancelled.is_set():
        raise _Unavailable("cancelled", calls)
    if time.monotonic() >= request.deadline:
        raise _Unavailable("deadline_exhausted", calls)


def _snapshot(request: DoneCheckRequest, private: Path) -> tuple[SavedFiles, dict[str, bytes]]:
    for attempt in range(SNAPSHOT_ATTEMPTS):
        _available(request)
        try:
            snapshot, blobs = save_files(
                request.store,
                request.case.frozen.source.repository,
                request.workspace,
                saved_files_limits(request.case),
                private / f"capture-{attempt}",
            )
        except (DryheaveError, OSError, UnicodeError):
            continue
        if snapshot.complete:
            _available(request)
            return snapshot, blobs
    raise _Unavailable("snapshot_unavailable")


def _irregular(directory: str, names: list[str]) -> set[str]:
    modes = {name: os.lstat(os.path.join(directory, name)).st_mode for name in names}
    return {name for name, mode in modes.items() if not (S_ISREG(mode) or S_ISDIR(mode))}


def _retain(source: Path, target: Path) -> None:
    ensure_directory(target.parent)
    shutil.copytree(source, target, symlinks=True, ignore=_irregular)


def verifier_crashed(execution: CheckExecution) -> bool:
    return verifier_verdict(execution) == "unmet" and execution.outcome != "fail"


def _outcome_category(verdict: VerifierVerdict | None, execution: CheckExecution) -> str:
    if verdict is None:
        return "verifier gave no result"
    if verdict == "met":
        return "passed"
    if execution.process_outcome == "timeout":
        return "timed out"
    if execution.process_outcome == "output_limit":
        return "output limit"
    return "failed" if execution.outcome == "fail" else "crashed"


def _execution_details(execution: CheckExecution) -> str:
    details = (
        execution.process_outcome or "not launched",
        None if execution.returncode is None else f"exit code {execution.returncode}",
        execution.error,
    )
    return ", ".join(item for item in details if item)


def _observation(text: str) -> str:
    if len(text) <= CRITERION_OBSERVATION_CHARACTERS:
        return text
    return text[: CRITERION_OBSERVATION_CHARACTERS - 1] + "…"


def verifier_judgment(item: GradedCriterion, execution: CheckExecution) -> CriterionJudgment:
    verdict = verifier_verdict(execution)
    category = _outcome_category(verdict, execution)
    wanted = item.criterion.user_knows
    return CriterionJudgment(
        criterion_id=item.criterion.id,
        verdict=verdict or "unclear",
        observation=_observation(f"{wanted} ({category})" if wanted else f"verifier {category}"),
        evidence=f"verifier {criterion_verifier(item).script}: {_execution_details(execution)}",
    )


def _verify(
    request: DoneCheckRequest,
    private: Path,
    criteria: tuple[GradedCriterion, ...],
    snapshot: tuple[SavedFiles, dict[str, bytes]],
) -> tuple[dict[str, CriterionJudgment], tuple[str, ...]]:
    if not criteria:
        return {}, ()
    capture, blobs = snapshot
    try:
        hidden = request.store.read_blobs(request.case_id, grader_files(request.case.frozen))
    except (DryheaveError, OSError) as error:
        raise _Unavailable(type(error).__name__) from error
    context = VerifierContext(
        request.store,
        request.case,
        blobs | hidden,
        private / "verifiers",
        request.workspace,
        request.on_identities,
        request.cancelled,
    )
    judgments = {}
    crashed: list[str] = []
    for item in criteria:
        _available(request)
        identifier = item.criterion.id
        try:
            execution, evidence = check_snapshot(context, item, capture, request.deadline)
            _retain(evidence, request.retained / private.name / "criteria" / identifier)
        except (DryheaveError, OSError) as error:
            raise _Unavailable(type(error).__name__) from error
        if execution.error is not None and execution.error in VERIFIER_HARNESS_ERRORS:
            raise _Unavailable(execution.error)
        judgments[identifier] = verifier_judgment(item, execution)
        if verifier_crashed(execution):
            crashed.append(identifier)
    return judgments, tuple(crashed)


def _judge_call(
    request: DoneCheckRequest,
    private: Path,
    criteria: tuple[GradedCriterion, ...],
    snapshot: tuple[SavedFiles, dict[str, bytes]],
    attempt: str,
) -> tuple[RoleCall, dict[str, CriterionJudgment]]:
    if request.recipe is None:
        raise _Unavailable("no_done_check_judge")
    recipe = criterion_judge_recipe(request.recipe, len(criteria))
    judge_input = fit_transcript(
        criterion_projection(
            request.case.frozen.case,
            criteria,
            judge_files(snapshot[0].files, snapshot[1]),
            request.transcript,
        ),
        recipe.budget.max_input_bytes,
    )
    context = request.call_context(
        min(request.deadline, time.monotonic() + recipe.budget.call_seconds),
        private / "runtime" / attempt,
    )
    artifacts = ArtifactWriter(
        private / "judge" / context.call_id,
        recipe.budget.max_input_bytes + 8 * recipe.budget.max_output_bytes,
    )
    call, judgments = invoke_criterion_judge(recipe, judge_input, artifacts, context)
    _retain(artifacts.root, request.retained / private.name / "judge" / context.call_id)
    if call.cleanup is not None and not call.cleanup.known_writers_stopped:
        raise _Unavailable("judge_cleanup_failed", (call,))
    verdicts = {item.criterion_id: item for item in judgments} if call.status == "completed" else {}
    return call, verdicts


def _judge(
    request: DoneCheckRequest,
    private: Path,
    criteria: tuple[GradedCriterion, ...],
    snapshot: tuple[SavedFiles, dict[str, bytes]],
) -> tuple[tuple[RoleCall, ...], dict[str, CriterionJudgment]]:
    calls: list[RoleCall] = []
    judged: dict[str, CriterionJudgment] | None = None
    for attempt in range(JUDGE_ATTEMPTS):
        _available(request, tuple(calls))
        try:
            call, verdicts = _judge_call(request, private, criteria, snapshot, str(attempt))
        except _Unavailable as failure:
            raise _Unavailable(failure.error, (*calls, *failure.calls)) from failure
        except (DryheaveError, OSError) as error:
            raise _Unavailable(type(error).__name__, tuple(calls)) from error
        calls.append(call)
        if all(item.criterion.id in verdicts for item in criteria):
            judged = verdicts
            break
    if judged is None:
        raise _Unavailable("judge_unavailable", tuple(calls))
    unclear = tuple(item for item in criteria if judged[item.criterion.id].verdict == "unclear")
    if not unclear or request.cancelled.is_set() or time.monotonic() >= request.deadline:
        return tuple(calls), judged
    try:
        call, rejudged = _judge_call(request, private, unclear, snapshot, "rejudge")
    except _Unavailable as failure:
        raise _Unavailable(failure.error, (*calls, *failure.calls)) from failure
    except (DryheaveError, OSError) as error:
        raise _Unavailable(type(error).__name__, tuple(calls)) from error
    return (*calls, call), judged | {
        identifier: judgment for identifier, judgment in rejudged.items() if identifier in judged
    }
