import json

import pytest
from pydantic import ValidationError

from dryheave.experiment_models import (
    LongPromptRates,
    PriceRate,
    PriceTable,
    ScoringConfig,
    done_check_judge_recipe,
)
from dryheave.models import ObjectKind
from dryheave.role_models import RoleBudget, RoleRecipe
from dryheave.serialization import canonical_json, parse_model
from dryheave.storage import ObjectStore


def test_price_rate_without_cache_write_1h_round_trips_byte_identically() -> None:
    old = (
        b'{"model":"root-model","uncached_input":1.0,"cache_read":0.5,'
        b'"cache_write":1.0,"output":2.0}'
    )
    rate = PriceRate.model_validate_json(old)
    assert rate.cache_write_1h is None
    assert canonical_json(rate) == canonical_json(json.loads(old))


def test_price_rate_with_a_long_prompt_tier_round_trips_byte_identically() -> None:
    old = (
        b'{"model":"tiered","uncached_input":0.1,"cache_read":0.01,"cache_write":0.125,'
        b'"output":0.5,"long_prompt":{"above_total_input_tokens":100000,'
        b'"uncached_input":0.5,"cache_read":0.05,"cache_write":0.625,"output":2.5}}'
    )
    rate = PriceRate.model_validate_json(old)
    assert rate.long_prompt == LongPromptRates(
        above_total_input_tokens=100000,
        uncached_input=0.5,
        cache_read=0.05,
        cache_write=0.625,
        output=2.5,
    )
    assert canonical_json(rate) == canonical_json(json.loads(old))


def test_price_rate_rejects_a_long_prompt_tier_without_the_base_1h_rate() -> None:
    tier = {"above_total_input_tokens": 10, "uncached_input": 1, "cache_read": 1}
    rate = {"model": "m", "uncached_input": 1, "cache_read": 1, "cache_write": 1, "output": 1}
    with pytest.raises(ValidationError, match="long_prompt needs cache_write_1h"):
        PriceRate.model_validate(
            {**rate, "cache_write_1h": 2, "long_prompt": {**tier, "cache_write": 1, "output": 1}}
        )
    accepted = PriceRate.model_validate(
        {
            **rate,
            "cache_write_1h": 2,
            "long_prompt": {**tier, "cache_write": 1, "cache_write_1h": 2, "output": 1},
        }
    )
    assert accepted.long_prompt is not None
    assert accepted.long_prompt.cache_write_1h == 2


def test_price_rate_carries_cache_write_1h_when_present() -> None:
    rate = PriceRate(
        model="claude-sonnet-4-6",
        uncached_input=3.0,
        cache_read=0.30,
        cache_write=3.75,
        cache_write_1h=6.0,
        output=15.0,
    )
    assert rate.cache_write_1h == 6.0
    assert "cache_write_1h" in json.loads(rate.model_dump_json())


def test_stored_scoring_config_nesting_a_price_rate_pins_its_object_id(
    store: ObjectStore,
) -> None:
    scoring = ScoringConfig(
        prices=PriceTable(
            version="fixture-v1",
            effective_date="2026-01-01",
            currency="USD",
            rates=(
                PriceRate(
                    model="root-model",
                    uncached_input=1.0,
                    cache_read=0.5,
                    cache_write=1.0,
                    output=2.0,
                ),
            ),
        )
    )
    identifier = store.put(ObjectKind.SCORING, scoring)
    assert identifier == "16118c83c469b0dabcea959bb2270bd874146d7ad93ec8344075335fe1c90f40"


def test_scoring_config_without_done_check_judge_drops_the_field() -> None:
    scoring = ScoringConfig()
    assert "done_check_judge" not in json.loads(scoring.model_dump_json())
    assert parse_model(canonical_json(scoring), ScoringConfig) == scoring


def test_scoring_config_round_trips_a_declared_done_check_judge() -> None:
    scoring = ScoringConfig(done_check_judge=RoleRecipe(kind="scripted"))
    dumped = json.loads(scoring.model_dump_json())
    assert dumped["done_check_judge"]["kind"] == "scripted"
    assert parse_model(canonical_json(scoring), ScoringConfig) == scoring


def test_done_check_judge_recipe_prefers_the_done_check_judge_over_the_judge() -> None:
    judge = RoleRecipe(kind="scripted", budget=RoleBudget(max_calls=2))
    done_check_judge = RoleRecipe(kind="scripted", budget=RoleBudget(max_calls=5))
    scoring = ScoringConfig(judge=judge, done_check_judge=done_check_judge)
    assert done_check_judge_recipe(scoring) == done_check_judge


def test_done_check_judge_recipe_falls_back_to_the_judge() -> None:
    judge = RoleRecipe(kind="scripted", budget=RoleBudget(max_calls=2))
    scoring = ScoringConfig(judge=judge)
    assert done_check_judge_recipe(scoring) == judge


def test_done_check_judge_recipe_is_none_without_a_usable_recipe() -> None:
    assert done_check_judge_recipe(ScoringConfig()) is None
    exhausted = RoleRecipe(kind="scripted", budget=RoleBudget(max_calls=0))
    assert done_check_judge_recipe(ScoringConfig(judge=exhausted)) is None
    assert done_check_judge_recipe(ScoringConfig(done_check_judge=exhausted)) is None
