import pytest

from conftest import replace_criteria, with_section
from dryheave.case_file import Metric
from dryheave.cases import Rubric, load_case
from dryheave.rubrics import (
    DEFAULT_RUBRIC_SET,
    default_rubrics,
    effective_rubrics,
    graded_criteria,
    grading_identity,
    uses_default_rubrics,
)


def test_default_rubrics_are_versioned():
    assert DEFAULT_RUBRIC_SET == "default-v1"
    assert [item.criterion_id for item in default_rubrics()] == [
        "code-quality",
        "codebase-consistency",
        "test-quality",
    ]


def changed(case, *, rubrics=None, **sections):
    content = case.frozen.case
    for name, changes in sections.items():
        content = with_section(content, name, **changes)
    return case._replace(
        frozen=case.frozen.model_copy(update={"case": content}),
        rubrics=case.rubrics if rubrics is None else rubrics,
    )


@pytest.mark.integration
def test_defaults_apply_only_with_a_judge(store, graded_benchmark):
    case = load_case(store, graded_benchmark.cases[0])
    quality = Rubric(criterion_id="quality", rubric="The greeting keeps its public interface.")
    case = changed(case, rubrics=(quality,))
    assert graded_criteria(case, judged=False) == (quality,)
    assert [item.criterion_id for item in graded_criteria(case, judged=True)] == [
        "quality",
        "code-quality",
        "codebase-consistency",
        "test-quality",
    ]


@pytest.mark.integration
def test_case_override_and_skip_defaults_shape_effective_rubrics(store, graded_benchmark):
    case = load_case(store, graded_benchmark.cases[0])
    override = Rubric(
        criterion_id="test-quality",
        rubric="Tests must cover the empty-name greeting edge case.",
    )
    overridden = changed(
        case,
        rubrics=(override,),
        after_the_run={"skip_defaults": ("codebase-consistency",)},
    )
    assert effective_rubrics(overridden) == (override, default_rubrics()[0])


@pytest.mark.integration
def test_uses_default_rubrics_is_false_once_every_default_is_overridden_or_skipped(
    store, graded_benchmark
):
    case = load_case(store, graded_benchmark.cases[0])
    assert uses_default_rubrics(case)
    override = Rubric(
        criterion_id="test-quality",
        rubric="Tests must cover the empty-name greeting edge case.",
    )
    all_covered = changed(
        case,
        rubrics=(override,),
        after_the_run={"skip_defaults": ("code-quality", "codebase-consistency")},
    )
    assert not uses_default_rubrics(all_covered)
    one_default_left = changed(
        all_covered, after_the_run={"skip_defaults": ("codebase-consistency",)}
    )
    assert uses_default_rubrics(one_default_left)


@pytest.mark.integration
def test_grading_identity_covers_graded_criteria_context_defaults_and_metrics(
    store, graded_benchmark
):
    case = load_case(store, graded_benchmark.cases[0])
    punctuation = case.frozen.case.phase[0].criterion[0]

    def with_criterion(criterion):
        return case._replace(
            frozen=case.frozen.model_copy(
                update={"case": replace_criteria(case.frozen.case, "fix", criterion)}
            )
        )

    reworded = with_criterion(punctuation.model_copy(update={"user_knows": "Add a comma."}))
    rechecked = with_criterion(
        punctuation.model_copy(
            update={"verifier": punctuation.verifier.model_copy(update={"pass_marker": "GREETED"})}
        )
    )

    def measured(run: tuple[str, ...]):
        metric = Metric(
            id="tests",
            measures="Count the tests in the final workspace.",
            script="graders/metrics.sh",
            run=run,
        )
        return changed(case, after_the_run={"metric": (metric,)})

    assert grading_identity(reworded, judged=False) == grading_identity(case, judged=False)
    identities = {
        grading_identity(item, judged=judged)
        for item, judged in (
            (case, False),
            (case, True),
            (rechecked, False),
            (changed(case, graders={"context": "The greeting is shown in a banner."}), False),
            (measured(("/bin/sh", "{script}")), False),
            (measured(("/bin/sh", "{script}", "--coverage")), False),
        )
    }
    assert len(identities) == 6
