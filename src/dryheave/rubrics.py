from pydantic import JsonValue

from dryheave.case_file import DEFAULT_RUBRIC_IDS, CaseFile
from dryheave.cases import GradedCriterion, LoadedCase, Rubric, after_run_checks, phase_criteria
from dryheave.serialization import canonical_json, digest

DEFAULT_RUBRIC_SET = "default-v1"

_DEFAULT_TEXTS = {
    "code-quality": (
        "Judge the quality of the code the agent wrote or changed, independent of whether the "
        "task is complete. Pass when the changed code is correct for the cases it handles, uses "
        "the language's and libraries' idioms rather than fighting them, is clear to read "
        "(meaningful names, small focused units, no needless indirection), handles errors and "
        "edge inputs deliberately instead of ignoring or swallowing them, and leaves no dead "
        "code, debugging leftovers, commented-out blocks or speculative abstractions. Fail when "
        "any of these is clearly violated in a way a careful reviewer would ask to fix before "
        "merging. Score 0 to 1 by how close the change is to code a careful reviewer would "
        "approve without changes."
    ),
    "codebase-consistency": (
        "Judge whether the change fits the existing project rather than how it would look in a "
        "fresh codebase. Pass when new code follows the patterns already used nearby: naming, "
        "file and module structure, how settings, configuration and persistence are declared "
        "and read, how state and dependencies are passed, error and logging style, and the "
        "project's documentation and comment conventions; and when the change avoids unrelated "
        "churn such as reformatting, renaming or restructuring code the task did not need. Fail "
        "when the change introduces a parallel mechanism where an established one exists, "
        "ignores a clear project convention, or rewrites unrelated code. Score 0 to 1 by how "
        "indistinguishable the change is from code the project's maintainers would write."
    ),
    "test-quality": (
        "Judge the tests that accompany the change. Pass when new or changed logic that can "
        "reasonably be tested is covered by added or updated tests, the tests assert meaningful "
        "observable behaviour rather than restating the implementation or only checking that "
        "code runs, they cover the important edge and failure cases, and they follow the "
        "project's existing test layout, naming, fixtures and frameworks. Fail when testable "
        "new logic has no tests, when tests are trivially weak or would pass for a wrong "
        "implementation, or when they ignore the project's test conventions. When the change "
        "contains no logic a test could reasonably exercise, pass and say so. Score 0 to 1 by "
        "how much confidence the tests give that the change works and stays working."
    ),
}


def default_rubrics() -> tuple[Rubric, ...]:
    return tuple(
        Rubric(criterion_id=name, rubric=_DEFAULT_TEXTS[name]) for name in DEFAULT_RUBRIC_IDS
    )


def _skipped(case: LoadedCase) -> set[str]:
    return {
        *(item.criterion_id for item in case.rubrics),
        *(item.id for item in case.frozen.case.after_the_run.criterion),
        *case.frozen.case.after_the_run.skip_defaults,
    }


def graded_criteria(case: LoadedCase, *, judged: bool) -> tuple[Rubric, ...]:
    if not judged:
        return case.rubrics
    skipped = _skipped(case)
    return (
        *case.rubrics,
        *(item for item in default_rubrics() if item.criterion_id not in skipped),
    )


def uses_default_rubrics(case: LoadedCase) -> bool:
    skipped = _skipped(case)
    return any(name not in skipped for name in DEFAULT_RUBRIC_IDS)


def effective_rubrics(case: LoadedCase) -> tuple[Rubric, ...]:
    return graded_criteria(case, judged=True)


def grading_identity(case: LoadedCase, *, judged: bool) -> str:
    content = case.frozen.case
    payload: dict[str, JsonValue] = {
        "criteria": [
            {
                "phase": item.phase,
                **item.criterion.model_dump(
                    mode="json", include={"id", "must", "pass_if", "verifier"}
                ),
            }
            for item in (*phase_criteria(content), *verifier_after_run(content))
        ],
        "rubrics": [item.model_dump(mode="json") for item in graded_criteria(case, judged=judged)],
    }
    if content.graders.context is not None:
        payload["context"] = content.graders.context
    if content.after_the_run.metric:
        payload["metrics"] = [item.model_dump(mode="json") for item in content.after_the_run.metric]
    return digest(canonical_json(payload))


def verifier_after_run(content: CaseFile) -> tuple[GradedCriterion, ...]:
    return tuple(item for item in after_run_checks(content) if item.criterion.verifier is not None)
