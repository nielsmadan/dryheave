from typing import Literal, Self

from pydantic import AwareDatetime, Field, model_validator

from dryheave.judges import CriterionJudgment, CriterionVerdict
from dryheave.models import Name, ObjectId, RelativePath, StrictModel
from dryheave.result_models import CheckExecution, RedGreenStatus, verifier_verdict
from dryheave.role_models import RoleCall

RedGreenFlag = Literal["met_on_red", "unmet_on_green"]


def execution_verdict(execution: CheckExecution | None) -> CriterionVerdict:
    if execution is None or execution.outcome not in {"pass", "fail"}:
        return "unclear"
    return verifier_verdict(execution) or "unclear"


def red_green_flags(
    red: CriterionVerdict, green: CriterionVerdict | None
) -> tuple[RedGreenFlag, ...]:
    flags: list[RedGreenFlag] = []
    if red == "met":
        flags.append("met_on_red")
    if green == "unmet":
        flags.append("unmet_on_green")
    return tuple(flags)


def criterion_status(red: CriterionVerdict, green: CriterionVerdict | None) -> RedGreenStatus:
    if red_green_flags(red, green):
        return "failed"
    return "passed" if red == "unmet" and green == "met" else "unavailable"


class CriterionRedGreen(StrictModel):
    criterion_id: Name
    phase: Name | None
    must: bool
    source: Literal["verifier", "judge"]
    red: CriterionVerdict
    green: CriterionVerdict | None
    flags: tuple[RedGreenFlag, ...]
    status: RedGreenStatus
    red_execution: CheckExecution | None = None
    green_execution: CheckExecution | None = None
    red_judgment: CriterionJudgment | None = None
    green_judgment: CriterionJudgment | None = None

    @model_validator(mode="after")
    def observed_verdicts(self) -> Self:
        judged = (self.red_judgment, self.green_judgment)
        executions = (self.red_execution, self.green_execution)
        if self.source == "verifier":
            if self.red_execution is None or any(judged):
                raise ValueError("verifier criteria carry executions and no judgments")
            expected = (
                execution_verdict(self.red_execution),
                None if self.green_execution is None else execution_verdict(self.green_execution),
            )
        else:
            if any(executions):
                raise ValueError("judged criteria carry judgments and no executions")
            if self.green is None and self.green_judgment is not None:
                raise ValueError("a green judgment needs a green side")
            expected = (
                self.red_judgment.verdict if self.red_judgment else "unclear",
                None
                if self.green is None
                else self.green_judgment.verdict
                if self.green_judgment
                else "unclear",
            )
        if (self.red, self.green) != expected:
            raise ValueError("criterion verdicts differ from their observed evidence")
        if self.flags != red_green_flags(self.red, self.green):
            raise ValueError("criterion flags differ from its verdicts")
        if self.status != criterion_status(self.red, self.green):
            raise ValueError("criterion red/green status differs from its verdicts")
        return self


def red_green_status(criteria: tuple[CriterionRedGreen, ...]) -> RedGreenStatus:
    statuses = [item.status for item in criteria]
    if all(status == "passed" for status in statuses):
        return "passed"
    return "failed" if "failed" in statuses else "unavailable"


class RedGreenEvidence(StrictModel):
    schema_version: Literal[1] = 1
    case_name: Name
    fingerprint: ObjectId
    files: dict[RelativePath, ObjectId]


class RedGreenRecord(StrictModel):
    schema_version: Literal[1] = 1
    case_name: Name
    fingerprint: ObjectId
    repository_id: ObjectId
    created_at: AwareDatetime
    criteria: tuple[CriterionRedGreen, ...] = Field(min_length=1)
    judge_calls: tuple[RoleCall, ...] = ()
    status: RedGreenStatus
    evidence_id: ObjectId
    evidence_complete: bool
    omissions: tuple[str, ...] = ()
    limitations: tuple[str, ...] = (
        "Judged criteria are judged from the files alone, once per side; a model verdict is not an executed check.",
        "Verifier copies do not run start.setup; required tools and declared environment references must already be available.",
        "Native repository copies do not isolate host access; detached process telemetry is partial.",
    )

    @model_validator(mode="after")
    def evidence_contract(self) -> Self:
        if len({item.criterion_id for item in self.criteria}) != len(self.criteria):
            raise ValueError("red/green criteria must be distinct")
        if self.evidence_complete != (not self.omissions):
            raise ValueError("evidence completeness must match omissions")
        expected = red_green_status(self.criteria) if self.evidence_complete else "unavailable"
        if self.status != expected:
            raise ValueError("overall red/green status differs from criterion evidence")
        return self

    @property
    def flagged(self) -> tuple[CriterionRedGreen, ...]:
        return tuple(item for item in self.criteria if item.flags)
