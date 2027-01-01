from typing import Literal

from pydantic import AwareDatetime, Field, SerializerFunctionWrapHandler, model_serializer

from dryheave.drivers.models import StalledCall
from dryheave.models import Name, ObjectId, RunId, StrictModel
from dryheave.result_models import (
    AttemptOutcome,
    DoneCheckVerdict,
    Grading,
    OutcomeReason,
    RoleMetrics,
)
from dryheave.runner_models import RunBudget


class Distribution(StrictModel):
    count: int = Field(ge=0)
    unknown: int = Field(ge=0)
    minimum: float | None
    maximum: float | None
    mean: float | None
    median: float | None
    stdev: float | None


Counting = Literal["counted", "excluded", "ungraded", "unchecked"]


class PriceBasis(StrictModel):
    kinds: tuple[tuple[str, int], ...] = ()
    bases: tuple[tuple[str, int], ...] = ()
    currencies: tuple[str, ...] = ()
    versions: tuple[str, ...] = ()
    dates: tuple[str, ...] = ()


class CreditRow(StrictModel):
    case_id: ObjectId
    criterion_id: Name
    must: bool
    phase: Name | None
    attempts: int = Field(ge=0)
    met: int = Field(ge=0)
    unmet: int = Field(ge=0)
    unclear: int = Field(ge=0)
    disputed: int = Field(ge=0)
    unprompted: int = Field(ge=0)
    mentioned: int = Field(ge=0)
    nudged: int = Field(ge=0)
    missed: int = Field(ge=0)
    unreached: int = Field(ge=0)
    nudged_attempts: int = Field(ge=0)
    nudged_rate: float | None = Field(ge=0, le=1)
    right_first_time_met: int = Field(ge=0)
    first_checked: int = Field(ge=0)
    right_first_time_met_rate: float | None = Field(ge=0, le=1)
    regressions: int = Field(ge=0)


class CreditSummary(StrictModel):
    attempts: int = Field(ge=0)
    outcomes: dict[str, int] = Field(default_factory=dict)
    outcome_reasons: dict[str, int] = Field(default_factory=dict)
    pass_rate: float | None = Field(ge=0, le=1)
    unaided_score: Distribution
    nudge_rounds: Distribution
    unreached_attempts: int = Field(default=0, ge=0)
    other_problems: int = Field(default=0, ge=0)
    criteria: tuple[CreditRow, ...] = ()


class AttemptTopline(StrictModel):
    latest: bool
    turns: int | None
    seconds: float | None
    tokens: int | None
    cost: float | None
    currency: str | None
    outcome: AttemptOutcome | None = None
    outcome_reason: OutcomeReason | None = None
    unaided_score: float | None = None
    nudge_rounds: int | None = None
    right_first_time: DoneCheckVerdict | None = None
    follow_ups: str | None = None
    follow_ups_delivered: int = 0
    follow_ups_declared: int = 0
    counted: bool = False


class GroupTopline(StrictModel):
    attempts: int = Field(ge=0)
    turns: float | None
    seconds: float | None
    tokens: float | None
    cost: float | None
    currency: str | None
    passes: int = 0
    graded: int = 0
    unaided_score: float | None = None
    nudge_rounds: float | None = None
    right_first_time_passes: int = 0
    right_first_time_attempts: int = 0
    follow_ups_delivered: int = 0
    follow_ups_declared: int = 0


class AttemptReport(StrictModel):
    attempt_id: Name
    trial_id: Name
    variant: Name | None
    stage: str
    grading_id: ObjectId | None
    capture_id: ObjectId | None = None
    quarantine_id: ObjectId | None = None
    pairing_id: ObjectId | None = None
    result: Grading | None
    current_exclusions: tuple[str, ...] = ()
    raw_evidence: Literal["available", "invalid", "unavailable"]
    mode: Literal["native", "offline-fixture"] | None = None
    roles: tuple[RoleMetrics, ...] = ()
    counting: Counting | None = None
    topline: AttemptTopline | None = None
    stalled_calls: tuple[StalledCall, ...] = ()

    @model_serializer(mode="wrap")
    def serialized(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        value: dict[str, object] = handler(self)
        for name in ("counting", "topline"):
            if getattr(self, name) is None:
                value.pop(name, None)
        if not self.stalled_calls:
            value.pop("stalled_calls", None)
        return value


class CriterionSummary(StrictModel):
    case_id: ObjectId
    criterion_id: Name
    passes: int = Field(ge=0)
    graded: int = Field(ge=0)
    scores: Distribution


class MetricSummary(StrictModel):
    case_id: ObjectId
    metric_id: Name
    label: str
    unit: str | None
    values: Distribution


class GroupMetrics(StrictModel):
    variant: str
    mode: str
    scheduled_trials: int | None
    attempts: int
    completed: int
    scored: int
    counted: int
    cheat_check_excluded: int
    not_counted_reasons: dict[str, int]
    counted_passes: int
    counted_completion_rate: float | None
    agents_reporting_completion: int
    durations: Distribution
    input_tokens: Distribution
    output_tokens: Distribution
    accepted_turns: Distribution
    known_spend_by_currency: dict[str, float]
    unknown_cost_records: int
    partial_cost_attempts: int
    costs: Distribution
    cache_read_tokens: Distribution | None = None
    cache_write_tokens: Distribution | None = None
    total_input_tokens: Distribution | None = None
    criteria: tuple[CriterionSummary, ...] = ()
    metrics: tuple[MetricSummary, ...] = ()
    user_replies: Distribution | None = None
    cost_by_role: dict[str, Distribution] = Field(default_factory=dict)
    price_basis: PriceBasis | None = None
    credit: CreditSummary | None = None
    topline: GroupTopline | None = None

    @model_serializer(mode="wrap")
    def serialized(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        value: dict[str, object] = handler(self)
        for name in ("criteria", "metrics"):
            if not getattr(self, name):
                value.pop(name, None)
        for name in ("user_replies", "price_basis", "credit", "topline"):
            if getattr(self, name) is None:
                value.pop(name, None)
        return value


NO_BASELINE = "No baseline: case untested, default budgets."


class BaselineVariant(StrictModel):
    case_id: ObjectId
    run_id: RunId
    label: str = Field(min_length=1, max_length=200)
    budget: RunBudget
    group: GroupMetrics


class RunReport(StrictModel):
    schema_version: Literal[2] = 2
    kind: Literal["run-report"] = "run-report"
    run_id: RunId
    created_at: AwareDatetime
    bench_id: ObjectId
    compatibility_id: ObjectId | None = None
    durable_sequence: int
    scheduled_trials: int | None
    unstarted_trials: tuple[Name, ...]
    input_error: str | None
    attempts: tuple[AttemptReport, ...]
    groups: tuple[GroupMetrics, ...]
    bench_name: Name | None = None
    budget: RunBudget | None = None
    budgets: dict[ObjectId, RunBudget] = Field(default_factory=dict)
    baselines: tuple[BaselineVariant, ...] = ()
    skipped_baselines: tuple[ObjectId, ...] = ()
    portable: bool = False
    omissions: tuple[str, ...] = ()
    limitations: tuple[str, ...] = (
        "Quality distributions use counted attempts; spending includes every retained attempt with observed costs.",
        "Native usage totals remain partial when descendant or category telemetry is missing.",
        "No significance claims are inferred from small samples.",
    )


class ModelSetup(StrictModel):
    status: Literal["configured", "none", "unavailable"]
    kind: str | None = None
    model: str | None = None
    effort: str | None = None
    identity: str | None = None


def _unavailable() -> ModelSetup:
    return ModelSetup(status="unavailable")


class RunSetup(StrictModel):
    schema_version: Literal[1] = 1
    kind: Literal["run-setup"] = "run-setup"
    run_id: RunId
    case_ids: tuple[ObjectId, ...] | None = None
    variants: dict[str, ModelSetup] = Field(default_factory=dict)
    simulated_user: ModelSetup = Field(default_factory=_unavailable)
    judge: ModelSetup = Field(default_factory=_unavailable)
    done_check_judge: ModelSetup = Field(default_factory=_unavailable)
    price_versions: tuple[str, ...] = ()
    issues: tuple[str, ...] = ()


class PairChange(StrictModel):
    case_id: ObjectId
    repetition: int
    before_attempt: Name
    after_attempt: Name
    before_outcome: str
    after_outcome: str
    criterion_changes: dict[str, tuple[str, str]]
    verdict_changes: dict[str, tuple[str, str]] = Field(default_factory=dict)


class Comparison(StrictModel):
    schema_version: Literal[1] = 1
    before: RunId
    after: RunId
    before_input: str
    after_input: str
    before_reference: str
    after_reference: str
    before_sequence: int
    after_sequence: int
    before_variant: str | None = None
    after_variant: str | None = None
    pairs: tuple[PairChange, ...]
    paired_count: int
    excluded_before: int
    excluded_after: int
    before_metrics: tuple[GroupMetrics, ...]
    after_metrics: tuple[GroupMetrics, ...]
    limitations: tuple[str, ...] = (
        "Pairs require identical case, criterion, simulated user, scoring, repetition, seed and execution mode identities.",
        "The latest retained attempt per compatible trial is selected; retries never erase prior spend.",
    )
