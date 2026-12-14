import json
from importlib.resources import files

import pytest

from dryheave.baseline_tiers import TierTable, tier_table
from dryheave.errors import InputError
from dryheave.serialization import parse_model

SHIPPED = json.loads(files("dryheave").joinpath("resources", "baseline", "tiers.json").read_bytes())


def test_the_shipped_table_names_a_model_for_every_tier_and_raises_every_threshold():
    table = tier_table()
    assert {agent: set(models) for agent, models in table.models.items()} == {
        "claude": {"small", "medium", "large"},
        "codex": {"small", "medium", "large"},
    }
    medium, large = table.medium.model_dump(), table.large.model_dump()
    assert all(large[name] > medium[name] for name in medium)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"extra": 1}, "extra"),
        ({"schema_version": 2}, "schema_version"),
        ({"medium": SHIPPED["medium"] | {"turns": 0}}, "medium.turns"),
        ({"models": {"pi": SHIPPED["models"]["claude"]}}, "models"),
    ],
)
def test_a_table_with_unknown_or_invalid_fields_is_refused(change, message):
    with pytest.raises(InputError, match=message):
        parse_model(json.dumps(SHIPPED | change).encode(), TierTable)
