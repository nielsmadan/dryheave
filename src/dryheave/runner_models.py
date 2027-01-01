from typing import Literal

from pydantic import AwareDatetime, Field, SerializerFunctionWrapHandler, model_serializer

from dryheave.drivers.models import (
    CleanupReport,
    LaunchObservation,
    Observation,
    ProcessIdentity,
    StalledCall,
    Submission,
    UsageObservation,
)
from dryheave.models import Name, ObjectId, RelativePath, RunId, StrictModel, TrialStage
from dryheave.profile_models import LaunchPlan
from dryheave.role_models import DialogueMessage, RoleCall
from dryheave.saved_files_models import SavedFiles


class BudgetFigures(StrictModel):
    max_turns: int = Field(default=60, ge=1, le=1000)
    max_user_replies: int = Field(default=40, ge=1, le=100)
    max_done_checks: int = Field(default=20, ge=0, le=1000)


class RunBudget(BudgetFigures):
    pass


class RunOptions(StrictModel):
    mode: Literal["native", "offline-fixture"] = "native"
    strict: bool = False
    runtime_root: str | None = None
    transport: str | None = None
    follow_ups: bool = False
    budget: RunBudget = Field(default_factory=RunBudget)
    budgets: dict[ObjectId, RunBudget] = Field(default_factory=dict)
    baseline_runs: dict[ObjectId, RunId] = Field(default_factory=dict)
    baseline_of: ObjectId | None = None

    @model_serializer(mode="wrap")
    def serialized(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        value: dict[str, object] = handler(self)
        if not self.follow_ups:
            value.pop("follow_ups", None)
        for name in ("budgets", "baseline_runs"):
            if not getattr(self, name):
                value.pop(name, None)
        if self.baseline_of is None:
            value.pop("baseline_of", None)
        return value

    def for_case(self, case_id: str) -> "RunOptions":
        return self.model_copy(update={"budget": self.budgets.get(case_id, self.budget)})


MAX_OWNED_PER_EVENT = 1024


class RunLocation(StrictModel):
    store_root: str = Field(min_length=1)
    case_folders: tuple[str, ...] = ()
    runtime_root: str | None = None
    transport: str | None = None


class OwnedProcesses(StrictModel):
    identities: tuple[ProcessIdentity, ...] = Field(min_length=1, max_length=MAX_OWNED_PER_EVENT)


class AttemptCheckpoint(StrictModel):
    attempts: dict[Name, TrialStage]


class FeedbackEvent(StrictModel):
    follow_up_id: Name
    kind: Literal["follow_up", "done_check", "dialog"]
    outcome: Literal["sent", "passed", "failed", "nudged", "answered", "unavailable"]
    turn: int = Field(ge=0)
    failed_criteria: tuple[Name, ...] = ()
    call_ids: tuple[Name, ...] = ()
    seconds: float | None = Field(default=None, ge=0)
    delivered_text: str | None = Field(default=None, min_length=1, max_length=32000)

    @model_serializer(mode="wrap")
    def serialized(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        value: dict[str, object] = handler(self)
        if self.delivered_text is None:
            value.pop("delivered_text", None)
        return value


class FeedbackProgress(StrictModel):
    follow_ups: tuple[Name, ...]
    position: int = Field(ge=0)
    events: tuple[FeedbackEvent, ...] = ()


class FeedbackRecord(StrictModel):
    event: FeedbackEvent
    position: int = Field(ge=0)


class AttemptState(StrictModel):
    attempt_id: Name
    trial_id: Name
    stage: TrialStage = TrialStage.RESERVED
    created_at: AwareDatetime
    workspace: str
    runtime: Name | None = None
    runtime_parent: str | None = None
    terminal_session: str | None = None
    launch_plan: LaunchPlan | None = None
    launch_attempted: bool = False
    launch: LaunchObservation | None = None
    owned: tuple[ProcessIdentity, ...] = ()
    submission: Submission | None = None
    calls: tuple[RoleCall, ...] = ()
    capture_id: ObjectId | None = None
    grading_id: ObjectId | None = None
    quarantine_id: ObjectId | None = None
    capture_error: str | None = None
    stop_reason: str | None = None
    follow_up_position: int | None = Field(default=None, ge=0)

    @model_serializer(mode="wrap")
    def serialized(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        value: dict[str, object] = handler(self)
        if self.follow_up_position is None:
            value.pop("follow_up_position", None)
        return value


class CapturedAttempt(StrictModel):
    schema_version: Literal[1] = 1
    run_id: RunId
    bench_id: ObjectId
    trial_id: Name
    attempt_id: Name
    case_id: ObjectId
    profile_id: ObjectId
    voice_id: ObjectId
    simulated_user_id: ObjectId
    scoring_id: ObjectId
    mode: Literal["native", "offline-fixture"]
    isolation: Literal["repository-object"] = "repository-object"
    grading: Literal["pending"] = "pending"
    agent_completion: Literal["ungraded"] = "ungraded"
    created_at: AwareDatetime
    captured_at: AwareDatetime
    setup_seconds: float | None = Field(default=None, ge=0)
    agent_seconds: float | None = Field(ge=0)
    interaction_coverage: Literal["observed", "partial"] = "observed"
    stop_reason: str
    last_observation: Observation | None
    accepted_turns: int = Field(ge=0)
    delivery_attempts: int = Field(ge=0)
    dialogue: tuple[DialogueMessage, ...]
    launch_plan: LaunchPlan | None
    launch: LaunchObservation | None
    cleanup: CleanupReport
    usage: UsageObservation
    role_calls: tuple[RoleCall, ...]
    workspace: SavedFiles
    evidence_files: dict[RelativePath, ObjectId]
    evidence_omissions: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    limitations: tuple[str, ...] = (
        "Native execution isolates repository objects, not host access.",
        "Native telemetry and detached-process visibility are partial.",
        "Cheat check, counting, deterministic grading and price calculation are pending.",
    )
    feedback: FeedbackProgress | None = None
    stalled_calls: tuple[StalledCall, ...] = ()

    @model_serializer(mode="wrap")
    def serialized(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        value: dict[str, object] = handler(self)
        if self.feedback is None:
            value.pop("feedback", None)
        if not self.stalled_calls:
            value.pop("stalled_calls", None)
        return value


class QuarantinedCapture(StrictModel):
    schema_version: Literal[1] = 1
    input_integrity: Literal["unverified"] = "unverified"
    failure: str
    capture: CapturedAttempt


class RunSummary(StrictModel):
    run_id: RunId
    bench_id: ObjectId
    options: RunOptions | None
    scheduled_trials: int | None
    input_error: str | None = None
    attempts: tuple[AttemptState, ...]
    unstarted_trials: tuple[Name, ...]
    pending_grading: tuple[ObjectId, ...]
