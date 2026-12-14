import os
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import NamedTuple
from uuid import uuid4

from pydantic import TypeAdapter, ValidationError

from dryheave.case_file import CaseFile, digest_fingerprint, fingerprint, verifier_command
from dryheave.cases import (
    FrozenCase,
    GradedCriterion,
    LoadedCase,
    SavedFilesLimits,
    after_run_checks,
    check_case_folder,
    criterion_verifier,
    load_frozen_case,
    loaded_case,
    phase_criteria,
    put_frozen_case,
    saved_files_limits,
    solution_patch,
)
from dryheave.drivers.artifacts import ArtifactWriter
from dryheave.drivers.models import CleanupReport
from dryheave.errors import DryheaveError, InputError, IntegrityError, NotFoundError
from dryheave.filesystem import file_lock
from dryheave.judges import (
    FactJudgment,
    fact_judge_recipe,
    fact_projection,
    invoke_fact_judge,
    judge_files,
)
from dryheave.models import CommandSpec, Name, ObjectKind
from dryheave.native_recovery import reconcile_store_ownership
from dryheave.red_green_models import (
    CriterionRedGreen,
    RedGreenEvidence,
    RedGreenRecord,
    criterion_status,
    execution_verdict,
    red_green_flags,
    red_green_status,
)
from dryheave.red_green_recovery import RedGreenOwnership
from dryheave.result_models import CheckExecution
from dryheave.role_calls import CallContext
from dryheave.role_models import RoleCall, RoleRecipe
from dryheave.runner import cancellation_signals
from dryheave.saved_files import IgnoreSelection, SavedFilesBuilder, save_files
from dryheave.serialization import canonical_json, digest, parse_model
from dryheave.storage import ObjectStore
from dryheave.verifiers import VerifierContext, check_copy, check_path, materialize_check

CHECK_CONTENT_DEPTH = 4
JUDGE_CONTENT_DEPTH = 2
RED_GREEN_ALIAS = "red-green/"
NAME = TypeAdapter(Name)
JudgedSides = dict[str, dict[str, FactJudgment]]


class RedGreenCheck(NamedTuple):
    record: RedGreenRecord
    evidence: bool


def red_green_alias(name: str) -> str:
    return RED_GREEN_ALIAS + name


def case_name(root: Path) -> str:
    try:
        return str(NAME.validate_python(root.name))
    except ValidationError as error:
        raise InputError(
            f"Case folder name {root.name!r} must be 1-128 letters, digits, dots, "
            "underscores or hyphens."
        ) from error


def red_green_items(frozen: FrozenCase) -> tuple[GradedCriterion, ...]:
    return (*phase_criteria(frozen.case), *after_run_checks(frozen.case))


def judged_items(items: tuple[GradedCriterion, ...]) -> tuple[GradedCriterion, ...]:
    return tuple(item for item in items if item.criterion.verifier is None)


def needs_red_green_judge(case: CaseFile) -> bool:
    return any(
        criterion.verifier is None for phase in case.phase for criterion in phase.criterion
    ) or any(item.pass_if is not None for item in case.after_the_run.criterion)


def _sides(case: LoadedCase) -> tuple[str, ...]:
    return ("red", "green") if solution_patch(case.frozen) else ("red",)


def _verified(
    context: VerifierContext, item: GradedCriterion, ownership: RedGreenOwnership
) -> CriterionRedGreen:
    red = check_copy(context, item, "red")
    ownership.reconcile()
    green = None
    if solution_patch(context.case.frozen):
        green = check_copy(context, item, "green")
        ownership.reconcile()
    verdicts = (execution_verdict(red), None if green is None else execution_verdict(green))
    return CriterionRedGreen(
        criterion_id=item.criterion.id,
        phase=item.phase,
        must=item.criterion.must,
        source="verifier",
        red=verdicts[0],
        green=verdicts[1],
        flags=red_green_flags(*verdicts),
        status=criterion_status(*verdicts),
        red_execution=red,
        green_execution=green,
    )


def _judged(
    context: VerifierContext, item: GradedCriterion, judged: JudgedSides
) -> CriterionRedGreen:
    red = judged.get("red", {}).get(item.criterion.id)
    green = judged.get("green", {}).get(item.criterion.id)
    verdicts = (
        red.verdict if red else "unclear",
        None if not solution_patch(context.case.frozen) else green.verdict if green else "unclear",
    )
    return CriterionRedGreen(
        criterion_id=item.criterion.id,
        phase=item.phase,
        must=item.criterion.must,
        source="judge",
        red=verdicts[0],
        green=verdicts[1],
        flags=red_green_flags(*verdicts),
        status=criterion_status(*verdicts),
        red_judgment=red,
        green_judgment=green,
    )


def _judge_side(
    context: VerifierContext,
    recipe: RoleRecipe,
    criteria: tuple[GradedCriterion, ...],
    side: str,
    ownership: RedGreenOwnership,
) -> tuple[RoleCall, dict[str, FactJudgment]]:
    recipe = fact_judge_recipe(recipe, len(criteria))
    root = context.root.parent / "judge" / side
    workspace = root / "workspace"
    materialize_check(context, side, workspace)
    snapshot, blobs = save_files(
        context.store,
        context.case.frozen.source.repository,
        workspace,
        saved_files_limits(context.case),
        root,
    )
    request = fact_projection(
        context.case.frozen.case, criteria, judge_files(snapshot.files, blobs)
    )
    call_id = "j-" + uuid4().hex
    call, judgments = invoke_fact_judge(
        recipe,
        request,
        ArtifactWriter(
            root / call_id, recipe.budget.max_input_bytes + 8 * recipe.budget.max_output_bytes
        ),
        CallContext(
            call_id=call_id,
            index=0 if side == "red" else 1,
            deadline=time.monotonic() + recipe.budget.call_seconds,
            cancelled=context.cancelled,
            inherited=os.environ,
            on_identities=ownership.own,
            runtime_root=root / "runtime" / call_id,
        ),
    )
    ownership.reconcile()
    return call, {item.criterion_id: item for item in judgments}


def _judge_sides(
    context: VerifierContext,
    recipe: RoleRecipe | None,
    items: tuple[GradedCriterion, ...],
    ownership: RedGreenOwnership,
) -> tuple[tuple[RoleCall, ...], JudgedSides]:
    judged_criteria = judged_items(items)
    if recipe is None or not judged_criteria:
        return (), {}
    calls: list[RoleCall] = []
    judged: JudgedSides = {}
    for side in _sides(context.case):
        if context.cancelled.is_set():
            raise KeyboardInterrupt
        try:
            call, judged[side] = _judge_side(context, recipe, judged_criteria, side, ownership)
        except (DryheaveError, OSError) as error:
            call = RoleCall(
                call_id="j-" + uuid4().hex,
                role="judge",
                status="failed",
                error=type(error).__name__,
            )
            judged[side] = {}
        calls.append(call)
    return tuple(calls), judged


def _evidence(
    root: Path, ownership: RedGreenOwnership
) -> tuple[bytes, dict[str, bytes], tuple[str, ...]]:
    cleanup = ownership.state.cleanup
    if cleanup is None or not cleanup.known_writers_stopped or cleanup.errors:
        raise InputError("Red/green evidence capture requires stopped owned writers.")
    builder = SavedFilesBuilder(
        SavedFilesLimits(max_bytes=128 * 1024 * 1024, max_files=30000, max_depth=32)
    )

    def select(paths: dict[str, int]) -> IgnoreSelection:
        return IgnoreSelection(
            omitted={
                path
                for path in paths
                if len(Path(path).parts) == CHECK_CONTENT_DEPTH
                and Path(path).name in {"workspace", "hidden"}
            }
        )

    if root.exists():
        for path, mode in builder.walk(root, ignored=select).items():
            if "-evidence/" in path:
                builder.take(root, path, mode, prefix="checks")
    judge_root = root.parent / "judge"

    def select_judge(paths: dict[str, int]) -> IgnoreSelection:
        return IgnoreSelection(
            omitted={
                path
                for path in paths
                if len(Path(path).parts) == JUDGE_CONTENT_DEPTH
                and Path(path).name in {"workspace", "runtime"}
            }
        )

    if judge_root.exists():
        for path, mode in builder.walk(judge_root, ignored=select_judge).items():
            builder.take(judge_root, path, mode, prefix="judge")
    omissions = tuple(item.reason for item in builder.omissions if not item.intentional)
    return canonical_json(cleanup), builder.blobs, omissions


def _require_judge(
    case: LoadedCase, items: tuple[GradedCriterion, ...], judge: RoleRecipe | None
) -> None:
    judged = judged_items(items)
    if judged and (
        judge is None or judge.kind == "scripted" or judge.budget.max_calls < len(_sides(case))
    ):
        raise InputError(
            "Criteria without a verifier need a judge for their red/green check ("
            + ", ".join(item.criterion.id for item in judged)
            + "); pass --judge MODEL[@EFFORT]."
        )


def run_red_green(
    store: ObjectStore,
    root: Path,
    voices: Mapping[str, str],
    *,
    judge: RoleRecipe | None = None,
) -> str:
    name = case_name(root)
    frozen, blobs = check_case_folder(store, root, voices)
    checked = fingerprint(frozen.case, frozen.source, blobs)
    case = loaded_case(frozen, blobs)
    items = red_green_items(frozen)
    _require_judge(case, items, judge)
    operation_id = uuid4().hex
    operation = store.root / "red-green" / operation_id
    cancelled = Event()
    with (
        store.native_lock(),
        cancellation_signals(cancelled),
    ):
        reconcile_store_ownership(store)
        with file_lock(store.root / "locks" / ("red-green-" + operation_id + ".lock")):
            ownership = RedGreenOwnership.create(operation, name)
            context = VerifierContext(
                store, case, blobs, operation / "checks", None, ownership.own, cancelled
            )
            try:
                verified = {}
                for item in items:
                    if item.criterion.verifier is None:
                        continue
                    if cancelled.is_set():
                        raise KeyboardInterrupt
                    verified[item.criterion.id] = _verified(context, item, ownership)
                calls, judged = _judge_sides(context, judge, items, ownership)
            finally:
                ownership.reconcile()
            if cancelled.is_set():
                raise KeyboardInterrupt
            results = tuple(
                verified.get(item.criterion.id) or _judged(context, item, judged) for item in items
            )
            store.verify(frozen.source.repository)
            cleanup, files, omissions = _evidence(context.root, ownership)
            _cleanup(cleanup)
            evidence_id = store.put(
                ObjectKind.RED_GREEN_EVIDENCE,
                RedGreenEvidence(
                    case_name=name,
                    fingerprint=checked,
                    files={path: digest(content) for path, content in files.items()},
                ),
                files=files,
            )
            record = RedGreenRecord(
                case_name=name,
                fingerprint=checked,
                repository_id=frozen.source.repository,
                created_at=datetime.now(UTC),
                criteria=results,
                judge_calls=calls,
                status=red_green_status(results) if not omissions else "unavailable",
                evidence_id=evidence_id,
                evidence_complete=not omissions,
                omissions=omissions,
            )
            _validate_red_green(record, case, items, files)
            if cancelled.is_set():
                raise KeyboardInterrupt
            identifier = store.put(
                ObjectKind.RED_GREEN,
                record,
                files={"cleanup.json": cleanup},
                references=(frozen.source.repository,),
            )
            load_red_green(store, identifier)
            ownership.state = ownership.state.model_copy(update={"result_id": identifier})
            ownership.save()
            store.set_alias(red_green_alias(name), identifier, replace=True)
            return identifier


def freeze_case(store: ObjectStore, root: Path, voices: Mapping[str, str], *, name: str) -> str:
    frozen, files = check_case_folder(store, root, voices)
    try:
        identifier = store.resolve(red_green_alias(name))
    except NotFoundError as error:
        raise InputError(
            f"run case red-green {name} first: the case has no red/green check"
        ) from error
    record = load_red_green(store, identifier)
    if record.case_name != name or record.fingerprint != fingerprint(
        frozen.case, frozen.source, files
    ):
        raise InputError(
            f"run case red-green {name} again: the case changed since its red/green check"
        )
    checked = frozen.model_copy(update={"red_green_id": identifier})
    check_red_green(store, identifier, checked, files)
    return put_frozen_case(store, checked, files)


def _evidence_prefix(item: GradedCriterion, side: str) -> str:
    return (
        Path("checks") / check_path(item, side) / (item.criterion.id + "-evidence")
    ).as_posix() + "/"


def _command_evidence(item: GradedCriterion, retained: dict[str, bytes], *, complete: bool) -> None:
    verifier = criterion_verifier(item)
    spec = verifier_command(verifier)
    commands = [
        parse_model(content, CommandSpec)
        for name, content in retained.items()
        if name.endswith("-command.json")
    ]
    if complete and len(commands) != 1:
        raise IntegrityError("Red/green check omits its executed verifier command.")
    for command in commands:
        index = spec.argv.index("{verifier}/" + verifier.script)
        if len(command.argv) != len(spec.argv):
            raise IntegrityError("Red/green command differs from its verifier.")
        entrypoint = command.argv[index]
        suffix = "/" + verifier.script
        if not Path(entrypoint).is_absolute() or not entrypoint.endswith(suffix):
            raise IntegrityError("Red/green command has an invalid hidden entrypoint.")
        hidden = entrypoint.removesuffix(suffix)
        expected = tuple(argument.replace("{verifier}", hidden) for argument in spec.argv)
        if index > 0:
            expected = (command.argv[0], *expected[1:])
        if command != spec.model_copy(update={"argv": expected}):
            raise IntegrityError("Red/green command differs from its verifier.")


def _execution_evidence(
    item: GradedCriterion,
    side: str,
    execution: CheckExecution,
    files: Mapping[str, bytes],
    *,
    complete: bool,
) -> None:
    verifier = criterion_verifier(item)
    prefix = _evidence_prefix(item, side)
    retained = {
        name.removeprefix(prefix): content
        for name, content in files.items()
        if name.startswith(prefix)
    }
    result = retained.get("result.json")
    if result is None:
        if complete:
            raise IntegrityError("Red/green check omits a retained execution result.")
        return
    if parse_model(result, CheckExecution) != execution:
        raise IntegrityError("Red/green execution differs from its retained evidence.")
    for stream, sha in (("stdout", execution.stdout_sha256), ("stderr", execution.stderr_sha256)):
        content = retained.get(stream + ".bin")
        if (content is None and complete and sha is not None) or (
            content is not None and digest(content) != sha
        ):
            raise IntegrityError("Red/green stream digest differs from execution evidence.")
    if execution.outcome not in {"pass", "fail"}:
        return
    _command_evidence(item, retained, complete=complete)
    stdout = retained.get("stdout.bin")
    expected = (
        verifier.pass_marker
        if execution.outcome == "pass"
        else verifier.fail_marker or verifier.pass_marker
    )
    if (
        not execution.execution_observed
        or execution.stdout_sha256 is None
        or execution.stderr_sha256 is None
        or execution.process_outcome != "exited"
        or execution.returncode is None
        or (execution.returncode != 0 if execution.outcome == "pass" else execution.returncode <= 0)
        or execution.error is not None
        or (stdout is not None and expected.encode() not in stdout)
    ):
        raise IntegrityError("Red/green pass/fail lacks observed verifier execution evidence.")
    cleanup = [
        parse_model(content, CleanupReport)
        for name, content in retained.items()
        if name.endswith("-cleanup.json")
    ]
    if (complete and len(cleanup) != 1) or any(
        not item.known_writers_stopped or item.errors for item in cleanup
    ):
        raise IntegrityError("Red/green verifier cleanup evidence is unresolved or missing.")


def _cleanup(content: bytes) -> None:
    cleanup = parse_model(content, CleanupReport)
    if not cleanup.terminal_closed or not cleanup.known_writers_stopped or cleanup.errors:
        raise IntegrityError("Red/green check requires stopped owned writers.")


def load_red_green(store: ObjectStore, reference: str) -> RedGreenRecord:
    record = store.load(reference, RedGreenRecord, kind=ObjectKind.RED_GREEN)
    manifest = store.get(reference, kind=ObjectKind.RED_GREEN)
    if manifest.references != (record.repository_id,) or set(manifest.files) != {"cleanup.json"}:
        raise IntegrityError("Red/green manifest differs from its repository or cleanup report.")
    _cleanup(store.read_blob(reference, "cleanup.json"))
    return record


def load_red_green_evidence(store: ObjectStore, reference: str) -> RedGreenEvidence:
    evidence = store.load(reference, RedGreenEvidence, kind=ObjectKind.RED_GREEN_EVIDENCE)
    manifest = store.get(reference, kind=ObjectKind.RED_GREEN_EVIDENCE)
    if manifest.references or manifest.files != evidence.files:
        raise IntegrityError("Red/green evidence map differs from its manifest.")
    return evidence


def red_green_evidence(store: ObjectStore, record: RedGreenRecord) -> dict[str, bytes] | None:
    try:
        evidence = load_red_green_evidence(store, record.evidence_id)
    except NotFoundError:
        return None
    if (evidence.case_name, evidence.fingerprint) != (record.case_name, record.fingerprint):
        raise IntegrityError("Red/green evidence belongs to a different check.")
    return store.read_blobs(record.evidence_id)


def check_red_green(
    store: ObjectStore, reference: str, frozen: FrozenCase, blobs: Mapping[str, bytes]
) -> RedGreenCheck:
    return check_red_green_digests(
        store,
        reference,
        frozen,
        loaded_case(frozen, blobs),
        {path: digest(content) for path, content in blobs.items()},
    )


def check_red_green_digests(
    store: ObjectStore,
    reference: str,
    frozen: FrozenCase,
    case: LoadedCase,
    digests: Mapping[str, str],
) -> RedGreenCheck:
    record = load_red_green(store, reference)
    if record.repository_id != frozen.source.repository or record.fingerprint != (
        digest_fingerprint(frozen.case, frozen.source, digests)
    ):
        raise IntegrityError("Red/green fingerprint differs from its frozen case.")
    evidence = red_green_evidence(store, record)
    _validate_red_green(record, case, red_green_items(frozen), evidence)
    return RedGreenCheck(record, evidence is not None)


def load_case_red_green(store: ObjectStore, reference: str) -> RedGreenRecord | None:
    case_id = store.resolve(reference)
    frozen = load_frozen_case(store, case_id)
    if frozen.red_green_id is None:
        return None
    return check_red_green(store, frozen.red_green_id, frozen, store.read_blobs(case_id)).record


def _judgment_consistency(result: CriterionRedGreen, failed: set[str]) -> None:
    for side, judgment in (
        ("red", result.red_judgment),
        ("green", result.green_judgment),
    ):
        if judgment is None:
            continue
        if judgment.criterion_id != result.criterion_id:
            raise IntegrityError("Red/green judgment names a different criterion than its result.")
        if side in failed:
            raise IntegrityError("Red/green check carries a judgment from a failed judge call.")
        if judgment.verdict != "unclear" and not judgment.evidence.strip():
            raise IntegrityError("Red/green judgment has a verdict without evidence.")


def _validate_red_green(
    record: RedGreenRecord,
    case: LoadedCase,
    items: tuple[GradedCriterion, ...],
    files: Mapping[str, bytes] | None,
) -> None:
    sides = _sides(case)
    prefixes = tuple(
        _evidence_prefix(item, side)
        for item in items
        if item.criterion.verifier is not None
        for side in sides
    )
    judge_prefixes = tuple(f"judge/{side}/" for side in sides)
    if files is not None and any(
        not name.startswith((*prefixes, *judge_prefixes)) for name in files
    ):
        raise IntegrityError("Red/green check contains evidence outside its declared executions.")
    if len(record.criteria) != len(items):
        raise IntegrityError("Red/green criteria differ from the case's checked criteria.")
    expected_calls = len(sides) if judged_items(items) else 0
    if len(record.judge_calls) != expected_calls:
        raise IntegrityError("Red/green judge calls differ from one call per checked side.")
    judge_failed = {
        side
        for side, call in zip(sides, record.judge_calls, strict=False)
        if call.status == "failed"
    }
    for result, item in zip(record.criteria, items, strict=True):
        _judgment_consistency(result, judge_failed)
        source = "judge" if item.criterion.verifier is None else "verifier"
        if (result.criterion_id, result.phase, result.must, result.source) != (
            item.criterion.id,
            item.phase,
            item.criterion.must,
            source,
        ):
            raise IntegrityError("Red/green criterion differs from the case's criterion.")
        if (result.green is None) != (solution_patch(case.frozen) is None):
            raise IntegrityError("Red/green sides differ from the available solution patch.")
        for side, execution in (
            ("red", result.red_execution),
            ("green", result.green_execution),
        ):
            if execution is not None:
                _execution_evidence(
                    item,
                    side,
                    execution,
                    files or {},
                    complete=record.evidence_complete and files is not None,
                )
