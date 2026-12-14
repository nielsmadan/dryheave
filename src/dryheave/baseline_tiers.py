from functools import lru_cache
from importlib.resources import files
from typing import Literal

from pydantic import Field

from dryheave.models import StrictModel
from dryheave.serialization import parse_model

Tier = Literal["small", "medium", "large"]


class TierThresholds(StrictModel):
    turns: int = Field(gt=0)
    minutes: int = Field(gt=0)
    patch_lines: int = Field(gt=0)
    must_criteria: int = Field(gt=0)
    phases: int = Field(gt=0)


class RoleDefaults(StrictModel):
    simulated_user: str
    judge: str


class TierTable(StrictModel):
    schema_version: Literal[1] = 1
    medium: TierThresholds
    large: TierThresholds
    models: dict[Literal["claude", "codex"], dict[Tier, str]]
    roles: RoleDefaults


@lru_cache(maxsize=1)
def tier_table() -> TierTable:
    content = files("dryheave").joinpath("resources", "baseline", "tiers.json").read_bytes()
    return parse_model(content, TierTable)
