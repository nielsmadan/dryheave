import re
from collections.abc import Iterable
from pathlib import Path

import pytest

RETIRED = "simu" + "lator"
ROOT = Path(__file__).resolve().parents[1]
HISTORICAL = (
    ROOT / "docs" / "plans",
    ROOT / "docs" / "decisions",
    ROOT / "docs" / "tests",
)

OLD_TERMS: dict[str, tuple[str, str]] = {
    "persona": (r"personas?", "PersonaRecord"),
    "stand-in": (r"stand[ _-]?ins?", "--stand-in-replies"),
    "controller": (r"controllers?", "ControllerRecipe"),
    "fact": (r"facts?", "fact_id"),
    "workflow": (r"workflows?", "RunOptions.workflow"),
    "workflow step": (r"prompt[ _]steps?|step[ _]ids?", "step_id"),
    "inspection": (r"inspections?|inspectors?", "--max-inspections"),
    "saved files": (
        (
            r"workspace[ _]captures?|captured[ _]files?|capture[ _]models|final[ _]captures?"
            r"|capture[ _]polic(?:y|ies)"
        ),
        "CapturePolicy",
    ),
    "audit": (r"audit\w*", "AuditReport"),
    "assess": (r"assess\w*", "assessment_id"),
    "eligible": (r"eligib\w+|unscorable", "unscorable"),
    "exclusion reasons": (r"exclusion[ _]reasons?", "exclusion_reasons"),
    "independence": (r"independence", "independence"),
    "uncovered": (r"uncovered", "uncovered"),
    "pilot": (r"pilots?", "check_pilot_matches"),
    "floor": (r"floors?", "pilot floor"),
    "experiment": (r"experiments?", "experiment_id"),
    "matrix": (r"matri(?:x|ces)", "bench matrix"),
    "calibration": (r"calibrat\w*|uncalibrated", "verifier_uncalibrated"),
    "calibration status": (r"demonstrated|ineffective", "demonstrated"),
    "reference patch": (
        (
            r"reference[ _.-]patch(?:es|_file)?|unmet[ _]on[ _]reference|met[ _]on[ _]baseline"
            r"|reference[ _]side"
        ),
        "reference.patch",
    ),
    "starting-commit baseline": (
        (
            r"baseline[ _-](?:commit|parent|dir|rationale|unknown|changed|changes|snapshot|tree)s?"
            r"|(?:session|recorded)[ _]baseline|sessions[ _]with[ _]baseline|metrics[ _]baseline"
        ),
        "baseline_commit",
    ),
    "budget-from": (r"budget[_-]from(?![_-]baseline)", "--budget-from"),
    "mining": (r"mining|mined|mine", "mining"),
    "authoring": (r"authoring|\.dryheave/rt|store/checks", "authoring"),
    "selection": (
        r"selection[ _]ids?|selection[ _]triage|log[ _]selection|--selection",
        "--selection",
    ),
    "problem request": (r"problem[ _-](?:requests?|records?|gaps?)", "ProblemRequest"),
    "role runtime folder": (r"role-runtime", "role-runtime"),
    "review command": (r"dryheave review", "dryheave review"),
    "bench module": (r"bench\.py", "bench.py"),
    "recovery driver": (r"recovery[ _-]driver", "recovery-driver"),
    "nudge": (r"fix[ _]requests?|fix[ _]rounds?|corrections|raise[ _]events?", "fix_rounds"),
    "credit": (r"elicited|corrected", "elicited"),
    "disclosure": (r"proactive", "proactive"),
    "subject": (r"subjects?", "subject_seconds"),
    "case file fields": (
        r"disabled[ _]rubrics|expected[ _](?:failure[ _])?stdout|suite[ _]id|initial[ _]prompt",
        "expected_failure_stdout",
    ),
}

FRAGMENT_EXCEPTIONS: dict[str, str] = {
    "browser abort API": r"AbortController",
    "floor division and rounding helpers": r"\b[Mm]ath\.floor",
    "recipe comparison label `workflow` (profiles, bench variants)": (
        r"workflow-semantics|Workflow is a frozen comparison label|recipe\.workflow"
        r"|variant\.workflow"
    ),
    "Claude Code's own dialog text": r"[Rr]un a dynamic workflow\\?\?",
    "decision record file names": r"decisions/0\d{3}-[a-z0-9-]+\.md",
}

PATH_EXCEPTIONS: tuple[tuple[str, str, str], ...] = (
    (
        "recipe comparison label `workflow` named as a field or key",
        (
            r"^src/dryheave/(profile_models|profiles|bench_models|benches)\.py$"
            r"|^src/dryheave/resources/examples/(offline_demo\.py|real-bench\.md)$"
            r"|^docs/tech/(profiles|runner)\.md$"
        ),
        r"\"workflow\"|workflow: (?:str|Text)\b|`workflow`",
    ),
    (
        "git commit subject lines",
        r"^src/dryheave/(commits|workspace_git)\.py$|^docs/(tech/cases|user/logs-to-cases)\.md$",
        r"[Ss]ubjects?|SUBJECT_PREFIX",
    ),
    (
        "workspace folders of older releases, named so they can be refused",
        r"^src/dryheave/workspaces\.py$",
        r"\"authoring\": \"\.dryheave/authoring\"|\"\.dryheave/rt\"",
    ),
)

COMPILED = {
    name: re.compile(rf"(?<![a-z0-9])(?:{pattern})(?![a-z0-9])")
    for name, (pattern, _sample) in OLD_TERMS.items()
}
FRAGMENTS = [re.compile(pattern) for pattern in FRAGMENT_EXCEPTIONS.values()]
PATHED = [(re.compile(path), re.compile(fragment)) for _reason, path, fragment in PATH_EXCEPTIONS]


def _words(text: str) -> str:
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", text)
    text = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", "_", text)
    return text.lower()


def _line_terms(line: str, relative: str) -> list[str]:
    for fragment in FRAGMENTS:
        line = fragment.sub(" ", line)
    for path, fragment in PATHED:
        if path.search(relative):
            line = fragment.sub(" ", line)
    words = _words(line)
    return [name for name, compiled in COMPILED.items() if compiled.search(words)]


def _scanned(root: Path) -> list[Path]:
    documents = [
        path
        for path in (root / "docs").rglob("*")
        if not any(
            path.is_relative_to(root / folder)
            for folder in ("docs/plans", "docs/decisions", "docs/tests")
        )
    ]
    top = [root / "README.md", root / "AGENTS.md"]
    return sorted(
        path
        for path in [*(root / "src").rglob("*"), *top, *documents]
        if path.is_file() and "__pycache__" not in path.parts
    )


def naming_hits(root: Path) -> list[str]:
    hits: list[str] = []
    for path in _scanned(root):
        relative = path.relative_to(root).as_posix()
        hits.extend(
            f"{relative}: file name uses {name}" for name in _line_terms(relative, relative)
        )
        for number, line in enumerate(
            path.read_text(encoding="utf-8", errors="ignore").splitlines(), 1
        ):
            hits.extend(
                f"{relative}:{number}: {name}: {line.strip()[:100]}"
                for name in _line_terms(line, relative)
            )
    return hits


def _retired_hits(paths: Iterable[Path]) -> list[str]:
    return [
        str(path.relative_to(ROOT))
        for path in sorted(paths)
        if path.is_file()
        and "__pycache__" not in path.parts
        and (
            RETIRED in path.name.lower()
            or RETIRED in path.read_text(encoding="utf-8", errors="ignore").lower()
        )
    ]


def test_source_never_uses_the_retired_name():
    assert _retired_hits((ROOT / "src").rglob("*")) == []


def test_docs_and_readme_never_use_the_retired_name_outside_plans_and_decisions():
    documents = [
        path
        for path in (ROOT / "docs").rglob("*.md")
        if not any(path.is_relative_to(folder) for folder in HISTORICAL)
    ]
    assert _retired_hits([ROOT / "README.md", *documents]) == []


def test_source_docs_skills_viewer_and_examples_use_no_old_names():
    assert naming_hits(ROOT) == []


@pytest.mark.parametrize("name", sorted(OLD_TERMS))
def test_every_old_term_is_caught_in_code_and_prose(name, tmp_path):
    sample = OLD_TERMS[name][1]
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "module.py").write_text(f"value = 1\nuse({sample!r})\n")
    (tmp_path / "README.md").write_text(f"Prose mentioning {sample} here.\n")
    hits = naming_hits(tmp_path)
    assert any(hit.startswith("src/module.py:2:") and f": {name}:" in hit for hit in hits)
    assert any(hit.startswith("README.md:1:") and f": {name}:" in hit for hit in hits)


def test_a_planted_old_term_in_a_temp_tree_is_caught_by_line_and_file_name(tmp_path):
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    (tmp_path / "docs" / "tech").mkdir(parents=True)
    (tmp_path / "src" / "pkg" / "fact_metrics.py").write_text("class FactAccount:\n    pass\n")
    (tmp_path / "docs" / "tech" / "notes.md").write_text(
        "Clean line.\nThe stand-in persona asks.\n"
    )
    hits = naming_hits(tmp_path)
    assert "src/pkg/fact_metrics.py: file name uses fact" in hits
    assert "src/pkg/fact_metrics.py:1: fact: class FactAccount:" in hits
    assert "docs/tech/notes.md:2: stand-in: The stand-in persona asks." in hits
    assert "docs/tech/notes.md:2: persona: The stand-in persona asks." in hits
    assert not any(hit.startswith("docs/tech/notes.md:1:") for hit in hits)


def test_decisions_tests_and_plans_are_exempt_and_new_names_pass(tmp_path):
    for folder in ("decisions", "tests", "plans"):
        (tmp_path / "docs" / folder).mkdir(parents=True)
        (tmp_path / "docs" / folder / "old.md").write_text("The persona raised a fact.\n")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "ok.py").write_text(
        "criterion_id = 1\nnudge_rounds = 2\nsimulated_user = 3\nright_first_time = 4\n"
    )
    assert naming_hits(tmp_path) == []


@pytest.mark.parametrize(
    ("relative", "line"),
    [
        ("src/viewer.js", "const inFlight = new AbortController();"),
        ("src/viewer.js", "const minutes = Math.floor(total / 60);"),
        ("src/dryheave/profile_models.py", "    workflow: Text | None = None"),
        ("src/dryheave/runner_models.py", "    workflow: str"),
        ("src/dryheave/runner.py", 'options["workflow"] = True'),
        ("README.md", "Turn `workflow` mode off with a flag."),
        ("src/commits.py", "    subject: str"),
        ("src/dryheave/commits.py", "    subject: str"),
        ("src/dryheave/workspaces.py", '    "authoring": ".dryheave/authoring",'),
        ("docs/overview.md", "[0004](decisions/0004-feedback-only-inspection.md)"),
    ],
)
def test_named_exceptions_are_narrow(relative, line):
    caught = {
        "src/commits.py",
        "src/dryheave/runner_models.py",
        "src/dryheave/runner.py",
        "README.md",
    }
    assert (_line_terms(line, relative) == []) is (relative not in caught)


@pytest.mark.parametrize(
    ("relative", "content", "expected"),
    [
        ("src/dryheave/viewer.mjs", "const factsCard = 1;\n", "fact"),
        ("src/dryheave/data.json", '{"fact_id": "a"}\n', "fact"),
    ],
)
def test_a_planted_old_term_is_caught_in_non_python_source_files(
    tmp_path, relative, content, expected
):
    target = tmp_path / relative
    target.parent.mkdir(parents=True)
    target.write_text(content)
    assert [hit.split(": ")[1] for hit in naming_hits(tmp_path)] == [expected]


def test_exceptions_do_not_hide_neighbouring_old_terms(tmp_path):
    (tmp_path / "src" / "dryheave").mkdir(parents=True)
    (tmp_path / "src" / "dryheave" / "commits.py").write_text("subject = 1  # persona\n")
    (tmp_path / "src" / "dryheave" / "workspaces.py").write_text(
        '"rt": ".dryheave/rt", "x": ".dryheave/authoring"\n'
    )
    assert naming_hits(tmp_path) == [
        "src/dryheave/commits.py:1: persona: subject = 1  # persona",
        'src/dryheave/workspaces.py:1: authoring: "rt": ".dryheave/rt", "x": ".dryheave/authoring"',
    ]
