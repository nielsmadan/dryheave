import base64
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Literal

from dryheave.case_file import DEFAULT_RUBRIC_IDS, metric_command, verifier_command
from dryheave.cases import (
    FrozenCase,
    LoadedCase,
    after_run_checks,
    case_blob_names,
    case_references,
    follow_ups,
    load_frozen_case,
    loaded_case,
    phase_criteria,
    solution_patch,
)
from dryheave.errors import DryheaveError, InputError, IntegrityError, LimitError, NotFoundError
from dryheave.experiment_models import FrozenExperiment
from dryheave.journals import RunStore
from dryheave.judges import JudgeResponse
from dryheave.models import (
    JournalEvent,
    ObjectKind,
    RunCheckpoint,
    TrialStage,
    validate_relative_path,
)
from dryheave.red_green import RedGreenCheck, check_red_green_digests
from dryheave.red_green_models import RedGreenRecord
from dryheave.report_models import AttemptReport, Comparison, RunReport
from dryheave.reports import compare_runs, report_run
from dryheave.repositories import load_repository
from dryheave.result_models import Grading, GradingEvidence
from dryheave.rubrics import effective_rubrics
from dryheave.runner_models import (
    AttemptCheckpoint,
    AttemptState,
    CapturedAttempt,
    QuarantinedCapture,
    RunOptions,
)
from dryheave.runner_state import ExecutionJournal
from dryheave.serialization import canonical_json, digest, parse_model
from dryheave.storage import ObjectStore
from dryheave.transcript import AttemptRefs, load_material, review_lanes, run_refs
from dryheave.viewer_models import (
    AttemptProgress,
    CaseCriterionView,
    CaseFollowUpView,
    CaseMetricsView,
    CaseRedGreenView,
    CaseRubricView,
    CaseView,
    ContentEncoding,
    CriterionReasoning,
    DetailStatus,
    DialogueLine,
    DialogueView,
    EvidenceFileView,
    EvidenceListing,
    JudgeReasoningView,
    LabelIndex,
    PatchView,
    RedGreenEntry,
    RedGreenView,
    ReviewView,
    RunListing,
    RunProgress,
    RunRow,
    SavedFileOmissionView,
    SessionView,
    ViewerTarget,
)

RUN_ID_PATTERN = r"[0-9a-f]{32}"
OBJECT_ID_PATTERN = r"[0-9a-f]{64}"
JUDGE_RESPONSE_FILE = re.compile(r"/judge/([^/]+)/\d{6}-response\.json$")
MAX_LIST_LIMIT = 100
MAX_DETAIL_BYTES = 4 * 1024 * 1024
MAX_ROW_JOURNAL_BYTES = 256 * 1024
MAX_REQUEST_JOURNAL_BYTES = 64 * 1024 * 1024
MAX_LIST_JOURNAL_BYTES = 8 * 1024 * 1024
PARSED_JOURNAL_CACHE = 4
MAX_VERIFIED_RED_GREEN = 32
RED_GREEN_EVIDENCE_OMITTED = (
    "Raw red/green evidence is not in this store; it travels only with "
    "--include-sensitive red-green-evidence."
)

REASONS = {
    "not_found": "The referenced object is not retained in this store.",
    "integrity_error": "The retained object failed verification.",
    "invalid_input": "The retained object was rejected as invalid.",
    "limit_exceeded": "The retained object exceeds a read limit.",
    "conflict": "The retained object could not be read while it is locked.",
}
UNREADABLE = "The retained object could not be read."


def _failure(error: DryheaveError) -> tuple[str, str]:
    return error.code, REASONS.get(error.code, UNREADABLE)


@dataclass(frozen=True)
class AttemptIdentity:
    capture_id: str | None
    quarantine_id: str | None
    grading_id: str | None


@dataclass(frozen=True)
class CaptureView:
    capture: CapturedAttempt | None
    capture_id: str | None
    quarantine_id: str | None
    quarantined: bool
    status: DetailStatus
    reason: str | None = None
    reason_code: str | None = None


@dataclass(frozen=True)
class GradingRecord:
    grading: Grading | None
    grading_id: str | None
    status: DetailStatus
    reason: str | None = None
    reason_code: str | None = None


@dataclass(frozen=True)
class EvidenceView:
    grading: Grading | None
    evidence: GradingEvidence | None
    evidence_id: str | None
    grading_id: str | None
    status: DetailStatus
    reason: str | None = None
    reason_code: str | None = None


@dataclass(frozen=True)
class DetailContent:
    status: DetailStatus
    reason: str | None = None
    reason_code: str | None = None
    limit_bytes: int | None = None
    size: int | None = None
    sha256: str | None = None
    encoding: ContentEncoding | None = None
    content: str | None = None
    omissions: tuple[SavedFileOmissionView, ...] = ()


def _unverified_red_green(store: ObjectStore, name: str) -> RedGreenCheck:
    record = store.read_payload(name, RedGreenRecord, kind=ObjectKind.RED_GREEN)
    return RedGreenCheck(record, store.object_path(record.evidence_id).exists())


def _check_red_green(store: ObjectStore, case_id: str, name: str) -> RedGreenCheck:
    frozen = load_frozen_case(store, case_id)
    return check_red_green_digests(
        store,
        name,
        frozen,
        loaded_case(frozen, store.read_blobs(case_id, case_blob_names(frozen))),
        store.read_envelope(case_id).files,
    )


def _stages(
    events: tuple[JournalEvent, ...], checkpoint: RunCheckpoint | None
) -> tuple[str | None, dict[str, TrialStage]]:
    mode: str | None = None
    stages = (
        dict(parse_model(canonical_json(checkpoint.state), AttemptCheckpoint).attempts)
        if checkpoint is not None
        else {}
    )
    after = checkpoint.sequence if checkpoint is not None else 0
    for event in events:
        if event.event == "run-options":
            mode = parse_model(canonical_json(event.data), RunOptions).mode
        elif (
            event.event == "attempt-state"
            and event.attempt_id is not None
            and event.sequence > after
        ):
            stages[event.attempt_id] = parse_model(canonical_json(event.data), AttemptState).stage
    return mode, stages


def _rubric_views(case: LoadedCase) -> tuple[CaseRubricView, ...]:
    declared = {item.criterion_id for item in case.rubrics}
    views = []
    for item in effective_rubrics(case):
        origin: Literal["case", "default", "overridden"]
        if item.criterion_id not in DEFAULT_RUBRIC_IDS:
            origin = "case"
        elif item.criterion_id in declared:
            origin = "overridden"
        else:
            origin = "default"
        views.append(
            CaseRubricView(
                criterion_id=item.criterion_id,
                rubric=item.rubric,
                origin=origin,
            )
        )
    return tuple(views)


def resolve_target(store: ObjectStore, reference: str) -> ViewerTarget:
    if re.fullmatch(RUN_ID_PATTERN, reference):
        try:
            RunStore(store.root).inspect(reference, limit=MAX_REQUEST_JOURNAL_BYTES)
        except NotFoundError as missing:
            try:
                identifier = store.resolve(reference)
            except DryheaveError:
                raise missing from None
            report_run(store, identifier, journal_limit=MAX_REQUEST_JOURNAL_BYTES)
            return ViewerTarget(kind="report", id=identifier)
        return ViewerTarget(kind="run", id=reference)
    identifier = store.resolve(reference)
    report_run(store, identifier, journal_limit=MAX_REQUEST_JOURNAL_BYTES)
    return ViewerTarget(kind="report", id=identifier)


class ViewerService:
    def __init__(
        self,
        store: ObjectStore,
        *,
        target: ViewerTarget | None = None,
        max_detail_bytes: int = MAX_DETAIL_BYTES,
        max_verified_red_green: int = MAX_VERIFIED_RED_GREEN,
        max_request_journal_bytes: int = MAX_REQUEST_JOURNAL_BYTES,
    ) -> None:
        self.store = store
        self.target = target
        self._executions: OrderedDict[tuple[str, int, int, int], ExecutionJournal] = OrderedDict()
        self._executions_lock = threading.Lock()
        self.max_detail_bytes = max_detail_bytes
        self.max_verified_red_green = max_verified_red_green
        self.max_request_journal_bytes = max_request_journal_bytes

    def session(self) -> SessionView:
        return SessionView(target=self.target)

    def labels(self) -> LabelIndex:
        names: dict[str, list[str]] = {}
        for name, identifier in self.store.aliases().items():
            names.setdefault(identifier, []).append(name)
        return LabelIndex(
            labels={identifier: tuple(sorted(names[identifier])) for identifier in sorted(names)}
        )

    def runs(self, *, offset: int = 0, limit: int = 25) -> RunListing:
        if offset < 0 or not 1 <= limit <= MAX_LIST_LIMIT:
            raise InputError(f"Listing requires offset >= 0 and 1 <= limit <= {MAX_LIST_LIMIT}.")
        runs = RunStore(self.store.root)
        identifiers = runs.list_runs()
        budget = MAX_LIST_JOURNAL_BYTES
        rows = []
        for run_id in identifiers[offset : offset + limit]:
            row, used = self._row(runs, run_id, max(0, min(MAX_ROW_JOURNAL_BYTES, budget)))
            budget -= used
            rows.append(row)
        return RunListing(runs=tuple(rows), offset=offset, limit=limit, total=len(identifiers))

    def _row(self, runs: RunStore, run_id: str, allowance: int) -> tuple[RunRow, int]:
        try:
            prefix = runs.summarize(run_id, limit=allowance)
            mode, stages = _stages(prefix.events, prefix.checkpoint)
        except DryheaveError as error:
            return RunRow(run_id=run_id, error=_failure(error)[0]), 0
        except OSError:
            return RunRow(run_id=run_id, error="unreadable"), 0
        return RunRow(
            run_id=run_id,
            experiment_id=prefix.metadata.experiment_id,
            created_at=prefix.metadata.created_at,
            durable_sequence=None if prefix.truncated else len(prefix.events),
            observed_events=len(prefix.events),
            truncated=prefix.truncated,
            counted_through=None
            if prefix.checkpoint is None
            else max(prefix.checkpoint.sequence, len(prefix.events)),
            mode=mode,
            attempts=len(stages),
            finished=sum(stage == TrialStage.FINISHED for stage in stages.values()),
        ), prefix.bytes_read

    def _execution(self, run_id: str) -> ExecutionJournal:
        try:
            info = (self.store.root / "runs" / run_id / "events.jsonl").stat()
        except OSError:
            return ExecutionJournal(
                RunStore(self.store.root).inspect(run_id, limit=self.max_request_journal_bytes)
            )
        key = (run_id, info.st_ino, info.st_size, info.st_mtime_ns)
        with self._executions_lock:
            cached = self._executions.get(key)
            if cached is not None:
                self._executions.move_to_end(key)
                return cached
        execution = ExecutionJournal(
            RunStore(self.store.root).inspect(run_id, limit=self.max_request_journal_bytes)
        )
        with self._executions_lock:
            self._executions[key] = execution
            while len(self._executions) > PARSED_JOURNAL_CACHE:
                self._executions.popitem(last=False)
        return execution

    def progress(self, run_id: str) -> RunProgress:
        if not re.fullmatch(RUN_ID_PATTERN, run_id):
            raise InputError("Expected a 32-character lowercase run ID.")
        execution = self._execution(run_id)
        journal = execution.journal
        return RunProgress(
            run_id=run_id,
            experiment_id=journal.metadata.experiment_id,
            created_at=journal.metadata.created_at,
            durable_sequence=journal.sequence,
            mode=execution.options.mode if execution.options else None,
            attempts=tuple(
                AttemptProgress(
                    attempt_id=state.attempt_id,
                    trial_id=state.trial_id,
                    stage=state.stage.value,
                    capture_id=state.capture_id,
                    quarantine_id=state.quarantine_id,
                    grading_id=state.grading_id,
                )
                for state in execution.attempts.values()
            ),
        )

    def run_report(self, run_id: str) -> RunReport:
        if not re.fullmatch(RUN_ID_PATTERN, run_id):
            raise InputError("Expected a 32-character lowercase run ID.")
        return report_run(self.store, run_id, execution=self._execution(run_id))

    def portable_report(self, report_id: str) -> RunReport:
        if not re.fullmatch(OBJECT_ID_PATTERN, report_id):
            raise InputError("Expected a lowercase SHA-256 object ID.")
        return report_run(self.store, report_id, journal_limit=self.max_request_journal_bytes)

    def compare(
        self,
        before: str,
        after: str,
        *,
        before_variant: str | None = None,
        after_variant: str | None = None,
    ) -> Comparison:
        return compare_runs(
            self.store,
            before,
            after,
            before_variant=before_variant,
            after_variant=after_variant,
            journal_limit=self.max_request_journal_bytes,
        )

    def _attempt(self, kind: str, source_id: str, attempt_id: str) -> tuple[str, AttemptIdentity]:
        if kind == "run":
            if not re.fullmatch(RUN_ID_PATTERN, source_id):
                raise InputError("Expected a 32-character lowercase run ID.")
            execution = self._execution(source_id)
            state = execution.attempts.get(attempt_id)
            if state is None:
                raise NotFoundError(f"Run has no retained attempt: {attempt_id}")
            return execution.journal.metadata.run_id, AttemptIdentity(
                state.capture_id, state.quarantine_id, state.grading_id
            )
        run_id, attempt = self._report_attempt(source_id, attempt_id)
        return run_id, AttemptIdentity(
            attempt.capture_id, attempt.quarantine_id, attempt.grading_id
        )

    def _report_attempt(self, report_id: str, attempt_id: str) -> tuple[str, AttemptReport]:
        if not re.fullmatch(OBJECT_ID_PATTERN, report_id):
            raise InputError("Expected a lowercase SHA-256 object ID.")
        report = report_run(self.store, report_id, journal_limit=self.max_request_journal_bytes)
        attempt = next((item for item in report.attempts if item.attempt_id == attempt_id), None)
        if attempt is None:
            raise NotFoundError(f"Report has no retained attempt: {attempt_id}")
        return report.run_id, attempt

    def _retained_capture(
        self, run_id: str, attempt_id: str, identity: AttemptIdentity
    ) -> CaptureView:
        identifier = identity.capture_id or identity.quarantine_id
        quarantined = identity.capture_id is None and identity.quarantine_id is not None
        if identifier is None:
            return CaptureView(
                capture=None,
                capture_id=None,
                quarantine_id=None,
                quarantined=False,
                status="unavailable",
                reason="No capture was retained for this attempt.",
                reason_code="not_retained",
            )
        try:
            capture, quarantined = self._capture_payload(identifier)
            if (capture.run_id, capture.attempt_id) != (run_id, attempt_id):
                raise IntegrityError("Captured payload identity differs from the retained attempt.")
        except DryheaveError as error:
            code, reason = _failure(error)
            return CaptureView(
                capture=None,
                capture_id=identity.capture_id,
                quarantine_id=identity.quarantine_id,
                quarantined=quarantined,
                status="unavailable" if isinstance(error, NotFoundError) else "invalid",
                reason=reason,
                reason_code=code,
            )
        return CaptureView(
            capture=capture,
            capture_id=identity.capture_id,
            quarantine_id=identity.quarantine_id,
            quarantined=quarantined,
            status="ok",
        )

    def _capture_payload(self, identifier: str) -> tuple[CapturedAttempt, bool]:
        envelope = self.store.read_envelope(identifier)
        if envelope.kind == ObjectKind.CAPTURE:
            return parse_model(canonical_json(envelope.payload), CapturedAttempt), False
        if envelope.kind == ObjectKind.QUARANTINE:
            record = parse_model(canonical_json(envelope.payload), QuarantinedCapture)
            return record.capture, True
        raise IntegrityError("Retained attempt evidence has an unexpected object kind.")

    def _read_detail(self, identifier: str, name: str) -> DetailContent:
        try:
            content = self.store.read_blob_bounded(identifier, name, limit=self.max_detail_bytes)
        except LimitError:
            return DetailContent(
                status="refused",
                reason="The retained bytes exceed the viewer's per-response read limit.",
                reason_code="serve_limit",
                limit_bytes=self.max_detail_bytes,
            )
        except DryheaveError as error:
            code, reason = _failure(error)
            return DetailContent(
                status="unavailable" if isinstance(error, NotFoundError) else "invalid",
                reason=reason,
                reason_code=code,
            )
        encoding: ContentEncoding = "utf-8"
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            encoding = "base64"
            text = base64.b64encode(content).decode("ascii")
        return DetailContent(
            status="ok",
            size=len(content),
            sha256=digest(content),
            encoding=encoding,
            content=text,
        )

    def dialogue(self, kind: str, source_id: str, attempt_id: str) -> DialogueView:
        run_id, identity = self._attempt(kind, source_id, attempt_id)
        view = self._retained_capture(run_id, attempt_id, identity)
        capture = view.capture
        if capture is None:
            return DialogueView(
                attempt_id=attempt_id,
                capture_id=view.capture_id,
                quarantine_id=view.quarantine_id,
                quarantined=view.quarantined,
                status=view.status,
                reason=view.reason,
                reason_code=view.reason_code,
            )
        return DialogueView(
            attempt_id=attempt_id,
            capture_id=view.capture_id,
            quarantine_id=view.quarantine_id,
            quarantined=view.quarantined,
            status="ok",
            interaction_coverage=capture.interaction_coverage,
            capture_errors=capture.errors,
            evidence_omissions=capture.evidence_omissions,
            messages=tuple(
                DialogueLine(role=message.role, text=message.text) for message in capture.dialogue
            ),
        )

    def patch(self, kind: str, source_id: str, attempt_id: str) -> PatchView:
        run_id, identity = self._attempt(kind, source_id, attempt_id)
        view = self._retained_capture(run_id, attempt_id, identity)
        capture = view.capture
        name = capture.workspace.patch_file if capture is not None else None
        detail = self._patch_detail(view, name)
        return PatchView(
            attempt_id=attempt_id,
            capture_id=view.capture_id,
            quarantine_id=view.quarantine_id,
            quarantined=view.quarantined,
            status=detail.status,
            reason=detail.reason,
            reason_code=detail.reason_code,
            name=name,
            workspace_complete=capture.workspace.complete if capture is not None else None,
            omissions=detail.omissions,
            limit_bytes=detail.limit_bytes,
            bytes=detail.size,
            sha256=detail.sha256,
            encoding=detail.encoding,
            content=detail.content,
        )

    def _patch_detail(self, view: CaptureView, name: str | None) -> DetailContent:
        capture = view.capture
        if capture is None:
            return DetailContent(
                status=view.status, reason=view.reason, reason_code=view.reason_code
            )
        if name is None:
            omissions = tuple(
                SavedFileOmissionView(
                    path=item.path, reason=item.reason, intentional=item.intentional
                )
                for item in capture.workspace.omissions
                if item.path == "."
            )
            if omissions:
                return DetailContent(
                    status="omitted",
                    reason="The capture recorded why no final patch was retained.",
                    reason_code="capture_omission",
                    omissions=omissions,
                )
            return DetailContent(
                status="unavailable",
                reason="No final patch was retained.",
                reason_code="not_retained",
            )
        identifier = view.capture_id or view.quarantine_id
        if identifier is None:
            return DetailContent(
                status="unavailable",
                reason="No capture was retained for this attempt.",
                reason_code="not_retained",
            )
        return self._read_detail(identifier, name)

    def _grading_record(
        self, run_id: str, attempt_id: str, identity: AttemptIdentity
    ) -> GradingRecord:
        if identity.grading_id is None:
            return GradingRecord(
                grading=None,
                grading_id=None,
                status="unavailable",
                reason="No finished grading.",
                reason_code="not_retained",
            )
        try:
            grading = self.store.read_payload(identity.grading_id, Grading, kind=ObjectKind.RESULT)
            if (grading.run_id, grading.attempt_id) != (run_id, attempt_id):
                raise IntegrityError("Grading identity differs from the retained attempt.")
        except DryheaveError as error:
            code, reason = _failure(error)
            return GradingRecord(
                grading=None,
                grading_id=identity.grading_id,
                status="unavailable" if isinstance(error, NotFoundError) else "invalid",
                reason=reason,
                reason_code=code,
            )
        return GradingRecord(grading=grading, grading_id=identity.grading_id, status="ok")

    def _evidence(self, run_id: str, attempt_id: str, identity: AttemptIdentity) -> EvidenceView:
        record = self._grading_record(run_id, attempt_id, identity)
        if record.grading is None:
            return EvidenceView(
                grading=None,
                evidence=None,
                evidence_id=None,
                grading_id=record.grading_id,
                status=record.status,
                reason=record.reason,
                reason_code=record.reason_code,
            )
        grading = record.grading
        if grading.evidence_id is None:
            return EvidenceView(
                grading=grading,
                evidence=None,
                evidence_id=None,
                grading_id=record.grading_id,
                status="unavailable",
                reason="The grading retained no verifier evidence.",
                reason_code="not_retained",
            )
        try:
            evidence = self.store.read_payload(
                grading.evidence_id, GradingEvidence, kind=ObjectKind.GRADING_EVIDENCE
            )
            if (evidence.run_id, evidence.attempt_id) != (run_id, attempt_id):
                raise IntegrityError("Evidence identity differs from the retained attempt.")
        except DryheaveError as error:
            code, reason = _failure(error)
            return EvidenceView(
                grading=grading,
                evidence=None,
                evidence_id=grading.evidence_id,
                grading_id=record.grading_id,
                status="unavailable" if isinstance(error, NotFoundError) else "invalid",
                reason=reason,
                reason_code=code,
            )
        return EvidenceView(
            grading=grading,
            evidence=evidence,
            evidence_id=grading.evidence_id,
            grading_id=record.grading_id,
            status="ok",
        )

    def _latest_judge_response(
        self, evidence_id: str, evidence: GradingEvidence, judge_calls: list[str]
    ) -> JudgeResponse | None:
        by_call: dict[str, str] = {}
        for name in evidence.files:
            match = JUDGE_RESPONSE_FILE.search(name)
            if match:
                by_call[match.group(1)] = name
        for call_id in reversed(judge_calls):
            response_name = by_call.get(call_id)
            if response_name is None:
                continue
            try:
                content = self.store.read_blob_bounded(
                    evidence_id, response_name, limit=self.max_detail_bytes
                )
                return parse_model(content, JudgeResponse)
            except DryheaveError:
                continue
        return None

    def reasoning(self, kind: str, source_id: str, attempt_id: str) -> JudgeReasoningView:
        run_id, identity = self._attempt(kind, source_id, attempt_id)
        return self.reasoning_for_identity(run_id, attempt_id, identity)

    def reasoning_for_identity(
        self, run_id: str, attempt_id: str, identity: AttemptIdentity
    ) -> JudgeReasoningView:
        view = self._evidence(run_id, attempt_id, identity)
        if view.grading is None or view.evidence is None or view.evidence_id is None:
            return JudgeReasoningView(
                attempt_id=attempt_id,
                grading_id=view.grading_id,
                status=view.status,
                reason=view.reason,
                reason_code=view.reason_code,
            )
        grading = view.grading
        judge_calls = [
            charge.identity
            for role in grading.roles
            if role.role == "judge"
            for charge in role.records
        ]
        response = self._latest_judge_response(view.evidence_id, view.evidence, judge_calls)
        if response is None:
            return JudgeReasoningView(
                attempt_id=attempt_id,
                grading_id=view.grading_id,
                status="unavailable",
                reason="No judge reasoning was retained for this grading.",
                reason_code="not_retained",
            )
        criterion_rationale = {item.criterion_id: item.rationale for item in response.judgments}
        return JudgeReasoningView(
            attempt_id=attempt_id,
            grading_id=view.grading_id,
            status="ok",
            criteria=tuple(
                CriterionReasoning(
                    criterion_id=item.criterion_id,
                    rationale=criterion_rationale.get(item.criterion_id),
                )
                for item in grading.criteria
            ),
        )

    def review(self, kind: str, source_id: str, attempt_id: str) -> ReviewView:
        if kind == "run":
            self._attempt(kind, source_id, attempt_id)
            execution = self._execution(source_id)
            material = load_material(
                self.store, run_refs(self.store, execution, attempt_id), execution.journal.events
            )
        else:
            run_id, attempt = self._report_attempt(source_id, attempt_id)
            refs = AttemptRefs(
                run_id=run_id,
                attempt_id=attempt_id,
                capture_id=attempt.capture_id,
                quarantine_id=attempt.quarantine_id,
                grading_id=None,
                case_id=attempt.result.case_id if attempt.result else None,
            )
            material = load_material(self.store, refs, None, grading=attempt.result)
        return ReviewView(attempt_id=attempt_id, status="ok", lanes=review_lanes(material))

    def _frozen_case_for_view(self, store: ObjectStore, case_id: str) -> LoadedCase:
        case = store.load(case_id, FrozenCase, kind=ObjectKind.CASE)
        manifest = store.get(case_id, kind=ObjectKind.CASE)
        if manifest.references != case_references(case):
            raise InputError("Frozen case reference closure does not match its runtime inputs.")
        if tuple(sorted(manifest.files)) != case.files:
            raise InputError("Frozen case blob list does not match its declared files.")
        return loaded_case(case, store.read_blobs(case_id, case_blob_names(case)))

    def case(self, case_id: str) -> CaseView:
        if not re.fullmatch(OBJECT_ID_PATTERN, case_id):
            raise InputError("Expected a lowercase SHA-256 case ID.")
        bounded = ObjectStore(self.store.root, read_budget=self.max_detail_bytes)
        case = self._frozen_case_for_view(bounded, case_id)
        frozen = case.frozen
        content = frozen.case
        try:
            starting_commit = load_repository(bounded, frozen.source.repository).commit
        except DryheaveError:
            starting_commit = None
        return CaseView(
            case_id=case_id,
            title=content.title,
            opening_prompt=content.start.opening_prompt,
            phases=tuple(phase.name for phase in content.phase),
            criteria=tuple(
                CaseCriterionView(
                    criterion_id=item.criterion.id,
                    phase=item.phase,
                    must=item.criterion.must,
                    user_knows=item.criterion.user_knows,
                    user_volunteers=item.criterion.user_volunteers,
                    pass_if=item.criterion.pass_if,
                    verifier=verifier_command(item.criterion.verifier)
                    if item.criterion.verifier
                    else None,
                )
                for item in (
                    *phase_criteria(content),
                    *(
                        check
                        for check in after_run_checks(content)
                        if check.criterion.verifier is not None
                    ),
                )
            ),
            background=content.user.background,
            follow_ups=tuple(
                CaseFollowUpView(
                    follow_up_id=item.follow_up_id,
                    phase=item.phase,
                    prompt=item.prompt,
                    if_asked=item.if_asked,
                    slash=item.slash,
                )
                for item in follow_ups(content)
            ),
            rubrics=_rubric_views(case),
            skip_defaults=content.after_the_run.skip_defaults,
            metrics=tuple(
                CaseMetricsView(
                    metrics_id=item.id, description=item.measures, command=metric_command(item)
                )
                for item in content.after_the_run.metric
            ),
            limits=content.limits,
            required_tools=content.start.required_tools,
            repository_id=frozen.source.repository,
            voice_id=frozen.voice_id,
            starting_commit=starting_commit,
            solution_patch=solution_patch(frozen) is not None,
        )

    def evidence(self, kind: str, source_id: str, attempt_id: str) -> EvidenceListing:
        run_id, identity = self._attempt(kind, source_id, attempt_id)
        view = self._evidence(run_id, attempt_id, identity)
        if view.evidence is None:
            return EvidenceListing(
                attempt_id=attempt_id,
                grading_id=view.grading_id,
                evidence_id=view.evidence_id,
                status=view.status,
                reason=view.reason,
                reason_code=view.reason_code,
            )
        return EvidenceListing(
            attempt_id=attempt_id,
            grading_id=view.grading_id,
            evidence_id=view.evidence_id,
            status="ok",
            files=tuple(sorted(view.evidence.files)),
            omissions=view.evidence.omissions,
            complete=not view.evidence.omissions,
        )

    def evidence_file(
        self, kind: str, source_id: str, attempt_id: str, name: str
    ) -> EvidenceFileView:
        try:
            validate_relative_path(name)
        except ValueError as error:
            raise InputError("Evidence file name must be a normalized relative path.") from error
        run_id, identity = self._attempt(kind, source_id, attempt_id)
        view = self._evidence(run_id, attempt_id, identity)
        detail = self._evidence_detail(view, name)
        return EvidenceFileView(
            attempt_id=attempt_id,
            grading_id=view.grading_id,
            evidence_id=view.evidence_id,
            name=name,
            status=detail.status,
            reason=detail.reason,
            reason_code=detail.reason_code,
            limit_bytes=detail.limit_bytes,
            bytes=detail.size,
            sha256=detail.sha256,
            encoding=detail.encoding,
            content=detail.content,
        )

    def _evidence_detail(self, view: EvidenceView, name: str) -> DetailContent:
        if view.evidence is None or view.evidence_id is None:
            return DetailContent(
                status=view.status, reason=view.reason, reason_code=view.reason_code
            )
        if name not in view.evidence.files:
            raise NotFoundError(f"Evidence has no file named {name!r}.")
        return self._read_detail(view.evidence_id, name)

    def red_green(self, run_id: str) -> RedGreenView:
        if not re.fullmatch(RUN_ID_PATTERN, run_id):
            raise InputError("Expected a 32-character lowercase run ID.")
        metadata = RunStore(self.store.root).read_metadata(run_id)
        case_ids: tuple[str, ...] = ()
        input_error = None
        try:
            experiment = self.store.read_payload(
                metadata.experiment_id, FrozenExperiment, kind=ObjectKind.EXPERIMENT
            )
            case_ids = experiment.case_ids
        except DryheaveError as error:
            input_error = _failure(error)[1]
        budget = self.max_verified_red_green
        bounded = ObjectStore(self.store.root, read_budget=self.max_detail_bytes)
        red_green: dict[str, tuple[RedGreenEntry, ...]] = {}
        unreadable: list[str] = []
        for case_id in dict.fromkeys(case_ids):
            try:
                entries = self._case_entries(bounded, case_id, verify=budget > 0)
            except DryheaveError:
                unreadable.append(case_id)
                entries = ()
            budget -= len(entries)
            red_green[case_id] = entries
        return RedGreenView(
            run_id=run_id,
            experiment_id=metadata.experiment_id,
            input_error=input_error,
            red_green=red_green,
            unreadable_cases=tuple(unreadable),
        )

    def case_red_green(self, case_id: str) -> CaseRedGreenView:
        if not re.fullmatch(OBJECT_ID_PATTERN, case_id):
            raise InputError("Expected a lowercase SHA-256 case ID.")
        return CaseRedGreenView(
            case_id=case_id,
            red_green=self._case_entries(
                ObjectStore(self.store.root, read_budget=self.max_detail_bytes),
                case_id,
                verify=self.max_verified_red_green > 0,
            ),
        )

    def _case_entries(
        self, bounded: ObjectStore, case_id: str, *, verify: bool
    ) -> tuple[RedGreenEntry, ...]:
        frozen = self.store.read_payload(case_id, FrozenCase, kind=ObjectKind.CASE)
        if frozen.red_green_id is None:
            return ()
        return (self._red_green_entry(bounded, case_id, frozen.red_green_id, verify=verify),)

    def _red_green_entry(
        self, store: ObjectStore, case_id: str, name: str, *, verify: bool
    ) -> RedGreenEntry:
        try:
            checked = (
                _check_red_green(store, case_id, name)
                if verify
                else _unverified_red_green(store, name)
            )
        except LimitError:
            return RedGreenEntry(
                red_green_id=name,
                case_id=case_id,
                verification="unverified",
                reason="Retained evidence exceeds the viewer's per-response read limit.",
                reason_code="serve_limit",
            )
        except DryheaveError as error:
            code, reason = _failure(error)
            return RedGreenEntry(
                red_green_id=name,
                case_id=case_id,
                verification="failed",
                reason=reason,
                reason_code=code,
            )
        return RedGreenEntry(
            red_green_id=name,
            case_id=case_id,
            verification="verified" if verify else "unverified",
            reason=None
            if verify
            else "Verification was not attempted within the viewer's per-request budget.",
            reason_code=None if verify else "verification_budget",
            status=checked.record.status,
            created_at=checked.record.created_at,
            evidence_complete=checked.record.evidence_complete and checked.evidence,
            omissions=checked.record.omissions
            + (() if checked.evidence else (RED_GREEN_EVIDENCE_OMITTED,)),
        )
