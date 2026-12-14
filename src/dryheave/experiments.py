from pathlib import Path

from dryheave.case_file import CaseFile
from dryheave.cases import judged_criteria, load_frozen_case, user_criteria
from dryheave.errors import DryheaveError, InputError
from dryheave.experiment_models import (
    MAX_TRIALS,
    ExperimentDraft,
    FrozenExperiment,
    FrozenVariant,
    ScoringConfig,
    TrialSpec,
    VariantSpec,
)
from dryheave.filesystem import read_bytes
from dryheave.models import Manifest, ObjectKind, StrictModel
from dryheave.profile_models import DeriveSpec, NativeRecipe
from dryheave.profile_security import reject_secret_fields, validate_arguments
from dryheave.profiles import derive_profile, load_profile
from dryheave.role_models import RoleRecipe
from dryheave.serialization import canonical_json, digest, parse_model
from dryheave.storage import ObjectStore


def read_experiment(path: Path) -> ExperimentDraft:
    return parse_model(read_bytes(path, limit=4 * 1024 * 1024), ExperimentDraft)


def variant_changes(variant: VariantSpec) -> dict[str, object]:
    return {
        key: value
        for key, value in (
            ("model", variant.model),
            ("effort", variant.effort),
            ("workflow", variant.workflow),
        )
        if value is not None
    }


def validate_experiment(store: ObjectStore, draft: ExperimentDraft) -> ExperimentDraft:
    draft = parse_model(canonical_json(draft), ExperimentDraft)
    validate_role_recipe(draft.simulated_user)
    if draft.scoring.judge is not None:
        validate_role_recipe(draft.scoring.judge)
    if draft.scoring.done_check_judge is not None:
        validate_role_recipe(draft.scoring.done_check_judge)
    validate_judge(draft.scoring)
    case_ids = tuple(store.resolve(reference) for reference in draft.cases)
    if len(set(case_ids)) != len(case_ids):
        raise InputError("Different aliases resolve to the same case.")
    for case_id in case_ids:
        case = load_frozen_case(store, case_id).case
        validate_judge(draft.scoring, case)
        allowed = {item.id for item in user_criteria(case)}
        if any(
            not set(step.decision.criterion_ids) <= allowed for step in draft.simulated_user.script
        ):
            raise InputError("Scripted simulated user cites criteria outside an experiment case.")
    variants = []
    for variant in draft.variants:
        profile_id = store.resolve(variant.profile)
        profile = load_profile(store, profile_id)
        changes = variant_changes(variant)
        if changes:
            NativeRecipe.model_validate(profile.recipe.model_dump() | changes)
            if all(getattr(profile.recipe, key) == value for key, value in changes.items()):
                raise InputError("Variant override must change the frozen profile.")
        variants.append(variant.model_copy(update={"profile": profile_id}))
    return draft.model_copy(update={"cases": case_ids, "variants": tuple(variants)})


def expand_trials(
    cases: tuple[str, ...], variants: tuple[FrozenVariant, ...], repetitions: int, seed: int
) -> tuple[TrialSpec, ...]:
    trials = []
    for case_id in cases:
        for repetition in range(1, repetitions + 1):
            trial_seed = int(digest(f"{seed}:{case_id}:{repetition}".encode())[:15], 16)
            for variant in variants:
                identity = digest(
                    f"{case_id}:{variant.name}:{variant.profile_id}:{repetition}".encode()
                )
                trials.append(
                    TrialSpec(
                        trial_id="t-" + identity[:24],
                        case_id=case_id,
                        profile_id=variant.profile_id,
                        variant=variant.name,
                        repetition=repetition,
                        seed=trial_seed,
                    )
                )
    return tuple(sorted(trials, key=lambda item: digest(f"{seed}:{item.trial_id}".encode())))


def create_experiment(store: ObjectStore, draft: ExperimentDraft) -> str:
    pinned = validate_experiment(store, draft)
    variants = tuple(
        FrozenVariant(
            name=variant.name,
            profile_id=derive_profile(store, variant.profile, DeriveSpec(recipe_changes=changes))
            if (changes := variant_changes(variant))
            else variant.profile,
        )
        for variant in pinned.variants
    )
    simulated_user_id = store.put(ObjectKind.SIMULATED_USER, pinned.simulated_user)
    scoring_id = store.put(ObjectKind.SCORING, pinned.scoring)
    frozen = FrozenExperiment(
        name=pinned.name,
        case_ids=pinned.cases,
        variants=variants,
        repetitions=pinned.repetitions,
        seed=pinned.seed,
        simulated_user_id=simulated_user_id,
        scoring_id=scoring_id,
        trials=expand_trials(pinned.cases, variants, pinned.repetitions, pinned.seed),
        fixture=pinned.fixture,
        initial_input_policy=pinned.initial_input_policy,
    )
    return store.put(ObjectKind.EXPERIMENT, frozen, references=references(frozen))


def references(experiment: FrozenExperiment) -> tuple[str, ...]:
    return tuple(
        sorted(
            {
                *experiment.case_ids,
                *(variant.profile_id for variant in experiment.variants),
                experiment.simulated_user_id,
                experiment.scoring_id,
            }
        )
    )


def validate_role_recipe(recipe: RoleRecipe) -> None:
    if recipe.command is not None:
        validate_arguments(recipe.command.argv)
        reject_secret_fields(recipe.command.model_dump(mode="json"), location="role command")


def validate_judge(scoring: ScoringConfig, case: CaseFile | None = None) -> None:
    judge = scoring.judge
    if judge is not None and judge.kind == "scripted":
        raise InputError("Scripted roles are unsupported as judges.")
    if scoring.done_check_judge is not None and scoring.done_check_judge.kind == "scripted":
        raise InputError("Scripted roles are unsupported as done-check judges.")
    if (
        case is not None
        and judged_criteria(case)
        and (judge is None or judge.budget.max_calls == 0)
    ):
        raise InputError(
            "Criteria without a verifier need a non-scripted judge with a positive call budget."
        )


def load_role[T: StrictModel](
    store: ObjectStore, identifier: str, model: type[T], kind: ObjectKind
) -> T:
    role = store.load(identifier, model, kind=kind)
    manifest = store.get(identifier, kind=kind)
    if manifest.files or manifest.references:
        raise InputError("Role configuration must be self-contained.")
    if isinstance(role, RoleRecipe):
        validate_role_recipe(role)
    elif isinstance(role, ScoringConfig):
        if role.judge is not None:
            validate_role_recipe(role.judge)
        if role.done_check_judge is not None:
            validate_role_recipe(role.done_check_judge)
    return role


def load_experiment(store: ObjectStore, reference: str) -> FrozenExperiment:
    identifier = store.resolve(reference)
    frozen = store.load(identifier, FrozenExperiment, kind=ObjectKind.EXPERIMENT)
    manifest = store.get(identifier, kind=ObjectKind.EXPERIMENT)
    _validate_matrix(frozen, manifest)
    simulated_user = load_role(
        store, frozen.simulated_user_id, RoleRecipe, ObjectKind.SIMULATED_USER
    )
    scoring = load_role(store, frozen.scoring_id, ScoringConfig, ObjectKind.SCORING)
    validate_judge(scoring)
    for case_id in frozen.case_ids:
        case = load_frozen_case(store, case_id).case
        validate_judge(scoring, case)
        allowed = {item.id for item in user_criteria(case)}
        if any(not set(step.decision.criterion_ids) <= allowed for step in simulated_user.script):
            raise InputError("Frozen simulated user cites unavailable criteria.")
    for variant in frozen.variants:
        load_profile(store, variant.profile_id)
    return frozen


def _validate_matrix(frozen: FrozenExperiment, manifest: Manifest) -> None:
    if manifest.references != references(frozen) or manifest.files:
        raise InputError("Experiment input closure differs from its declared inputs.")
    if len(set(frozen.case_ids)) != len(frozen.case_ids) or len(
        {variant.name for variant in frozen.variants}
    ) != len(frozen.variants):
        raise InputError("Frozen experiment matrix contains duplicates.")
    if len(frozen.case_ids) * len(frozen.variants) * frozen.repetitions > MAX_TRIALS:
        raise InputError("Frozen experiment matrix exceeds its bound.")
    if frozen.trials != expand_trials(
        frozen.case_ids, frozen.variants, frozen.repetitions, frozen.seed
    ):
        raise InputError("Frozen experiment expansion does not match its matrix.")


def inspect_experiment(
    store: ObjectStore, reference: str
) -> tuple[FrozenExperiment | None, str | None]:
    try:
        return load_experiment(store, reference), None
    except DryheaveError as error:
        failure = str(error)
    try:
        evidence = store.read_evidence(reference)
        if evidence.manifest.kind != ObjectKind.EXPERIMENT:
            raise InputError("Expected frozen experiment evidence.")
        frozen = parse_model(canonical_json(evidence.manifest.payload), FrozenExperiment)
        _validate_matrix(frozen, evidence.manifest)
        return frozen, failure
    except DryheaveError:
        return None, failure
