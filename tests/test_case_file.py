import json
import shutil
from pathlib import Path

import pytest

from dryheave.case_file import (
    MAX_GRADER_FILES,
    AfterRunCriterion,
    AfterTheRun,
    CaseFile,
    CaseFolder,
    CaseSource,
    Criterion,
    FollowUp,
    Graders,
    Limits,
    Metric,
    Phase,
    Quote,
    SavedFilesSection,
    Start,
    User,
    Verifier,
    case_fingerprint,
    case_folder_files,
    case_root,
    follow_up_id,
    is_placeholder,
    parse_exclude_file,
    read_case_folder,
    referenced_files,
    write_case_folder,
    write_case_toml,
)
from dryheave.errors import ConflictError, InputError, LimitError, PathError
from dryheave.models import CommandSpec, EnvironmentReference

JUGGLER = Path(__file__).parent / "fixtures" / "cases" / "juggler"
REPOSITORY = "a" * 64
SESSION = "b" * 64
PATH_HASH = "c" * 64

HEAD = """title = "Fix the greeting"
voice = "ada"

[start]
starting_commit = "abc1234"
opening_prompt = "Fix the greeting."

[[phase]]
name = "fix"

  [[phase.criterion]]
  id = "greets"
"""
GREETS = """  must = true
  user_knows = "It should say Hello, Ada."
  pass_if = "greet returns Hello, Ada."
"""
VERIFIED = """  must = true
  user_knows = "It should say Hello, Ada."

  [phase.criterion.verifier]
  script = "graders/check.py"
  run = {run}
  pass_marker = "PASS"
"""
GRADERS = """
[graders]
context = "Judge from the code."
"""


def source(**changes: object) -> dict[str, object]:
    return {
        "schema_version": 3,
        "repository": REPOSITORY,
        "session": SESSION,
        "from_event": "e1",
        "to_event": "e9",
        "path_hash": PATH_HASH,
        "quotes": {},
        "written_by_hand": ["greets"],
        **changes,
    }


def folder(
    tmp_path: Path,
    text: str | bytes,
    source_value: dict[str, object] | bytes | None = None,
    files: dict[str, str] | None = None,
) -> Path:
    root = tmp_path / "case"
    root.mkdir(parents=True)
    (root / "case.toml").write_bytes(text.encode() if isinstance(text, str) else text)
    payload = source() if source_value is None else source_value
    (root / "source.json").write_bytes(
        payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    )
    for relative, content in {"graders/check.py": "print('PASS')\n", **(files or {})}.items():
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text(content)
    return root


def rejection(root: Path) -> str:
    with pytest.raises(InputError) as info:
        read_case_folder(root)
    return str(info.value)


def test_written_by_hand_in_any_order_is_read_back_sorted(tmp_path: Path) -> None:
    extra = (
        "\n  [[phase.criterion]]\n"
        '  id = "alpha"\n'
        '  user_knows = "Also greet Bob."\n'
        '  pass_if = "greet returns Hello, Bob."\n'
    )
    root = folder(tmp_path, HEAD + GREETS + extra, source(written_by_hand=["greets", "alpha"]))

    assert read_case_folder(root).source.written_by_hand == ("alpha", "greets")


def line_of(text: str, header: str) -> int:
    return [line.strip() for line in text.split("\n")].index(header) + 1


def judged(criterion_id: str, condition: str, **fields: object) -> Criterion:
    return Criterion.model_validate({"id": criterion_id, "pass_if": condition, **fields})


def verifier(script: str, run: tuple[str, ...], marker: str, **fields: object) -> Verifier:
    return Verifier.model_validate({"script": script, "run": run, "pass_marker": marker, **fields})


def minimal_case(opening_prompt: str = "Fix the greeting.") -> CaseFile:
    return CaseFile(
        title="Fix the greeting",
        voice="ada",
        start=Start(starting_commit="abc1234", opening_prompt=opening_prompt),
        phase=(
            Phase(
                name="fix",
                criterion=(judged("greets", "It says hello.", must=True, user_knows="Say hello."),),
            ),
        ),
    )


MINIMAL_SOURCE = CaseSource(
    schema_version=3,
    repository=REPOSITORY,
    session=SESSION,
    from_event="e1",
    to_event="e9",
    path_hash=PATH_HASH,
    written_by_hand=("greets",),
)

CHECK = verifier(
    "graders/check.py",
    ("python3", "-I", "-B", "{script}", "--fast"),
    "PASS",
    fail_marker="FAIL",
    timeout_seconds=60,
    pass_env=("TMPDIR", "HOME"),
    suite="unit",
)
MAXIMAL = CaseFile(
    title="Every field\nset",
    voice="ada",
    start=Start(
        starting_commit="abc1234def",
        starting_changes="changes/starting.patch",
        opening_prompt="Do the thing.\nWith two lines.\n",
        required_tools=("python3 3.13",),
        setup=(
            CommandSpec(
                argv=("python3", "-c", "print(1)"),
                cwd="app",
                timeout_seconds=30,
                max_output_bytes=2048,
                environment=(EnvironmentReference(name="HOME"),),
            ),
            CommandSpec(argv=("true",)),
        ),
    ),
    user=User(background=("Uses uv.", "Line one\nline two")),
    phase=(
        Phase(
            name="first",
            criterion=(
                judged(
                    "judged",
                    "Passes when it does.",
                    must=True,
                    user_knows="Knows it.",
                    user_volunteers=True,
                ),
                Criterion(id="verified", user_knows="Knows the check.", verifier=CHECK),
            ),
            follow_up=(
                FollowUp(prompt="/code-review --quick", if_asked="Fix all findings."),
                FollowUp(prompt="Now tidy up."),
            ),
        ),
        Phase(
            name="second",
            criterion=(
                Criterion(
                    id="verifier-only",
                    verifier=verifier("graders/run.sh", ("{script}",), "OK"),
                ),
            ),
        ),
        Phase(name="empty"),
    ),
    graders=Graders(context="Judge carefully."),
    after_the_run=AfterTheRun(
        criterion=(
            AfterRunCriterion.model_validate({"id": "style", "pass_if": "Reads cleanly."}),
            AfterRunCriterion(id="runs", verifier=CHECK),
            AfterRunCriterion(id="codebase-consistency", rubric_file="graders/consistency.md"),
        ),
        metric=(
            Metric(
                id="speed",
                measures="Measures the runtime of the suite",
                script="graders/metrics/speed.py",
                run=("python3", "{script}"),
                timeout_seconds=900,
                pass_env=("TMPDIR",),
            ),
        ),
        skip_defaults=("code-quality", "test-quality"),
    ),
    limits=Limits(agent_seconds=600, setup_seconds=300),
    saved_files=SavedFilesSection(
        exclude_file="graders/exclude.json", include_ignored=("build/report.txt",)
    ),
)
MAXIMAL_SOURCE = CaseSource(
    schema_version=3,
    repository=REPOSITORY,
    session=SESSION,
    from_event="e1",
    to_event="e9",
    path_hash=PATH_HASH,
    quotes={
        "opening_prompt": (Quote(event="e1", text="Do the thing."),),
        "judged": (Quote(event="e2", text="Knows it."), Quote(event="e3", text="Really.")),
    },
    written_by_hand=("verified", "verifier-only"),
)
MAXIMAL_FILES = (
    "changes/starting.patch",
    "graders/check.py",
    "graders/consistency.md",
    "graders/exclude.json",
    "graders/metrics/speed.py",
    "graders/run.sh",
    "solution.patch",
)


def written(tmp_path: Path, case: CaseFile, case_source: CaseSource = MINIMAL_SOURCE) -> Path:
    root = tmp_path / "cases" / "written"
    write_case_folder(root, case, case_source)
    return root


def test_golden_case_parses_with_its_phases_criteria_metric_and_limits() -> None:
    loaded = read_case_folder(JUGGLER.absolute())
    case = loaded.case

    assert [phase.name for phase in case.phase] == ["settings", "layout"]
    assert [[item.id for item in phase.criterion] for phase in case.phase] == [
        ["three-settings", "right-view", "home-path", "home-path-boundary", "builds"],
        ["rows-keep-layout", "top-aligned", "branch-moves-up", "hide-rename-icon"],
    ]
    assert [item.id for item in case.phase[0].criterion if not item.must] == ["home-path-boundary"]
    assert case.phase[0].criterion[0].user_volunteers is True
    assert case.phase[1].follow_up == (
        FollowUp(
            prompt="/code-review --quick", if_asked="Fix the Critical and Should Fix findings."
        ),
    )
    assert case.start.starting_commit == "9f57228"
    assert case.start.opening_prompt.startswith("Can you add some settings")
    assert [item.rubric_file for item in case.after_the_run.criterion] == [
        "graders/codebase-consistency.md",
        "graders/test-quality.md",
    ]
    assert case.after_the_run.metric == (
        Metric(
            id="xcode-tests-coverage",
            measures="Builds with coverage, runs JugglerTests, and reports test results and coverage of changed Swift lines",
            script="graders/metrics.py",
            run=("python3", "-I", "{script}"),
            timeout_seconds=5400,
            pass_env=("TMPDIR",),
        ),
    )
    assert case.limits == Limits(agent_seconds=3600, setup_seconds=120)
    assert case.saved_files.exclude_file == "graders/capture_exclude.json"
    assert loaded.source.written_by_hand == (
        "builds",
        "home-path",
        "home-path-boundary",
        "right-view",
        "three-settings",
    )


def test_golden_case_lists_its_grader_files() -> None:
    assert case_folder_files(read_case_folder(JUGGLER.absolute())) == (
        "graders/capture_exclude.json",
        "graders/codebase-consistency.md",
        "graders/metrics.py",
        "graders/test-quality.md",
    )


def test_golden_case_round_trips_through_the_writer(tmp_path: Path) -> None:
    golden = read_case_folder(JUGGLER.absolute())
    root = tmp_path / "juggler"
    write_case_folder(root, golden.case, golden.source)
    shutil.copytree(JUGGLER / "graders", root / "graders")

    assert read_case_folder(root)[1:] == golden[1:]


def test_writer_keeps_the_golden_layout() -> None:
    text = write_case_toml(read_case_folder(JUGGLER.absolute()).case)

    assert text.startswith(
        "# Case: Add Session Monitor row display settings (folder path, branch, ~ for home)\n#\n"
    )
    assert "[start]                              # what the agent under test starts from\n" in text
    assert "opening_prompt = '''\nCan you add some settings" in text
    assert '  id = "top-aligned"                 # nice-to-have\n' in text
    assert "  [[phase.follow_up]]                # sent once everything above is met\n" in text
    assert 'run = ["python3", "-I", "{script}"]\n' in text


def test_maximal_case_round_trips(tmp_path: Path) -> None:
    root = written(tmp_path, MAXIMAL, MAXIMAL_SOURCE)
    for relative in MAXIMAL_FILES:
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text(relative)

    loaded = read_case_folder(root)

    assert loaded == CaseFolder(root, MAXIMAL, MAXIMAL_SOURCE)
    assert case_folder_files(loaded) == MAXIMAL_FILES
    assert "# Case: Every field set\n" in write_case_toml(MAXIMAL)


AWKWARD = (
    "party 🎉 time",
    "three '''quotes''' inside\nand a newline",
    "ends with a quote\nlike this'",
    "ends with two quotes\nlike this''",
    "ends with a quote'",
    "\nleading newline",
    "windows\r\nline endings",
    "escape \x1b[31mred\x1b[0m\nhere",
    "delete \x7f char\nhere",
    "tab\tseparated\nlines",
    "line\u2028separator",
    'back\\slash and "quotes"\nhere',
    "trailing newline\n",
)


@pytest.mark.parametrize("text", AWKWARD)
def test_awkward_strings_round_trip(tmp_path: Path, text: str) -> None:
    case = CaseFile(
        title=text,
        voice="ada",
        start=Start(starting_commit="abc1234", opening_prompt=text, required_tools=(text,)),
        user=User(background=(text, text)),
        phase=(
            Phase(
                name="fix",
                criterion=(Criterion(id="greets", must=True, user_knows=text, pass_if=text),),
                follow_up=(FollowUp(prompt=text, if_asked=text),),
            ),
        ),
        graders=Graders(context=text),
    )

    assert read_case_folder(written(tmp_path, case)).case == case


def test_lone_surrogates_are_refused_by_the_writer(tmp_path: Path) -> None:
    valid = minimal_case()
    case = valid.model_copy(
        update={"start": valid.start.model_copy(update={"opening_prompt": "broken \ud800 text"})}
    )
    broken_source = MINIMAL_SOURCE.model_copy(
        update={"quotes": {"greets": (Quote.model_construct(event="e1", text="bad \udfff"),)}}
    )

    with pytest.raises(InputError, match="lone surrogate"):
        write_case_toml(case)
    with pytest.raises(InputError, match=r"source\.json: text contains a lone surrogate"):
        write_case_folder(tmp_path / "case", minimal_case(), broken_source)


def test_write_refuses_an_existing_case_folder(tmp_path: Path) -> None:
    root = written(tmp_path, minimal_case())

    with pytest.raises(ConflictError, match="already exists"):
        write_case_folder(root, minimal_case(), MINIMAL_SOURCE)
    assert sorted(path.name for path in root.parent.iterdir()) == ["written"]


def test_write_validates_the_source_against_the_case(tmp_path: Path) -> None:
    with pytest.raises(InputError, match="greets"):
        write_case_folder(
            tmp_path / "case",
            minimal_case(),
            MINIMAL_SOURCE.model_copy(update={"written_by_hand": ()}),
        )
    assert list(tmp_path.iterdir()) == []


def test_write_reports_a_folder_published_concurrently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "case"

    def racing(staged: Path, destination: Path) -> None:
        destination.mkdir()
        raise FileExistsError(destination)

    monkeypatch.setattr("dryheave.case_file.publish_directory", racing)

    with pytest.raises(ConflictError, match="already exists"):
        write_case_folder(root, minimal_case(), MINIMAL_SOURCE)
    assert sorted(path.name for path in tmp_path.iterdir()) == ["case"]


def test_follow_up_ids_count_from_one_within_the_phase() -> None:
    assert follow_up_id("layout", 1) == "layout-follow-up-1"


def _setup(table: str) -> str:
    return (
        HEAD.replace(
            'opening_prompt = "Fix the greeting."\n',
            'opening_prompt = "Fix the greeting."\n\n[[start.setup]]\n' + table + "\n",
        )
        + GREETS
    )


def _verified(run: str, **lines: str) -> str:
    body = VERIFIED.format(run=run)
    for old, new in lines.items():
        body = body.replace(old, new)
    return HEAD + body


AFTER = """
[after_the_run]
{keys}
  [[after_the_run.criterion]]
  id = "{id}"
  pass_if = "Reads well."
"""
METRIC = """
  [[after_the_run.metric]]
  id = "{id}"
  measures = "{measures}"
  script = "graders/check.py"
  run = ["python3", "{{script}}"]
"""


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            HEAD + '  must = true\n  pass_if = "It is met."\n',
            "case.toml: phase[1].criterion[1]: must criterion greets needs user_knows",
        ),
        (
            HEAD + '  user_volunteers = true\n  pass_if = "It is met."\n',
            "case.toml: phase[1].criterion[1]: criterion greets sets user_volunteers but has no user_knows",
        ),
        (
            HEAD + '  user_knows = "Knows it."\n',
            "case.toml: phase[1].criterion[1]: criterion greets needs exactly one of pass_if or verifier",
        ),
        (
            _verified('["{script}"]', **{"  must = true\n": '  must = true\n  pass_if = "Met."\n'}),
            "case.toml: phase[1].criterion[1]: criterion greets needs exactly one of pass_if or verifier",
        ),
        (
            HEAD + GREETS.replace("greet returns Hello, Ada.", "TODO: write this"),
            "case.toml: phase[1].criterion[1].pass_if: must be substantive text",
        ),
        (
            HEAD + GREETS.replace("It should say Hello, Ada.", "   "),
            "case.toml: phase[1].criterion[1].user_knows: must be substantive text",
        ),
        (
            HEAD + GREETS + AFTER.format(keys="", id="greets"),
            "case.toml: criterion id greets is used by phase[1].criterion[1] and after_the_run.criterion[1]",
        ),
        (
            HEAD + "  bogus = 1\n" + GREETS,
            "case.toml: phase[1].criterion[1].bogus: Extra inputs are not permitted",
        ),
        (
            _verified('["python3", "graders/check.py"]'),
            "case.toml: phase[1].criterion[1].verifier.run: must contain {script} exactly once",
        ),
        (
            _verified('["{script}", "{script}"]'),
            "case.toml: phase[1].criterion[1].verifier.run: must contain {script} exactly once",
        ),
        (
            _verified('["python3", "--x={script}"]'),
            "case.toml: phase[1].criterion[1].verifier.run: must contain {script} exactly once",
        ),
        (
            _verified('["python3", "-c", "{script}"]'),
            "case.toml: phase[1].criterion[1].verifier.run: only -I -B -E -s -S -u -bb may come before {script}, not -c",
        ),
        (
            _verified('[" ", "{script}"]'),
            "case.toml: phase[1].criterion[1].verifier.run: needs an executable",
        ),
        (
            _verified('["{script}"]', **{'"graders/check.py"': '"check.py"'}),
            "case.toml: phase[1].criterion[1].verifier.script: must be a file under graders/",
        ),
        (
            _verified(
                '["{script}"]', **{'"PASS"': '"PASS"\n  pass_env = ["CLAUDE_CODE_OAUTH_TOKEN"]'}
            ),
            "case.toml: phase[1].criterion[1].verifier.pass_env: cannot pass agent credentials to graders: CLAUDE_CODE_OAUTH_TOKEN",
        ),
        (
            _setup(
                'argv = ["sh", "-c", "printenv CODEX_API_KEY"]\nenvironment = [{name = "CODEX_API_KEY"}]'
            ),
            "case.toml: start.setup[1]: cannot pass agent credentials to setup: CODEX_API_KEY",
        ),
        (
            _setup('argv = ["yes"]\nmax_output_bytes = 1000000000000'),
            "case.toml: start.setup[1]: max_output_bytes must be at most 16777216",
        ),
        (
            _setup('argv = ["sleep", "9999"]\ntimeout_seconds = 86400'),
            "case.toml: start.setup[1]: timeout_seconds must be at most 3600",
        ),
        (
            _verified('["{script}"]', **{'"PASS"': '"PASS"\n  pass_env = ["HOME", "HOME"]'}),
            "case.toml: phase[1].criterion[1].verifier.pass_env: names must be unique",
        ),
        (
            _verified('["{script}"]', **{'"PASS"': '"  "'}),
            "case.toml: phase[1].criterion[1].verifier.pass_marker: must not be blank",
        ),
        (
            _verified('["{script}"]', **{"check.py": "missing.py"}),
            "case.toml: phase[1].criterion[1].verifier.script: graders/missing.py is not a file in the case folder",
        ),
        (
            HEAD.replace('title = "Fix the greeting"', "title = 1979-05-27") + GREETS,
            "case.toml: title: TOML dates and times are not allowed; quote the value",
        ),
        (
            HEAD + GREETS + "\n[limits]\nagent_seconds = inf\n",
            "case.toml: limits.agent_seconds: numbers must be finite",
        ),
        (
            HEAD + GREETS + "\n[limits]\nagent_seconds = 1.5\n",
            "case.toml: limits.agent_seconds: Input should be a valid integer",
        ),
        (HEAD + GREETS + "  id = 'again'\n", "case.toml: Cannot overwrite a value"),
        (
            HEAD + GREETS + '\n  [[phase.follow_up]]\n  prompt = "$review"\n',
            "case.toml: phase[1].follow_up[1]: prompt starts with '$'",
        ),
        (
            HEAD + GREETS + '\n  [[phase.follow_up]]\n  prompt = "!ls"\n',
            "case.toml: phase[1].follow_up[1]: prompt starts with '!'",
        ),
        (
            HEAD + GREETS + '\n  [[phase.follow_up]]\n  prompt = "/clear now"\n',
            "case.toml: phase[1].follow_up[1]: prompt uses a command with no model turn: /clear",
        ),
        (
            HEAD + GREETS + '\n[[phase]]\nname = "fix"\n',
            "case.toml: phase names must be unique: fix",
        ),
        (
            HEAD.replace('"greets"', '"opening_prompt"') + GREETS,
            "case.toml: phase[1].criterion[1]: opening_prompt is reserved and cannot be an id",
        ),
        (
            HEAD.replace(
                'opening_prompt = "', 'starting_changes = "graders/start.patch"\nopening_prompt = "'
            )
            + GREETS,
            "case.toml: start.starting_changes: must be its own file, outside graders/",
        ),
        (
            HEAD.replace(
                'opening_prompt = "', 'starting_changes = "start.patch"\nopening_prompt = "'
            )
            + GREETS,
            "case.toml: start.starting_changes: start.patch is not a file in the case folder",
        ),
        (
            HEAD.replace(
                'opening_prompt = "', 'starting_changes = "workspace/fix.patch"\nopening_prompt = "'
            )
            + GREETS,
            (
                "case.toml: start.starting_changes: must not use a name the saved files use: "
                "workspace/, git/, evidence/, final.patch, git-inventory.txt"
            ),
        ),
        (
            HEAD.replace(
                'opening_prompt = "', 'starting_changes = "final.patch"\nopening_prompt = "'
            )
            + GREETS,
            "case.toml: start.starting_changes: must not use a name the saved files use",
        ),
        (
            HEAD.replace('"abc1234"', '"ABC"') + GREETS,
            "case.toml: start.starting_commit: String should match pattern",
        ),
        (
            HEAD + GREETS + AFTER.format(keys='skip_defaults = ["style"]\n', id="late"),
            "case.toml: after_the_run: skip_defaults names default rubrics only (code-quality, codebase-consistency, test-quality), not style",
        ),
        (
            HEAD
            + GREETS
            + AFTER.format(keys='skip_defaults = ["test-quality"]\n', id="test-quality"),
            "case.toml: after_the_run: skip_defaults cannot skip a default this case replaces: test-quality",
        ),
        (
            HEAD
            + GREETS
            + AFTER.format(keys='skip_defaults = ["code-quality", "code-quality"]\n', id="x"),
            "case.toml: after_the_run: skip_defaults must be unique",
        ),
        (
            HEAD
            + GREETS
            + AFTER.format(keys="", id="late")
            + METRIC.format(id="m", measures="Measures the speed")
            + METRIC.format(id="m", measures="Measures the size"),
            "case.toml: after_the_run: metric ids must be unique",
        ),
        (
            HEAD
            + GREETS
            + AFTER.format(keys="", id="late")
            + METRIC.format(id="m", measures="Speed     "),
            "case.toml: after_the_run.metric[1]: metric m measures must say what it measures",
        ),
        (
            HEAD
            + GREETS
            + AFTER.format(keys="", id="late")
            + METRIC.format(id="m", measures="Speed"),
            "case.toml: after_the_run.metric[1]: metric m measures must say what it measures",
        ),
        (
            HEAD
            + GREETS
            + AFTER.format(keys="", id="late").replace(
                '  pass_if = "Reads well."\n', '  rubric_file = "graders/r.md"\n  pass_if = "x y"\n'
            ),
            "case.toml: after_the_run.criterion[1]: after-the-run criterion late needs exactly one of pass_if, verifier or rubric_file",
        ),
        (
            HEAD + GREETS + '\n[saved_files]\nexclude_file = "graders/exclude.json"\n',
            "case.toml: saved_files.exclude_file: graders/exclude.json is not a file in the case folder",
        ),
        (HEAD + GREETS + '\n[saved_files]\ninclude_ignored = ["../x"]\n', "include_ignored[1]"),
    ],
)
def test_invalid_case_files_are_rejected_naming_the_place(
    tmp_path: Path, text: str, expected: str
) -> None:
    assert expected in rejection(folder(tmp_path, text))


@pytest.mark.parametrize(
    ("tail", "header", "previous"),
    [
        (GRADERS + '\n[[phase.criterion]]\nid = "late"\n', "[[phase.criterion]]", "[graders]"),
        (
            GRADERS + '\n[phase.criterion.verifier]\nscript = "graders/check.py"\n',
            "[phase.criterion.verifier]",
            "[graders]",
        ),
        (
            '\n[[start.setup]]\nargv = ["true"]\n\n[[phase]]\nname = "second"\n',
            "[[phase]]",
            "[[start.setup]]",
        ),
    ],
)
def test_phase_tables_must_form_one_block(
    tmp_path: Path, tail: str, header: str, previous: str
) -> None:
    assert_split(tmp_path, HEAD + GREETS + tail, header, previous)


def test_phase_tables_must_form_one_block_with_spaced_dotted_headers(tmp_path: Path) -> None:
    text = (
        HEAD.partition("  [[phase.criterion]]")[0] + GRADERS + '\n[ phase . criterion ]\nid = "x"\n'
    )

    assert_split(tmp_path, text, "[ phase . criterion ]", "[graders]")


def assert_split(tmp_path: Path, text: str, header: str, previous: str) -> None:
    lines = [line.strip() for line in text.split("\n")]
    number = len(lines) - lines[::-1].index(header)

    assert rejection(folder(tmp_path, text)) == (
        f"case.toml: line {number}: {header} comes after {previous} on line "
        f"{line_of(text, previous)}; keep every phase table together in one block"
    )


def test_phase_headers_inside_strings_are_not_tables(tmp_path: Path) -> None:
    text = (
        HEAD
        + "  must = true\n"
        + "  user_knows = '''\n[[phase.criterion]]\nsaid 'hi'''''\n"
        + '  pass_if = """\n[graders] \\""" still open\n[[phase]]"""\n'
        + GRADERS
        + "# [[phase]] in a comment\n"
        + "\n[[start.setup]]\nargv = [\n  'a',\n  \"[\",\n]\n"
    )

    case = read_case_folder(folder(tmp_path, text)).case

    assert case.phase[0].criterion[0].user_knows == "[[phase.criterion]]\nsaid 'hi''"
    condition = '[graders] """ still open\n[[phase]]'
    assert case.phase[0].criterion[0].pass_if == condition
    assert case.start.setup == (CommandSpec(argv=("a", "[")),)


def test_byte_order_marks_and_invalid_utf8_are_rejected(tmp_path: Path) -> None:
    bom = folder(tmp_path / "bom", b"\xef\xbb\xbf" + (HEAD + GREETS).encode())
    invalid = folder(tmp_path / "invalid", (HEAD + GREETS).encode() + b"# \xff\n")
    source_bom = folder(
        tmp_path / "source", HEAD + GREETS, b"\xef\xbb\xbf" + json.dumps(source()).encode()
    )

    assert rejection(bom) == "case.toml: remove the UTF-8 byte order mark at the start of the file"
    assert rejection(invalid).startswith("case.toml: not valid UTF-8 at byte")
    assert rejection(source_bom).startswith("source.json: remove the UTF-8 byte order mark")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (
            source(written_by_hand=[]),
            "source.json: greets (case.toml phase[1].criterion[1]) is in neither quotes nor written_by_hand",
        ),
        (
            source(quotes={"stray": [{"event": "e1", "text": "Hi."}]}),
            "source.json: quotes.stray: not a phase criterion id or opening_prompt",
        ),
        (
            source(written_by_hand=["greets", "stray"]),
            "source.json: written_by_hand: stray is not a phase criterion id",
        ),
        (
            source(written_by_hand=["greets", "greets"]),
            "source.json: written_by_hand: ids must be unique",
        ),
        (source(quotes={"greets": []}), "source.json: quotes need at least one quote: greets"),
        (
            source(quotes={"greets": [{"event": "e1", "text": " "}]}),
            "source.json: quotes.greets[1].text: must not be blank",
        ),
        (source(schema_version=2), "source.json: schema_version: Input should be 3"),
        (source(extra=True), "source.json: extra: Extra inputs are not permitted"),
        (
            b'{"schema_version": 3, "schema_version": 3}',
            "source.json: JSON contains duplicate object keys.",
        ),
        (b"[]", "source.json: Expected a JSON object."),
    ],
)
def test_invalid_sources_are_rejected_naming_the_place(
    tmp_path: Path, value: dict[str, object] | bytes, expected: str
) -> None:
    assert expected in rejection(folder(tmp_path, HEAD + GREETS, value))


def test_quoted_criteria_need_no_hand_written_entry(tmp_path: Path) -> None:
    value = source(quotes={"greets": [{"event": "e1", "text": "Say hello."}]}, written_by_hand=[])

    assert read_case_folder(folder(tmp_path, HEAD + GREETS, value)).source.quotes["greets"] == (
        Quote(event="e1", text="Say hello."),
    )


def test_a_symlinked_case_file_is_refused(tmp_path: Path) -> None:
    root = folder(tmp_path, HEAD + GREETS)
    (tmp_path / "elsewhere.toml").write_text(HEAD + GREETS)
    (root / "case.toml").unlink()
    (root / "case.toml").symlink_to(tmp_path / "elsewhere.toml")

    with pytest.raises(PathError, match=r"Refusing a symlink: .*case/case\.toml"):
        read_case_folder(root)


def test_a_symlinked_graders_folder_is_refused(tmp_path: Path) -> None:
    root = folder(tmp_path, HEAD + GREETS)
    shutil.move(root / "graders", tmp_path / "real-graders")
    (root / "graders").symlink_to(tmp_path / "real-graders")

    with pytest.raises(PathError, match=r"without symlinks: .*case/graders"):
        read_case_folder(root)


def test_a_symlinked_grader_file_is_refused(tmp_path: Path) -> None:
    root = folder(tmp_path, HEAD + GREETS)
    (root / "graders" / "link.md").symlink_to(root / "graders" / "check.py")

    with pytest.raises(
        PathError, match=r"Expected a regular file or directory: .*graders/link\.md"
    ):
        read_case_folder(root)


def test_a_solution_patch_must_be_a_regular_file(tmp_path: Path) -> None:
    root = folder(tmp_path, HEAD + GREETS)
    (root / "solution.patch").mkdir()

    with pytest.raises(PathError, match=r"Expected a regular file: .*solution\.patch"):
        read_case_folder(root)


@pytest.mark.parametrize(
    ("text", "placeholder"),
    [
        ("TODO: write this", True),
        ("todo", True),
        ("TODO - later", True),
        ("Placeholder", True),
        ("placeholder: describe the check", True),
        ("Fill in", True),
        ("fill in - later", True),
        ("  ", True),
        ("TODO comments left in the diff are all resolved", False),
        ("Todos are persisted across restarts", False),
        ("Placeholders in the template are replaced", False),
        ("Todo-list items persist across reloads", False),
        ("Placeholder text shows in the empty search box", False),
        ("Fill in the missing French translations", False),
        ("todo-", True),
        ("TODO- later", True),
    ],
)
def test_one_placeholder_rule_covers_criteria_and_rubrics(text: str, placeholder: bool) -> None:
    assert is_placeholder(text) is placeholder


def test_phase_and_after_run_criteria_accept_the_same_todo_wording() -> None:
    wording = "TODO comments left in the diff are all resolved"
    phase = Criterion(id="todos", must=True, user_knows="No TODOs remain.", pass_if=wording)
    after = AfterRunCriterion(id="todos", pass_if=wording)
    assert (phase.pass_if, after.pass_if) == (wording, wording)


def test_grader_file_names_must_be_portable(tmp_path: Path) -> None:
    root = folder(tmp_path, HEAD + GREETS, files={"graders/a:b.md": "x"})

    with pytest.raises(
        PathError, match=r"Unsupported file name in the case folder: 'graders/a:b\.md'"
    ):
        read_case_folder(root)


def test_grader_files_are_bounded(tmp_path: Path) -> None:
    files = {f"graders/file-{index}.md": "x" for index in range(MAX_GRADER_FILES + 1)}
    root = folder(tmp_path, HEAD + GREETS, files=files)

    with pytest.raises(LimitError, match=f"more than {MAX_GRADER_FILES} files or folders"):
        read_case_folder(root)


def test_grader_folders_are_bounded(tmp_path: Path) -> None:
    root = folder(tmp_path, HEAD + GREETS)
    for index in range(MAX_GRADER_FILES + 1):
        (root / "graders" / f"folder-{index}").mkdir()

    with pytest.raises(LimitError, match=f"more than {MAX_GRADER_FILES} files or folders"):
        read_case_folder(root)


def test_a_ds_store_in_graders_is_not_part_of_the_case(tmp_path: Path) -> None:
    loaded = read_case_folder(folder(tmp_path, HEAD + GREETS))
    before = (case_folder_files(loaded), case_fingerprint(loaded))

    (loaded.root / "graders" / ".DS_Store").write_bytes(b"finder")

    assert (case_folder_files(loaded), case_fingerprint(loaded)) == before


def test_toml_nested_too_deeply_is_an_input_error(tmp_path: Path) -> None:
    depth = 3000
    root = folder(tmp_path, HEAD + GREETS + f"x = {'[' * depth}{']' * depth}\n")

    assert rejection(root) == "case.toml: nested too deeply"


def test_a_missing_case_file_is_named(tmp_path: Path) -> None:
    root = folder(tmp_path, HEAD + GREETS)
    (root / "source.json").unlink()

    assert rejection(root) == f"Missing case file: {root / 'source.json'}"


def test_a_case_without_graders_lists_only_its_patches(tmp_path: Path) -> None:
    text = HEAD.replace(
        'opening_prompt = "', 'starting_changes = "start.patch"\nopening_prompt = "'
    )
    root = folder(tmp_path, text + GREETS, files={"start.patch": "diff", "solution.patch": "diff"})
    shutil.rmtree(root / "graders")

    assert case_folder_files(read_case_folder(root)) == ("solution.patch", "start.patch")


def test_fingerprint_changes_when_a_graders_file_changes(tmp_path: Path) -> None:
    loaded = read_case_folder(folder(tmp_path, HEAD + GREETS))
    before = case_fingerprint(loaded)

    (loaded.root / "graders" / "check.py").write_text("print('FAIL')\n")

    assert case_fingerprint(loaded) != before
    assert case_fingerprint(read_case_folder(loaded.root)) == case_fingerprint(loaded)


def test_fingerprint_covers_the_source(tmp_path: Path) -> None:
    loaded = read_case_folder(folder(tmp_path, HEAD + GREETS))
    changed = loaded._replace(source=loaded.source.model_copy(update={"to_event": "e10"}))

    assert case_fingerprint(changed) != case_fingerprint(loaded)


def test_exclude_files_are_bounded_lists_of_relative_paths() -> None:
    name = "graders/exclude.json"
    assert parse_exclude_file(name, b'["build/out.log", "notes"]') == ("build/out.log", "notes")
    refusals = [
        (b'{"paths": []}', "graders/exclude.json: Input should be a valid"),
        (b'["/etc/passwd"]', r"graders/exclude.json: \[1\]"),
        (b'["a/../../b"]', r"graders/exclude.json: \[1\]"),
        (b"[1]", r"graders/exclude.json: \[1\]"),
        (json.dumps(["f"] * 20001).encode(), "at most 20000"),
        (b"\xff", "graders/exclude.json"),
    ]
    for content, message in refusals:
        with pytest.raises(InputError, match=message):
            parse_exclude_file(name, content)


def test_golden_case_references_its_grader_files(tmp_path: Path) -> None:
    case = read_case_folder(JUGGLER).case
    assert referenced_files(case) == (
        "graders/capture_exclude.json",
        "graders/codebase-consistency.md",
        "graders/metrics.py",
        "graders/test-quality.md",
    )
    assert case_root(tmp_path / "case.toml") == tmp_path
    assert case_root(tmp_path / "case") == tmp_path / "case"


def test_patches_may_exceed_the_grader_file_limit_but_grader_files_may_not(tmp_path: Path) -> None:
    text = HEAD.replace(
        'opening_prompt = "', 'starting_changes = "start.patch"\nopening_prompt = "'
    )
    big = "x" * (5 * 1024 * 1024)
    root = folder(tmp_path, text + GREETS, files={"start.patch": big, "solution.patch": big})
    loaded = read_case_folder(root)

    assert len(case_fingerprint(loaded)) == 64

    (root / "graders/big.md").write_text(big)
    with pytest.raises(LimitError, match="exceeds the 4194304-byte limit"):
        case_fingerprint(read_case_folder(root))
