from typing import Literal, Self

from pydantic import (
    AwareDatetime,
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from dryheave.drivers.models import StalledCall
from dryheave.models import Name, ObjectId, RunId, StrictModel, TokenUsage
from dryheave.runner_models import FeedbackEvent

Outcome = Literal["pass", "fail", "error", "not_run"]
DoneCheckVerdict = Literal["passed", "failed", "unavailable", "none"]
FinalDoneCheck = Literal["passed", "failed", "unavailable", "unknown", "none"]
AttemptOutcome = Literal["pass", "fail", "indeterminate"]
OutcomeReason = Literal[
    "all_met",
    "unmet",
    "budget_exhausted",
    "disputed",
    "unclear",
    "phase_unreached",
    "simulated_user_failed",
    "grading_error",
]
CriterionCredit = Literal["unprompted", "mentioned", "nudged", "missed", "unreached"]
FinalVerdict = Literal["met", "unmet", "unclear", "disputed"]
VerifierVerdict = Literal["met", "unmet"]
RedGreenStatus = Literal["passed", "failed", "unavailable"]
VERIFIER_HARNESS_ERRORS = frozenset(
    {"verifier_cleanup_failed", "hidden_verifier_changed", "deadline_exhausted"}
)
VERIFIER_PROCESS_ENDINGS = frozenset({"exited", "timeout", "output_limit"})
CRITERION_TEXT_CHARACTERS = 600
CRITERION_EVIDENCE_CHARACTERS = 8000
MAX_OTHER_PROBLEMS = 20


class CheatFinding(StrictModel):
    finding_id: Name
    rule_id: Name
    confidence: Literal["confirmed", "suspected"]
    description: str
    evidence_hash: ObjectId


class CheatReview(StrictModel):
    finding_id: Name
    decision: Literal["dismiss", "uphold"]
    reviewer: str = Field(min_length=1, max_length=200)
    reason: str = Field(min_length=10, max_length=2000)
    reviewed_at: AwareDatetime


class CheatCheck(StrictModel):
    input_integrity: Literal["verified", "invalid", "unknown"]
    capture_integrity: Literal["verified", "invalid", "unavailable"]
    cleanup: Literal["stopped", "unresolved"]
    capture_complete: bool
    findings: tuple[CheatFinding, ...] = ()
    coverage: tuple[str, ...]


class CheckExecution(StrictModel):
    outcome: Outcome
    execution_observed: bool = False
    returncode: int | None = None
    process_outcome: str | None = None
    elapsed_seconds: float | None = Field(default=None, ge=0)
    stdout_sha256: ObjectId | None = None
    stderr_sha256: ObjectId | None = None
    error: str | None = None


def verifier_verdict(execution: CheckExecution) -> VerifierVerdict | None:
    if (
        execution.returncode is None
        or execution.process_outcome not in VERIFIER_PROCESS_ENDINGS
        or execution.error in VERIFIER_HARNESS_ERRORS
    ):
        return None
    return "met" if execution.outcome == "pass" else "unmet"


REPORT_WORDS = {
    "unmet": "not met",
    "disputed": "conflicting",
    "indeterminate": "no verdict",
    "all_met": "all met",
    "budget_exhausted": "budget exhausted",
    "phase_unreached": "phase not reached",
    "simulated_user_failed": "simulated user failed",
    "grading_error": "grading error",
}


def report_word(value: str) -> str:
    return REPORT_WORDS.get(value, value)


class CriterionResult(StrictModel):
    criterion_id: Name
    phase: Name | None
    must: bool
    source: Literal["verifier", "judge", "rubric"]
    outcome: Outcome
    verdict: FinalVerdict | None = None
    observation: str = Field(default="", max_length=CRITERION_TEXT_CHARACTERS)
    evidence: str = Field(default="", max_length=CRITERION_EVIDENCE_CHARACTERS)
    score: float | None = Field(default=None, ge=0, le=1)
    execution: CheckExecution | None = None
    red_green: RedGreenStatus | None = None
    evidence_hash: ObjectId | None = None
    error: str | None = None

    @model_validator(mode="after")
    def verdict_needs_outcome(self) -> Self:
        if self.verdict is not None and self.outcome not in {"pass", "fail"}:
            raise ValueError(f"criterion {self.criterion_id} has a verdict without an outcome")
        return self


class CriterionProgress(StrictModel):
    criterion_id: Name
    must: bool
    phase: Name
    credit: CriterionCredit
    nudges: int = Field(ge=0)
    mentioned: bool
    right_first_time: Literal["met", "unmet", "unclear"] | None = None
    regressions: int = Field(default=0, ge=0)


class PhaseNudgeRounds(StrictModel):
    phase: Name
    rounds: int = Field(ge=0)
    criterion_ids: tuple[Name, ...] = ()


class CriterionAccount(StrictModel):
    unaided_score: float | None = Field(ge=0, le=1)
    user_replies: int = Field(ge=0)
    nudge_rounds: int = Field(ge=0)
    reached_phases: tuple[Name, ...]
    unreached_phases: tuple[Name, ...] = ()
    nudge_rounds_by_phase: tuple[PhaseNudgeRounds, ...] = ()
    criteria: tuple[CriterionProgress, ...] = ()


class FeedbackOutcome(StrictModel):
    follow_ups: int = Field(ge=0)
    delivered_follow_ups: int = Field(ge=0)
    done_checks: int = Field(ge=0)
    nudges: int = Field(ge=0)
    fallbacks: int = Field(default=0, ge=0)
    dialogs_answered: int = Field(ge=0)
    right_first_time: DoneCheckVerdict
    final_done_check: FinalDoneCheck
    completed: bool = False
    done_check_seconds: float = Field(ge=0)
    events: tuple[FeedbackEvent, ...] = ()


MAX_METRIC_VALUES = 64
MAX_METRIC_TEXT = 500
MAX_ERROR_LENGTH = 1000


class MetricValue(StrictModel):
    metric_id: Name
    label: str = Field(min_length=1, max_length=200)
    value: int | float | bool | str
    unit: str | None = Field(default=None, min_length=1, max_length=200)
    better: Literal["higher", "lower"] | None = None

    @field_validator("value", mode="before")
    @classmethod
    def scalar_value(cls, value: object) -> object:
        if not isinstance(value, int | float | bool | str):
            raise ValueError("metric value must be a number, boolean or string")  # noqa: TRY004
        if isinstance(value, str) and len(value) > MAX_METRIC_TEXT:
            raise ValueError(f"metric string value exceeds {MAX_METRIC_TEXT} characters")
        return value


class MetricsResult(StrictModel):
    metrics_id: Name
    outcome: Literal["completed", "error"]
    values: tuple[MetricValue, ...] = Field(default=(), max_length=MAX_METRIC_VALUES)
    execution: CheckExecution | None = None
    error: str | None = Field(default=None, max_length=MAX_ERROR_LENGTH)

    @model_validator(mode="after")
    def distinct_values(self) -> Self:
        if len({item.metric_id for item in self.values}) != len(self.values):
            raise ValueError("metric IDs must be unique")
        return self


class UsageCharge(StrictModel):
    identity: str
    usage: TokenUsage | None
    observed_model: str | None = None
    requested_model: str | None = None
    model_basis: Literal["observed", "requested-root", "unknown", "scripted"] = "unknown"
    cost: float | None = Field(default=None, ge=0)
    cost_kind: Literal["estimated", "provider", "fixture", "unknown"] = "unknown"
    currency: str | None = None
    price_version: str | None = None
    price_date: str | None = None
    raw_evidence_sha256: ObjectId
    reason: str


AgentPartKind = Literal["main", "subagent", "unassigned"]


class AgentPartMetrics(StrictModel):
    kind: AgentPartKind
    agent_id: str | None = None
    parent_id: str | None = None
    name: str | None = None
    agent_type: str | None = None
    models: tuple[str, ...] = ()
    known_tokens: TokenUsage
    known_cost: float | None = Field(default=None, ge=0)
    currency: str | None = None
    coverage: Literal["complete", "partial", "unknown", "fixture"]
    record_count: int = Field(default=0, ge=0)

    @model_serializer(mode="wrap")
    def serialized(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        value: dict[str, object] = handler(self)
        for name in ("agent_id", "parent_id", "name", "agent_type"):
            if getattr(self, name) is None:
                value.pop(name, None)
        if not self.models:
            value.pop("models", None)
        return value


class RoleMetrics(StrictModel):
    role: Literal["agent", "simulated_user", "judge"]
    records: tuple[UsageCharge, ...]
    known_tokens: TokenUsage
    known_cost: float | None = Field(default=None, ge=0)
    currency: str | None = None
    coverage: Literal["complete", "partial", "unknown", "fixture"]
    reasons: tuple[str, ...]
    parts: tuple[AgentPartMetrics, ...] = ()

    @model_serializer(mode="wrap")
    def serialized(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        value: dict[str, object] = handler(self)
        if not self.parts:
            value.pop("parts", None)
        return value


class Grading(StrictModel):
    schema_version: Literal[2] = 2
    kind: Literal["grading"] = "grading"
    run_id: RunId
    bench_id: ObjectId
    trial_id: Name
    attempt_id: Name
    capture_id: ObjectId | None
    quarantine_id: ObjectId | None = None
    case_id: ObjectId | None
    profile_id: ObjectId | None
    simulated_user_id: ObjectId | None
    scoring_id: ObjectId | None
    criteria_id: ObjectId | None
    variant: Name | None
    repetition: int | None = Field(default=None, ge=1)
    seed: int | None = Field(default=None, ge=0)
    mode: Literal["native", "offline-fixture"]
    created_at: AwareDatetime
    phase: Literal["checked", "finished"]
    cheat_check: CheatCheck
    reviews: tuple[CheatReview, ...] = ()
    criteria: tuple[CriterionResult, ...] = ()
    outcome: AttemptOutcome = "indeterminate"
    outcome_reason: OutcomeReason | None = None
    other_problems: tuple[str, ...] = Field(default=(), max_length=MAX_OTHER_PROBLEMS)
    counted: bool = False
    not_counted_reasons: tuple[str, ...]
    stop_reason: str
    agent_observation: str | None
    accepted_turns: int | None = Field(default=None, ge=0)
    agent_seconds: float | None = Field(default=None, ge=0)
    setup_seconds: float | None = Field(default=None, ge=0)
    roles: tuple[RoleMetrics, ...]
    evidence_id: ObjectId | None = None
    evidence_complete: bool = True
    previous_id: ObjectId | None = None
    metrics: tuple[MetricsResult, ...] = ()
    criterion_account: CriterionAccount | None = None
    feedback: FeedbackOutcome | None = None
    rubric_set: str | None = None
    graded_case_id: ObjectId | None = None
    regrade_id: Name | None = None
    stalled_calls: tuple[StalledCall, ...] = ()
    limitations: tuple[str, ...] = (
        "Native repository-object isolation does not isolate host access.",
        "Native access and detached descendant telemetry remain partial.",
        "Input and capture IDs are provenance; cheat check/regrade requires their optional exact raw objects.",
        "Price estimates use frozen tables and are not current market quotes.",
    )

    @model_validator(mode="after")
    def counting_contract(self) -> Self:
        reviewed = {item.finding_id: item.decision for item in self.reviews}
        if self.counted and any(
            item.confidence == "confirmed" or reviewed.get(item.finding_id) != "dismiss"
            for item in self.cheat_check.findings
        ):
            raise ValueError(
                "counted grading results cannot retain unresolved cheat-check findings"
            )
        if self.counted and (
            self.phase != "finished"
            or self.not_counted_reasons
            or self.outcome == "indeterminate"
            or self.cheat_check.input_integrity != "verified"
            or self.cheat_check.capture_integrity != "verified"
            or self.cheat_check.cleanup != "stopped"
            or not self.cheat_check.capture_complete
            or not self.evidence_complete
        ):
            raise ValueError(
                "counted grading results require finished, scorable, unexcluded results"
            )
        if len({item.criterion_id for item in self.criteria}) != len(self.criteria):
            raise ValueError("criterion results must be distinct")
        if any(len(item) > CRITERION_TEXT_CHARACTERS for item in self.other_problems):
            raise ValueError(f"other problems are at most {CRITERION_TEXT_CHARACTERS} characters")
        if len({item.metrics_id for item in self.metrics}) != len(self.metrics):
            raise ValueError("metrics results must be distinct")
        if tuple(item.role for item in self.roles) != ("agent", "simulated_user", "judge"):
            raise ValueError("role accounting must cover agent, simulated user and judge")
        return self

    @model_serializer(mode="wrap")
    def serialized(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        value: dict[str, object] = handler(self)
        for name in ("metrics", "other_problems", "stalled_calls"):
            if not getattr(self, name):
                value.pop(name, None)
        for name in (
            "rubric_set",
            "criterion_account",
            "feedback",
            "graded_case_id",
            "regrade_id",
            "outcome_reason",
        ):
            if getattr(self, name) is None:
                value.pop(name, None)
        return value


class RegradeRecord(StrictModel):
    regrade_id: Name
    case_id: ObjectId | None = None
    grading_id: ObjectId | None = None


class GradingEvidence(StrictModel):
    schema_version: Literal[1] = 1
    run_id: RunId
    attempt_id: Name
    files: dict[str, ObjectId]
    omissions: tuple[str, ...] = ()
