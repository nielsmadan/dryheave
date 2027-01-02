import json
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    Field,
    SerializerFunctionWrapHandler,
    ValidationError,
    model_serializer,
    model_validator,
)

from dryheave.baseline_tiers import tier_table
from dryheave.bench_models import MAX_TRIALS
from dryheave.errors import ConflictError, InputError, NotFoundError
from dryheave.filesystem import atomic_write, read_bytes
from dryheave.models import EFFORTS, Effort, Name, RunId, StrictModel, checked_name, role_problem
from dryheave.pi_policy import validate_pi_effort
from dryheave.runner_models import BudgetFigures, RunBudget
from dryheave.serialization import parse_json

BENCH_FILE_LIMIT = 1024 * 1024
SKIPPED = "skipped"
FIGURES = ("max_turns", "max_user_replies", "max_done_checks")
DEFAULT_SIMULATED_USER = tier_table().roles.simulated_user
DEFAULT_JUDGE = tier_table().roles.judge


def _role(value: str) -> str:
    problem = role_problem(value)
    if problem is not None:
        raise ValueError(problem)
    return value


RoleText = Annotated[str, AfterValidator(_role)]


class BenchVariant(StrictModel):
    name: Name
    agent: Literal["claude", "codex", "pi"]
    model: str = Field(min_length=1)
    effort: Effort | Literal["off"] | None = None
    removed_mcp_servers: tuple[str, ...] = ()

    @model_validator(mode="after")
    def agent_effort(self) -> Self:
        if self.agent == "pi":
            validate_pi_effort(self.effort)
        elif self.effort is not None and self.effort not in EFFORTS:
            raise ValueError(f"effort {self.effort!r} is not one of {', '.join(EFFORTS)}")
        return self


class BenchCase(StrictModel):
    case: Name
    baseline: RunId | Literal["skipped"]


class BenchBudget(BudgetFigures):
    from_baseline: bool = False

    @model_validator(mode="after")
    def derived_figures_stay_unset(self) -> Self:
        given = [name for name in FIGURES if name in self.model_fields_set]
        if self.from_baseline and given:
            flags = ", ".join(f"--{name.replace('_', '-')}" for name in given)
            raise ValueError(
                f"from_baseline (--budget-from-baseline) derives the budget; drop {', '.join(given)} ({flags})"
            )
        return self

    @model_serializer(mode="wrap")
    def serialized(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        value: dict[str, object] = handler(self)
        if self.from_baseline:
            return {"from_baseline": True}
        value.pop("from_baseline", None)
        return value

    def run_budget(self) -> RunBudget:
        return RunBudget(
            max_turns=self.max_turns,
            max_user_replies=self.max_user_replies,
            max_done_checks=self.max_done_checks,
        )


class BenchFile(StrictModel):
    schema_version: Literal[1] = 1
    cases: tuple[BenchCase, ...] = Field(min_length=1, max_length=100)
    variants: tuple[BenchVariant, ...] = Field(min_length=1, max_length=100)
    repetitions: int = Field(default=1, gt=0, le=1000)
    seed: int = Field(default=0, ge=0, le=2**63 - 1)
    simulated_user: RoleText = DEFAULT_SIMULATED_USER
    judge: RoleText = DEFAULT_JUDGE
    done_check_judge: RoleText | None = None
    follow_ups: bool = True
    budget: BenchBudget = Field(default_factory=BenchBudget)

    @model_validator(mode="after")
    def distinct_bounded_trials(self) -> Self:
        if len({item.case for item in self.cases}) != len(self.cases):
            raise ValueError("cases must be distinct")
        if len({item.name for item in self.variants}) != len(self.variants):
            raise ValueError("variant names must be distinct")
        if len(self.cases) * len(self.variants) * self.repetitions > MAX_TRIALS:
            raise ValueError(f"bench exceeds {MAX_TRIALS} trials")
        if self.budget.from_baseline and not self.follow_ups:
            raise ValueError(
                "from_baseline (--budget-from-baseline) sizes the budget from a baseline, which "
                "always runs with follow-ups; drop follow_ups: false (--no-follow-ups) or from_baseline"
            )
        return self

    def skipped(self) -> tuple[str, ...]:
        return tuple(item.case for item in self.cases if item.baseline == SKIPPED)


def bench_name(name: str) -> str:
    return checked_name("Bench name", name)


def bench_file_path(directory: Path, name: str) -> Path:
    return directory / f"{bench_name(name)}.json"


def _refusal(error: ValidationError) -> str:
    return "Invalid bench file: " + "; ".join(
        f"{'.'.join(str(part) for part in item['loc']) or '<root>'}: "
        + (
            item["msg"].removeprefix("Value error, ")
            if item["type"] == "value_error"
            else item["type"]
        )
        for item in error.errors(include_url=False, include_context=False, include_input=False)
    )


def bench_file(data: dict[str, object]) -> BenchFile:
    try:
        return BenchFile.model_validate(data)
    except ValidationError as error:
        raise InputError(_refusal(error)) from error


def read_bench_file(path: Path) -> BenchFile:
    try:
        content = read_bytes(path, limit=BENCH_FILE_LIMIT)
    except FileNotFoundError as error:
        raise NotFoundError(
            f"No bench file {path}; create it with `dryheave bench create {path.stem} ...`."
        ) from error
    try:
        parse_json(content)
        return BenchFile.model_validate_json(content)
    except InputError as error:
        raise InputError(f"{path}: {error}") from error
    except ValidationError as error:
        raise InputError(f"{path}: {_refusal(error)}") from error


def write_bench_file(path: Path, bench: BenchFile, *, replace: bool) -> None:
    if not replace and path.exists():
        raise ConflictError(f"{path} already exists; pass --replace to overwrite it.")
    content = json.dumps(bench.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n"
    try:
        atomic_write(path, content.encode("utf-8"), replace=replace)
    except FileExistsError as error:
        raise ConflictError(f"{path} already exists; pass --replace to overwrite it.") from error
