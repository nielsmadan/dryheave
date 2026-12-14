import json
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Literal
from uuid import uuid4

from pydantic import Field

from dryheave.attempt_layout import SIMULATED_USER
from dryheave.bench_models import ScoringConfig, done_check_judge_recipe
from dryheave.benches import load_bench, load_role
from dryheave.case_file import CaseFile
from dryheave.cases import phase_criteria
from dryheave.done_checks import DONE_CHECKS_DIR
from dryheave.drivers.artifacts import ArtifactWriter
from dryheave.drivers.models import ProcessIdentity
from dryheave.errors import CancelledError, InputError, NotFoundError
from dryheave.filesystem import atomic_write, read_bytes
from dryheave.journals import RunStore
from dryheave.judges import (
    CriterionJudgeInput,
    CriterionJudgeResponse,
    CriterionJudgment,
    criterion_judge_recipe,
    fit_transcript,
    invoke_criterion_judge,
    judge_criterion,
    settled_judgment,
)
from dryheave.models import Name, ObjectId, ObjectKind, RunId, StrictModel
from dryheave.result_models import report_word
from dryheave.role_calls import (
    CallContext,
    fit_nudges_to_budget,
    invoke_role,
    user_context,
)
from dryheave.role_models import (
    RoleCall,
    RoleRecipe,
    SafeVoice,
    SimulatedUserDecision,
    SimulatedUserInput,
)
from dryheave.runner import cancellation_signals
from dryheave.runner_models import AttemptState
from dryheave.runner_state import ExecutionJournal
from dryheave.serialization import canonical_json, parse_model
from dryheave.storage import ObjectStore
from dryheave.voices import Voice, agent_safe_voice

MAX_RESPONSE_BYTES = 8 * 1024 * 1024
CALL_FILE = re.compile(r"(\d{6})-(request|response|error)\.json")

type ReplayRole = Literal["simulated_user", "done_check_judge"]


class ReplayOutput(StrictModel):
    status: str
    error: str | None = None
    decision: SimulatedUserDecision | None = None
    judgments: tuple[CriterionJudgment, ...] = ()


class ReplayedCall(StrictModel):
    call_id: Name
    role: ReplayRole
    source: Literal["store", "run"]
    replay_call_id: Name
    old: ReplayOutput
    new: ReplayOutput
    directory: str


class ReplayReport(StrictModel):
    schema_version: Literal[1] = 1
    run_id: RunId
    attempt_id: Name
    voice_id: ObjectId | None = None
    case_id: ObjectId | None = None
    out: str
    calls: tuple[ReplayedCall, ...] = Field(min_length=1)


@dataclass(frozen=True)
class ReplayOverrides:
    voice_id: str | None = None
    voice: Voice | None = None
    case_id: str | None = None
    case: CaseFile | None = None


@dataclass(frozen=True)
class StoredCall:
    call: RoleCall
    role: ReplayRole
    index: int
    source: Literal["store", "run"]
    files: Mapping[str, bytes]


@dataclass(frozen=True)
class ReplayRoles:
    simulated_user: RoleRecipe
    done_check_judge: RoleRecipe | None


def _role(call: RoleCall) -> ReplayRole:
    return "simulated_user" if call.role == "simulated_user" else "done_check_judge"


def _call_prefix(role: ReplayRole, call_id: str) -> re.Pattern[str]:
    middle = SIMULATED_USER if role == "simulated_user" else rf"{DONE_CHECKS_DIR}/[^/]+/judge"
    return re.compile(rf"evidence/{middle}/{re.escape(call_id)}/(?P<file>[^/]+)")


def _capture_files(
    store: ObjectStore, state: AttemptState, role: ReplayRole, call_id: str
) -> dict[str, bytes]:
    identifier = state.capture_id or state.quarantine_id
    if identifier is None:
        return {}
    pattern = _call_prefix(role, call_id)
    names = {
        match.group("file"): name
        for name in store.read_envelope(identifier).files
        if (match := pattern.fullmatch(name)) and CALL_FILE.fullmatch(match.group("file"))
    }
    return {
        file: store.read_blob_bounded(identifier, name, limit=MAX_RESPONSE_BYTES)
        for file, name in names.items()
    }


def _run_directories(run: Path, state: AttemptState, role: ReplayRole, call_id: str) -> list[Path]:
    if role == "simulated_user":
        return [run / "attempts" / state.attempt_id / SIMULATED_USER / call_id]
    root = run / DONE_CHECKS_DIR / state.attempt_id
    return sorted(root.glob(f"*/judge/{call_id}")) if root.is_dir() else []


def _run_files(run: Path, state: AttemptState, role: ReplayRole, call_id: str) -> dict[str, bytes]:
    for directory in _run_directories(run, state, role, call_id):
        if directory.is_dir():
            return {
                path.name: read_bytes(path, limit=MAX_RESPONSE_BYTES)
                for path in directory.iterdir()
                if CALL_FILE.fullmatch(path.name) and path.is_file() and not path.is_symlink()
            }
    return {}


def _latest(files: Mapping[str, bytes], kind: str) -> bytes | None:
    names = sorted(
        name for name in files if (match := CALL_FILE.fullmatch(name)) and match.group(2) == kind
    )
    if not names:
        return None
    return files[names[0] if kind == "request" else names[-1]]


def stored_call(
    store: ObjectStore, execution: ExecutionJournal, state: AttemptState, call: RoleCall
) -> StoredCall:
    role = _role(call)
    index = [item.call_id for item in state.calls if item.role == call.role].index(call.call_id)
    try:
        files = _capture_files(store, state, role, call.call_id)
    except NotFoundError:
        files = {}
    source: Literal["store", "run"] = "store"
    if _latest(files, "request") is None:
        files = _run_files(execution.journal.path, state, role, call.call_id)
        source = "run"
    if _latest(files, "request") is None:
        raise InputError(
            f"No stored request for call {call.call_id}: neither the attempt's capture nor its "
            "run directory retains it, so it cannot be replayed."
        )
    return StoredCall(call=call, role=role, index=index, source=source, files=files)


def _stored_request(stored: StoredCall) -> bytes:
    request = _latest(stored.files, "request")
    if request is None:
        raise InputError(f"No stored request for call {stored.call.call_id}.")
    return request


def simulated_user_request(
    stored: SimulatedUserInput, overrides: ReplayOverrides, max_input_bytes: int
) -> SimulatedUserInput:
    request = stored
    if overrides.voice is not None:
        request = request.model_copy(
            update={
                "voice": parse_model(
                    json.dumps(agent_safe_voice(overrides.voice)).encode(), SafeVoice
                )
            }
        )
    case = overrides.case
    if case is not None:
        known = {
            item.criterion.id: item.criterion.user_knows
            for item in phase_criteria(case)
            if item.criterion.user_knows is not None
        }
        missing = [item.criterion_id for item in request.nudges if item.criterion_id not in known]
        if missing:
            raise InputError(f"Replacement case has no criterion {', '.join(missing)}.")
        request = parse_model(
            json.dumps(
                request.model_dump(mode="json")
                | user_context(case)
                | {
                    "nudges": [
                        item.model_dump(mode="json") | {"user_knows": known[item.criterion_id]}
                        for item in request.nudges
                    ]
                }
            ).encode(),
            SimulatedUserInput,
        )
    request = parse_model(canonical_json(request), SimulatedUserInput)
    return fit_nudges_to_budget(request, max_input_bytes) if request.nudges else request


def done_check_judge_request(
    stored: CriterionJudgeInput, overrides: ReplayOverrides, max_input_bytes: int
) -> CriterionJudgeInput:
    request = stored
    case = overrides.case
    if case is not None:
        criteria = {item.criterion.id: item for item in phase_criteria(case)}
        missing = [
            item.criterion_id for item in request.criteria if item.criterion_id not in criteria
        ]
        if missing:
            raise InputError(f"Replacement case has no criterion {', '.join(missing)}.")
        request = request.model_copy(
            update={
                "opening_prompt": case.start.opening_prompt,
                "context": case.graders.context,
                "criteria": tuple(
                    judge_criterion(criteria[item.criterion_id]) for item in request.criteria
                ),
            }
        )
    return fit_transcript(
        parse_model(canonical_json(request), CriterionJudgeInput), max_input_bytes
    )


def _old_output(stored: StoredCall) -> ReplayOutput:
    call = stored.call
    if stored.role == "simulated_user":
        return ReplayOutput(status=call.status, error=call.error, decision=call.decision)
    response = _latest(stored.files, "response")
    if response is not None:
        return ReplayOutput(
            status=call.status,
            error=call.error,
            judgments=tuple(
                settled_judgment(item)
                for item in parse_model(response, CriterionJudgeResponse).judgments
            ),
        )
    return ReplayOutput(status=call.status, error=call.error)


def _ignore(_identities: tuple[ProcessIdentity, ...]) -> None:
    return None


def _context(
    recipe: RoleRecipe,
    index: int,
    runtime: Path,
    inherited: Mapping[str, str],
    cancelled: Event,
) -> CallContext:
    return CallContext(
        call_id="r-" + uuid4().hex,
        index=index,
        deadline=time.monotonic() + recipe.budget.call_seconds,
        cancelled=cancelled,
        inherited=inherited,
        on_identities=_ignore,
        runtime_root=runtime,
    )


@dataclass(frozen=True)
class PreparedCall:
    stored: StoredCall
    recipe: RoleRecipe
    request: SimulatedUserInput | CriterionJudgeInput


def _prepare(stored: StoredCall, roles: ReplayRoles, overrides: ReplayOverrides) -> PreparedCall:
    content = _stored_request(stored)
    if stored.role == "simulated_user":
        recipe = roles.simulated_user
        return PreparedCall(
            stored,
            recipe,
            simulated_user_request(
                parse_model(content, SimulatedUserInput), overrides, recipe.budget.max_input_bytes
            ),
        )
    if roles.done_check_judge is None:
        raise InputError("The bench has no done-check judge to replay this call with.")
    judged = parse_model(content, CriterionJudgeInput)
    recipe = criterion_judge_recipe(roles.done_check_judge, len(judged.criteria))
    return PreparedCall(
        stored, recipe, done_check_judge_request(judged, overrides, recipe.budget.max_input_bytes)
    )


def _send(
    prepared: PreparedCall, root: Path, inherited: Mapping[str, str], cancelled: Event
) -> tuple[RoleCall, ReplayOutput]:
    recipe, request = prepared.recipe, prepared.request
    budget = recipe.budget
    if isinstance(request, SimulatedUserInput):
        artifacts = ArtifactWriter(
            root / SIMULATED_USER, 8 * budget.max_output_bytes + budget.max_input_bytes
        )
        context = _context(recipe, prepared.stored.index, root / "runtime", inherited, cancelled)
        call = invoke_role(recipe, request, artifacts, context)
        return call, ReplayOutput(status=call.status, error=call.error, decision=call.decision)
    artifacts = ArtifactWriter(root / "judge", budget.max_input_bytes + 8 * budget.max_output_bytes)
    call, judgments = invoke_criterion_judge(
        recipe, request, artifacts, _context(recipe, 0, root / "runtime", inherited, cancelled)
    )
    return call, ReplayOutput(status=call.status, error=call.error, judgments=judgments)


def _selected(
    state: AttemptState, call_id: str | None, overrides: ReplayOverrides
) -> tuple[RoleCall, ...]:
    if call_id is None:
        calls = tuple(call for call in state.calls if call.role == "simulated_user")
        if not calls:
            raise InputError(f"Attempt {state.attempt_id} made no simulated user calls.")
        return calls
    call = next((item for item in state.calls if item.call_id == call_id), None)
    if call is None:
        raise NotFoundError(
            f"Attempt {state.attempt_id} has no simulated user or done-check judge call {call_id}."
        )
    if call.role == "judge" and overrides.voice is not None:
        raise InputError(
            "--voice applies to simulated user calls; this is a done-check judge call."
        )
    return (call,)


def _output_directory(store: ObjectStore, out: Path) -> Path:
    resolved = out.expanduser().resolve()
    if resolved.is_relative_to(store.root.resolve()):
        raise InputError("Replay output must be outside the store; choose another --out.")
    if resolved.exists():
        raise InputError(f"Replay output directory already exists: {resolved}")
    resolved.parent.mkdir(parents=True, exist_ok=True)
    resolved.mkdir(mode=0o700)
    return resolved


def _roles(store: ObjectStore, execution: ExecutionJournal) -> ReplayRoles:
    bench = load_bench(store, execution.journal.metadata.bench_id)
    return ReplayRoles(
        simulated_user=load_role(
            store, bench.simulated_user_id, RoleRecipe, ObjectKind.SIMULATED_USER
        ),
        done_check_judge=done_check_judge_recipe(
            load_role(store, bench.scoring_id, ScoringConfig, ObjectKind.SCORING)
        ),
    )


def replay_attempt(  # noqa: PLR0913
    store: ObjectStore,
    run_id: str,
    attempt_id: str,
    *,
    call_id: str | None,
    overrides: ReplayOverrides,
    out: Path,
    inherited: Mapping[str, str],
) -> ReplayReport:
    execution = ExecutionJournal(RunStore(store.root).inspect(run_id))
    state = execution.attempts.get(attempt_id)
    if state is None:
        raise NotFoundError(f"Run has no attempt {attempt_id}.")
    roles = _roles(store, execution)
    prepared = tuple(
        _prepare(stored_call(store, execution, state, call), roles, overrides)
        for call in _selected(state, call_id, overrides)
    )
    cancelled = Event()
    replayed = []
    with store.native_lock(), cancellation_signals(cancelled):
        directory = _output_directory(store, out)
        for item in prepared:
            root = directory / item.stored.call.call_id
            old = _old_output(item.stored)
            call, output = _send(item, root, inherited, cancelled)
            if cancelled.is_set():
                raise CancelledError(f"Replay cancelled; partial output is in {directory}.")
            replayed.append(
                ReplayedCall(
                    call_id=item.stored.call.call_id,
                    role=item.stored.role,
                    source=item.stored.source,
                    replay_call_id=call.call_id,
                    old=old,
                    new=output,
                    directory=str(root),
                )
            )
    report = ReplayReport(
        run_id=execution.journal.metadata.run_id,
        attempt_id=attempt_id,
        voice_id=overrides.voice_id,
        case_id=overrides.case_id,
        out=str(directory),
        calls=tuple(replayed),
    )
    atomic_write(directory / "replay.json", canonical_json(report), replace=False)
    return report


def _decision_lines(output: ReplayOutput) -> list[str]:
    decision = output.decision
    if decision is None:
        return [f"      {output.status}" + (f" ({output.error})" if output.error else "")]
    lines = [f"      {decision.action}" + (f" ({output.error})" if output.error else "")]
    lines.extend(f"        {line}" for line in decision.text.splitlines())
    if decision.choices:
        lines.append(f"        choices: {', '.join(decision.choices)}")
    lines.append(f"        reason: {decision.reason}")
    if decision.criterion_ids:
        lines.append(f"        cites: {', '.join(decision.criterion_ids)}")
    return lines


def _judgment_lines(output: ReplayOutput) -> list[str]:
    head = f"      {output.status}" + (f" ({output.error})" if output.error else "")
    return [
        head,
        *(
            f"        {item.criterion_id}: {report_word(item.verdict)} — {item.observation}"
            for item in output.judgments
        ),
    ]


def render_replay(report: ReplayReport) -> str:
    lines = [f"Replay of attempt {report.attempt_id} in run {report.run_id}"]
    if report.voice_id:
        lines.append(f"Voice: {report.voice_id}")
    if report.case_id:
        lines.append(f"Case: {report.case_id}")
    lines.append(f"Output: {report.out}")
    for item in report.calls:
        render = _decision_lines if item.role == "simulated_user" else _judgment_lines
        label = "simulated user" if item.role == "simulated_user" else "done-check judge"
        lines.extend(
            [
                "",
                f"{label} call {item.call_id} (request from {item.source})",
                "    old:",
                *render(item.old),
                "    new:",
                *render(item.new),
            ]
        )
    return "\n".join(lines)
