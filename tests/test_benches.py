import sys

import pytest

from conftest import add_criteria, put_changed, with_rubrics
from dryheave.bench_models import ScoringConfig, VariantSpec
from dryheave.benches import create_bench, load_bench, references, validate_bench_spec
from dryheave.errors import InputError
from dryheave.models import CommandSpec, ObjectKind
from dryheave.profile_models import DeriveSpec
from dryheave.profiles import derive_profile, load_profile
from dryheave.role_models import RoleBudget, RoleRecipe


def test_frozen_aliases_variants_and_pair_seed(store, benchmark):
    draft = benchmark.model_copy(
        update={
            "repetitions": 2,
            "seed": 41,
            "variants": (
                *benchmark.variants,
                VariantSpec(name="changed", profile="agent", model="different-model"),
            ),
        }
    )
    pinned = validate_bench_spec(store, draft)
    assert len(pinned.cases[0]) == 64
    identifier = create_bench(store, draft)
    frozen = load_bench(store, identifier)
    assert len(frozen.trials) == 4
    assert load_profile(store, frozen.variants[1].profile_id).recipe.model == "different-model"
    assert len({trial.seed for trial in frozen.trials}) == 2
    changed = derive_profile(store, "agent", DeriveSpec(recipe_changes={"model": "later"}))
    store.set_alias("agent", changed, replace=True)
    assert load_bench(store, identifier) == frozen
    assert create_bench(store, pinned) == identifier


def test_frozen_bench_id_is_pinned(store):
    from dryheave.bench_models import FrozenBench, FrozenVariant, TrialSpec

    case_id = "a" * 64
    profile_id = "b" * 64
    simulated_user_id = "c" * 64
    scoring_id = "d" * 64
    frozen = FrozenBench(
        name="Pinned",
        case_ids=(case_id,),
        variants=(FrozenVariant(name="base", profile_id=profile_id),),
        repetitions=1,
        seed=0,
        simulated_user_id=simulated_user_id,
        scoring_id=scoring_id,
        trials=(
            TrialSpec(
                trial_id="t-" + "e" * 24,
                case_id=case_id,
                profile_id=profile_id,
                variant="base",
                repetition=1,
                seed=0,
            ),
        ),
    )
    identifier = store.put(ObjectKind.BENCH, frozen)
    assert identifier == "269b8037e7552cf398d16cc4b5476ccf0a5759a9ad03af14297c5cd5a7e0572f"


def test_trial_validation_rejects_alias_duplicates_and_unknown_criteria(store, benchmark):
    store.set_alias("same-task", store.resolve("task"))
    with pytest.raises(InputError, match="same case"):
        validate_bench_spec(store, benchmark.model_copy(update={"cases": ("task", "same-task")}))
    bad = benchmark.simulated_user.script[0].decision.model_copy(
        update={"criterion_ids": ("secret",)}
    )
    script = benchmark.simulated_user.model_copy(
        update={
            "script": (benchmark.simulated_user.script[0].model_copy(update={"decision": bad}),)
        }
    )
    with pytest.raises(InputError, match="outside"):
        validate_bench_spec(store, benchmark.model_copy(update={"simulated_user": script}))


def test_domain_load_rejects_manually_inconsistent_expansion(store, benchmark):
    identifier = create_bench(store, benchmark)
    frozen = load_bench(store, identifier)
    bad = store.put(
        ObjectKind.BENCH,
        frozen.model_copy(update={"seed": 99}),
        references=store.get(identifier).references,
    )
    with pytest.raises(InputError, match="expansion"):
        load_bench(store, bad)


def test_role_literal_credentials_are_rejected_without_echo(store, benchmark):
    from dryheave.models import CommandSpec
    from dryheave.role_models import RoleRecipe

    recipe = RoleRecipe(
        kind="json-command",
        isolation="trusted-native",
        command=CommandSpec(argv=("simulated-user", "--api-key", "synthetic-credential")),
    )
    with pytest.raises(InputError, match="runtime reference") as error:
        validate_bench_spec(store, benchmark.model_copy(update={"simulated_user": recipe}))
    assert "synthetic-credential" not in str(error.value)


def test_done_check_judge_recipe_gets_the_same_validation_as_the_judge(store, benchmark):
    secret_bearing = RoleRecipe(
        kind="json-command",
        isolation="trusted-native",
        command=CommandSpec(argv=("simulated-user", "--api-key", "synthetic-credential")),
    )
    with pytest.raises(InputError, match="runtime reference") as error:
        validate_bench_spec(
            store,
            benchmark.model_copy(
                update={"scoring": ScoringConfig(done_check_judge=secret_bearing)}
            ),
        )
    assert "synthetic-credential" not in str(error.value)
    scripted = benchmark.model_copy(
        update={"scoring": ScoringConfig(done_check_judge=RoleRecipe())}
    )
    for operation in (validate_bench_spec, create_bench):
        with pytest.raises(InputError, match="done-check judge"):
            operation(store, scripted)


def test_frozen_done_check_judge_revalidated_on_load(store, benchmark):
    usable = RoleRecipe(
        kind="json-command",
        isolation="trusted-native",
        command=CommandSpec(argv=(sys.executable, "judge.py")),
    )
    draft = benchmark.model_copy(
        update={"scoring": ScoringConfig(judge=usable, done_check_judge=usable)}
    )
    identifier = create_bench(store, draft)
    frozen = load_bench(store, identifier)
    frozen = frozen.model_copy(
        update={
            "scoring_id": store.put(
                ObjectKind.SCORING,
                ScoringConfig(judge=usable, done_check_judge=RoleRecipe()),
            )
        }
    )
    invalid = store.put(ObjectKind.BENCH, frozen, references=references(frozen))
    with pytest.raises(InputError, match="done-check judge"):
        load_bench(store, invalid)


@pytest.mark.parametrize(
    "graded, judge_kind, valid",
    [
        ("judged-criterion", "absent", False),
        ("judged-criterion", "scripted", False),
        ("judged-criterion", "disabled", False),
        ("judged-criterion", "enabled", True),
        ("rubric", "absent", True),
        ("rubric", "scripted", False),
        ("none", "scripted", False),
    ],
)
def test_judge_usability_is_checked_in_drafts_and_frozen_loads(
    store, benchmark, graded, judge_kind, valid
):
    interface = {
        "id": "interface",
        "must": True,
        "user_knows": "Keep the public interface.",
        "pass_if": "The implementation preserves the existing public interface.",
    }
    if graded == "judged-criterion":
        case_id = put_changed(
            store, benchmark.cases[0], lambda case: add_criteria(case, "fix", interface)
        )
    elif graded == "rubric":
        case_id = with_rubrics(
            store,
            benchmark.cases[0],
            {"quality": "The implementation preserves the existing public interface."},
        )
    else:
        case_id = put_changed(store, benchmark.cases[0], lambda case: case)
    usable = RoleRecipe(
        kind="json-command",
        isolation="trusted-native",
        command=CommandSpec(argv=(sys.executable, "judge.py")),
    )
    judge = {
        "absent": None,
        "scripted": RoleRecipe(),
        "disabled": usable.model_copy(update={"budget": RoleBudget(max_calls=0)}),
        "enabled": usable,
    }[judge_kind]
    draft = benchmark.model_copy(
        update={"cases": (case_id,), "scoring": ScoringConfig(judge=judge)}
    )
    if valid:
        validate_bench_spec(store, draft)
        assert load_bench(store, create_bench(store, draft)).case_ids == (case_id,)
        return
    for operation in (validate_bench_spec, create_bench):
        with pytest.raises(InputError, match="judge"):
            operation(store, draft)
    usable_draft = draft.model_copy(update={"scoring": ScoringConfig(judge=usable)})
    frozen = load_bench(store, create_bench(store, usable_draft))
    frozen = frozen.model_copy(update={"scoring_id": store.put(ObjectKind.SCORING, draft.scoring)})
    invalid = store.put(ObjectKind.BENCH, frozen, references=references(frozen))
    with pytest.raises(InputError, match="judge"):
        load_bench(store, invalid)
