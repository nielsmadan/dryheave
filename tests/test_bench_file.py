import json

import pytest
from pydantic import ValidationError

from dryheave.bench_file import (
    BenchBudget,
    bench_file,
    bench_file_path,
    read_bench_file,
    write_bench_file,
)
from dryheave.errors import ConflictError, InputError, NotFoundError
from dryheave.runner_models import RunBudget, RunOptions

VARIANT = {"name": "sonnet", "agent": "claude", "model": "claude-sonnet-4-6", "effort": "low"}


def _bench(**changes):
    return bench_file(
        {"cases": ({"case": "task", "baseline": "skipped"},), "variants": (VARIANT,), **changes}
    )


def test_a_bench_file_round_trips_with_its_role_defaults(tmp_path):
    path = tmp_path / "benches" / "models.json"
    bench = _bench()
    write_bench_file(path, bench, replace=False)
    assert read_bench_file(path) == bench
    written = json.loads(path.read_text())
    assert (written["simulated_user"], written["judge"], written["follow_ups"]) == (
        "claude-sonnet-4-6@low",
        "claude-sonnet-4-6@medium",
        True,
    )
    assert written["budget"] == {"max_turns": 60, "max_user_replies": 40, "max_done_checks": 20}


def test_writing_refuses_an_existing_file_unless_replacing(tmp_path):
    path = tmp_path / "models.json"
    write_bench_file(path, _bench(), replace=False)
    with pytest.raises(ConflictError, match="pass --replace"):
        write_bench_file(path, _bench(repetitions=3), replace=False)
    write_bench_file(path, _bench(repetitions=3), replace=True)
    assert read_bench_file(path).repetitions == 3


def test_an_unknown_key_in_the_file_is_refused_naming_the_file(tmp_path):
    path = tmp_path / "models.json"
    write_bench_file(path, _bench(), replace=False)
    data = json.loads(path.read_text()) | {"notes": "edited by hand"}
    path.write_text(json.dumps(data))
    with pytest.raises(InputError, match=f"^{path}: .*notes"):
        read_bench_file(path)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("judge", "  ", "judge: expected MODEL or MODEL@EFFORT, got '  '"),
        ("simulated_user", "sonnet@turbo", "simulated_user: effort 'turbo' is not one of minimal"),
        ("done_check_judge", "a,b", "done_check_judge: expected MODEL or MODEL@EFFORT"),
    ],
)
def test_a_hand_edited_role_is_refused_naming_the_file_and_field(tmp_path, field, value, message):
    path = tmp_path / "models.json"
    write_bench_file(path, _bench(), replace=False)
    path.write_text(json.dumps(json.loads(path.read_text()) | {field: value}))
    with pytest.raises(InputError, match=f"^{path}: Invalid bench file: {message}"):
        read_bench_file(path)


def test_a_missing_bench_file_says_how_to_create_it(tmp_path):
    with pytest.raises(NotFoundError, match="dryheave bench create models"):
        read_bench_file(tmp_path / "benches" / "models.json")


def test_from_baseline_refuses_figures_and_writes_only_the_flag(tmp_path):
    with pytest.raises(
        InputError,
        match=r"from_baseline \(--budget-from-baseline\) derives the budget; "
        r"drop max_turns \(--max-turns\)",
    ):
        _bench(budget={"from_baseline": True, "max_turns": 12})
    with pytest.raises(
        InputError, match=r"drop follow_ups: false \(--no-follow-ups\) or from_baseline"
    ):
        _bench(follow_ups=False, budget={"from_baseline": True})
    path = tmp_path / "models.json"
    write_bench_file(path, _bench(budget={"from_baseline": True}), replace=False)
    assert json.loads(path.read_text())["budget"] == {"from_baseline": True}
    assert read_bench_file(path).budget.run_budget() == RunBudget()


def test_set_figures_become_the_run_budget():
    budget = BenchBudget.model_validate({"max_turns": 12, "max_done_checks": 0})
    assert budget.run_budget() == RunBudget(max_turns=12, max_done_checks=0)


def test_a_bench_budget_cannot_stand_in_for_a_run_budget():
    budget = BenchBudget(from_baseline=True)
    with pytest.raises(ValidationError, match="instance of RunBudget"):
        RunOptions(budget=budget)
    assert RunOptions(budget=budget.run_budget()).budget == RunBudget()


@pytest.mark.parametrize(
    "changes,message",
    [
        (
            {
                "cases": (
                    {"case": "task", "baseline": "skipped"},
                    {"case": "task", "baseline": "skipped"},
                )
            },
            "cases must be distinct",
        ),
        ({"variants": (VARIANT, VARIANT)}, "variant names must be distinct"),
        ({"cases": ({"case": "task", "baseline": "pending"},)}, "baseline"),
        ({"variants": (VARIANT | {"agent": "gemini"},)}, "agent"),
        ({"variants": (VARIANT | {"effort": "off"},)}, "effort 'off'"),
        (
            {
                "variants": (
                    {
                        "name": "local",
                        "agent": "pi",
                        "model": "localstub/stub-local",
                        "effort": "ultra",
                    },
                )
            },
            "Pi effort",
        ),
    ],
)
def test_invalid_bench_contents_are_refused(changes, message):
    with pytest.raises(InputError, match=message):
        _bench(**changes)


def test_pi_bench_variant_accepts_off_effort():
    bench = _bench(
        variants=(
            {
                "name": "local",
                "agent": "pi",
                "model": "localstub/stub-local",
                "effort": "off",
            },
        )
    )
    assert bench.variants[0].effort == "off"


def test_bench_file_paths_need_a_filename_safe_name(tmp_path):
    assert bench_file_path(tmp_path, "models-2") == tmp_path / "models-2.json"
    with pytest.raises(InputError, match=r"Bench name '\.\./x'"):
        bench_file_path(tmp_path, "../x")
