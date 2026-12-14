import json
import shutil
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from conftest import fake_judge, put_changed, replace_criteria, write_case
from dryheave.case_file import Criterion, Phase, Start
from dryheave.cases import (
    FrozenCase,
    _start_problems,
    check_case_folder,
    draft_case,
    load_frozen_case,
    write_draft,
)
from dryheave.errors import InputError, LimitError, PathError
from dryheave.logs.base import Session
from dryheave.logs.service import import_session
from dryheave.models import AgentKind, ObjectKind
from dryheave.red_green import freeze_case, run_red_green
from dryheave.repositories import capture_repository, load_repository, materialize_repository
from dryheave.role_calls import user_context
from dryheave.storage import ObjectStore
from dryheave.voices import Voice, agent_safe_voice, freeze_voice

FIXTURES = Path(__file__).parent / "fixtures"
CHECK = (
    'from greet import greet\nassert greet("Ada") == "Hello, Ada"\n'
    'print("GREETING_CHECK_EXECUTED")\n'
)
VOICE = Voice(
    name="precise-user",
    instructions="Ask for the details needed to implement the greeting.",
    disclosure_policy="Reveal only the supplied allowed criteria.",
    unknown_answer_policy="Say when the user does not know the answer.",
    reviewed_agent_safe=True,
    safety_review="Hand-written test voice.",
)


def punctuation_phase(**criterion) -> Phase:
    return Phase.model_validate_json(
        json.dumps(
            {
                "name": "fix",
                "criterion": [
                    {
                        "id": "punctuation",
                        "must": True,
                        "user_knows": "Use a comma after Hello.",
                        "verifier": {
                            "script": "graders/check.py",
                            "run": [sys.executable, "{script}"],
                            "pass_marker": "GREETING_CHECK_EXECUTED",
                        },
                    }
                    | criterion
                ],
            }
        )
    )


def freeze(store: ObjectStore, folder: Path, voices, judge=None) -> str:
    run_red_green(store, folder, voices, judge=judge, inherited={})
    return freeze_case(store, folder, voices, name=folder.name)


def curated(
    store: ObjectStore, historical_repo, tmp_path: Path, *, case=None, source=None, files=None
):
    source_repo, starting, _, _ = historical_repo
    session_id = import_session(store, FIXTURES / "codex-recorded.jsonl", AgentKind.CODEX)
    repo_id = capture_repository(store, source_repo, starting)
    voice = freeze_voice(store, VOICE, replace_alias=False)
    draft = draft_case(store, session_id, repository_id=repo_id, voice=voice)
    folder = write_case(
        tmp_path / "cases" / "greeting",
        draft.case.model_copy(update={"phase": (punctuation_phase(),), **(case or {})}),
        draft.source.model_copy(update={"written_by_hand": ("punctuation",), **(source or {})}),
        {"graders/check.py": CHECK} | (files or {}),
    )
    return folder, draft


@pytest.mark.integration
def test_draft_and_freeze_round_trip_into_a_self_contained_case(
    store: ObjectStore, historical_repo, tmp_path: Path
) -> None:
    folder, draft = curated(store, historical_repo, tmp_path)
    identifier = freeze(store, folder, {})
    case = load_frozen_case(store, identifier)
    assert case.case == draft.case.model_copy(update={"phase": (punctuation_phase(),)})
    assert case.source.quotes == draft.source.quotes
    assert case.files == ("graders/check.py",)
    assert case.red_green_id == store.resolve("red-green/greeting")
    repository, voice, checked = case.source.repository, case.voice_id, case.red_green_id
    assert store.get(identifier).references == tuple(sorted((repository, voice, checked)))
    other = ObjectStore(tmp_path / "portable-store")
    for item in (identifier, repository, voice, checked):
        target = other.object_path(item)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(store.object_path(item), target)
    assert other.verify(identifier).kind == ObjectKind.CASE
    assert load_frozen_case(other, identifier) == case
    materialize_repository(other, repository, tmp_path / "replayed")
    assert (tmp_path / "replayed/greet.py").read_text().startswith("def greet")
    (folder / "graders/check.py").write_text("changed later")
    assert other.read_blob(identifier, "graders/check.py") == CHECK.encode()
    assert freeze(store, folder, {}) != identifier


@pytest.mark.integration
def test_a_fresh_draft_is_a_folder_freeze_refuses_until_curated(
    store: ObjectStore, historical_repo, tmp_path: Path
) -> None:
    source_repo, starting, _, _ = historical_repo
    session_id = import_session(store, FIXTURES / "codex-recorded.jsonl", AgentKind.CODEX)
    repo_id = capture_repository(store, source_repo, starting)
    patched = capture_repository(
        store,
        source_repo,
        starting,
        initial_patch=b"diff --git a/new.txt b/new.txt\nnew file mode 100644\n"
        b"--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1 @@\n+started\n",
    )
    draft = draft_case(store, session_id, repository_id=patched, voice="nobody")
    session = store.load(session_id, Session)
    user = next(event for event in session.events if event.kind == "user")
    assert draft.case.start.opening_prompt == user.text
    assert draft.case.start.starting_commit == starting
    assert draft.case.start.starting_changes == "starting_changes.patch"
    assert draft.source.quotes["opening_prompt"][0].event == user.event_id
    assert draft.source.to_event == session.events[-1].event_id
    folder = tmp_path / "draft"
    write_draft(folder, draft)
    assert (folder / "starting_changes.patch").read_bytes() == draft.starting_changes
    with pytest.raises(InputError, match=r"add at least one \[\[phase\]\]"):
        freeze(store, folder, {})
    with pytest.raises(InputError, match="at or after"):
        draft_case(store, session_id, repository_id=repo_id, voice="v", end="missing")


COMMIT = "abcdef0" + "1" * 33


@pytest.mark.parametrize(
    ("start", "patch", "files", "message"),
    [
        (
            {"starting_commit": "1234567"},
            None,
            {},
            f"start.starting_commit 1234567 is not the snapshot's commit {COMMIT}",
        ),
        (
            {"starting_changes": "start.patch"},
            None,
            {"start.patch": b"diff"},
            "start.starting_changes is set but the snapshot has no starting changes",
        ),
        ({}, b"diff", {}, "start.starting_changes is missing; the snapshot starts from"),
        (
            {"starting_changes": "start.patch"},
            b"diff",
            {"start.patch": b"other"},
            "start.starting_changes differs from the snapshot's starting changes",
        ),
    ],
)
def test_start_problems_compare_the_case_start_with_the_snapshot(start, patch, files, message):
    case_start = Start.model_validate(
        {"starting_commit": "abcdef0", "opening_prompt": "Fix it."} | start
    )
    (problem,) = _start_problems(case_start, COMMIT, patch, files)
    assert message in problem


def test_start_problems_accept_a_matching_start():
    case_start = Start(
        starting_commit="abcdef0", starting_changes="start.patch", opening_prompt="Fix it."
    )
    assert _start_problems(case_start, COMMIT, b"diff", {"start.patch": b"diff"}) == []


@pytest.mark.integration
@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            {"case": {"starting_commit": "abcdef1"}},
            "start.starting_commit abcdef1 is not the snapshot's commit ",
        ),
        ({"case": {"starting_changes": "start.patch"}}, "the snapshot has no starting changes"),
        (
            {"quote": "Invented source quote"},
            r"quotes.opening_prompt\[1\]: the text is not in event",
        ),
        ({"source": {"to_event": "missing"}}, "is not an event range of the session"),
        ({"source": {"path_hash": "f" * 64}}, f"path_hash {'f' * 64} does not match"),
        ({"voice": "nobody"}, "case.toml: voice: nobody is not a saved voice"),
    ],
)
def test_freeze_refuses_a_case_that_disagrees_with_its_sources(
    store: ObjectStore, historical_repo, tmp_path: Path, change, message
) -> None:
    folder, draft = curated(store, historical_repo, tmp_path)
    start = draft.case.start.model_copy(update=change.get("case", {}))
    case = draft.case.model_copy(
        update={
            "phase": (punctuation_phase(),),
            "start": start,
            "voice": change.get("voice", draft.case.voice),
        }
    )
    source = draft.source.model_copy(
        update={"written_by_hand": ("punctuation",), **change.get("source", {})}
    )
    if "quote" in change:
        quote = source.quotes["opening_prompt"][0].model_copy(update={"text": change["quote"]})
        source = source.model_copy(update={"quotes": {"opening_prompt": (quote,)}})
    shutil.rmtree(folder)
    files = {"graders/check.py": CHECK, "start.patch": "patch"}
    write_case(folder, case, source, files)
    publish = Mock(wraps=store.put)
    store.put = publish
    with pytest.raises(InputError, match=message):
        freeze(store, folder, {})
    publish.assert_not_called()


@pytest.mark.integration
def test_freeze_names_both_commits_and_refuses_a_quote_outside_the_range(
    store: ObjectStore, historical_repo, tmp_path: Path
) -> None:
    folder, draft = curated(store, historical_repo, tmp_path)
    repository = load_repository(store, draft.source.repository)
    session = store.load(draft.source.session, Session)
    later = session.events[-1]
    first = draft.source.quotes["opening_prompt"][0]
    shutil.rmtree(folder)
    write_case(
        folder,
        draft.case.model_copy(
            update={
                "phase": (punctuation_phase(),),
                "start": draft.case.start.model_copy(update={"starting_commit": "1234567"}),
            }
        ),
        draft.source.model_copy(
            update={
                "written_by_hand": ("punctuation",),
                "to_event": first.event,
                "quotes": {
                    "opening_prompt": (first, first.model_copy(update={"event": later.event_id}))
                },
            }
        ),
        {"graders/check.py": CHECK},
    )
    with pytest.raises(InputError) as raised:
        freeze(store, folder, {})
    message = str(raised.value)
    assert f"starting_commit 1234567 is not the snapshot's commit {repository.commit}" in message
    assert (
        f"quotes.opening_prompt[2]: event {later.event_id} is outside {first.event}..{first.event}"
        in message
    )


@pytest.mark.integration
@pytest.mark.parametrize(
    ("changes", "files", "message"),
    [
        ({"phase": ()}, {}, r"add at least one \[\[phase\]\]"),
        (
            {"phase": (punctuation_phase(must=False),)},
            {},
            r"phase\[1\] \(fix\) has no criterion with must = true",
        ),
        (
            {"phase": (punctuation_phase(id="code-quality"),)},
            {},
            "code-quality is a default rubric id",
        ),
        ({}, {"graders/check.py": "  \n"}, "graders/check.py is empty"),
        ({}, {"solution.patch": ""}, "solution.patch is empty; write the fix as a diff"),
        (
            {"after_the_run": {"criterion": [{"id": "style", "rubric_file": "graders/style.md"}]}},
            {"graders/style.md": "TODO: write this rubric"},
            "graders/style.md needs 20 to 16000 characters of rubric text",
        ),
        (
            {"saved_files": {"exclude_file": "graders/exclude.json"}},
            {"graders/exclude.json": '{"paths": []}'},
            "graders/exclude.json: Input should be a valid",
        ),
        (
            {"saved_files": {"exclude_file": "graders/exclude.json"}},
            {"graders/exclude.json": '["../outside"]'},
            r"graders/exclude.json: \[1\]",
        ),
        (
            {"saved_files": {"exclude_file": "graders/exclude.json"}},
            {"graders/exclude.json": json.dumps([f"f{index}" for index in range(20001)])},
            "graders/exclude.json: .*at most 20000",
        ),
    ],
)
def test_freeze_checks_grading_and_grader_files(
    store: ObjectStore, historical_repo, tmp_path: Path, changes, files, message
) -> None:
    from dryheave.case_file import CaseFile

    folder, draft = curated(store, historical_repo, tmp_path)
    shutil.rmtree(folder)
    payload = json.loads(
        draft.case.model_copy(update={"phase": (punctuation_phase(),)}).model_dump_json()
    )
    for key, value in changes.items():
        payload[key] = json.loads(
            json.dumps(value, default=lambda item: json.loads(item.model_dump_json()))
        )
    written_by_hand = tuple(
        criterion["id"] for phase in payload["phase"] for criterion in phase["criterion"]
    )
    write_case(
        folder,
        CaseFile.model_validate_json(json.dumps(payload)),
        draft.source.model_copy(update={"written_by_hand": tuple(sorted(written_by_hand))}),
        {"graders/check.py": CHECK} | files,
    )
    with pytest.raises(InputError, match=message):
        check_case_folder(store, folder, {})


@pytest.mark.integration
def test_freeze_refuses_a_symlinked_graders_file(
    store: ObjectStore, historical_repo, tmp_path: Path
) -> None:
    folder, _ = curated(store, historical_repo, tmp_path)
    target = tmp_path / "elsewhere.py"
    target.write_text(CHECK)
    (folder / "graders/check.py").unlink()
    (folder / "graders/check.py").symlink_to(target)
    with pytest.raises(PathError, match=r"graders/check\.py"):
        freeze(store, folder, {})


@pytest.mark.integration
def test_freeze_resolves_the_voice_by_catalog_name_alias_or_id(
    store: ObjectStore, historical_repo, tmp_path: Path
) -> None:
    folder, draft = curated(store, historical_repo, tmp_path)
    voice = draft.case.voice
    by_id = freeze(store, folder, {})
    assert store.resolve("voice/precise-user") == voice
    for name, voices in (("niels", {"niels": voice}), ("precise-user", {})):
        shutil.rmtree(folder)
        curated_case = draft.case.model_copy(
            update={"phase": (punctuation_phase(),), "voice": name}
        )
        write_case(
            folder,
            curated_case,
            draft.source.model_copy(update={"written_by_hand": ("punctuation",)}),
            {"graders/check.py": CHECK},
        )
        assert load_frozen_case(store, freeze(store, folder, voices)).voice_id == voice
    assert load_frozen_case(store, by_id).voice_id == voice


@pytest.mark.parametrize(
    "wording",
    [
        "Todo-list items persist across reloads",
        "Placeholder text shows in the empty search box",
        "Fill in the missing French translations",
    ],
)
def test_a_frozen_case_whose_criteria_start_with_a_placeholder_word_still_loads(
    store: ObjectStore, benchmark, wording: str
) -> None:
    case_id = store.resolve(benchmark.cases[0])
    phase = load_frozen_case(store, case_id).case.phase[0]
    changed = put_changed(
        store,
        case_id,
        lambda case: replace_criteria(
            case,
            phase.name,
            phase.criterion[0].model_copy(
                update={"pass_if": wording, "verifier": None, "user_knows": wording}
            ),
            *phase.criterion[1:],
        ),
    )
    criterion = load_frozen_case(store, changed).case.phase[0].criterion[0]
    assert (criterion.pass_if, criterion.user_knows) == (wording, wording)


@pytest.mark.integration
def test_load_rejects_a_bad_closure_and_needs_no_session(
    store: ObjectStore, historical_repo, tmp_path: Path
) -> None:
    folder, draft = curated(store, historical_repo, tmp_path)
    identifier = freeze(store, folder, {})
    case = load_frozen_case(store, identifier)
    files = {"graders/check.py": store.read_blob(identifier, "graders/check.py")}
    bad = store.put(ObjectKind.CASE, case, files=files, references=(case.voice_id,))
    with pytest.raises(InputError, match="reference closure"):
        load_frozen_case(store, bad)
    references = tuple(sorted((case.voice_id, case.source.repository, case.red_green_id)))
    missing = store.put(ObjectKind.CASE, case, references=references)
    with pytest.raises(InputError, match="blob list"):
        load_frozen_case(store, missing)
    shutil.rmtree(store.object_path(draft.source.session))
    assert load_frozen_case(store, identifier).case.title == case.case.title
    with pytest.raises(ValidationError, match=r"referenced files are missing: graders/check\.py"):
        FrozenCase.model_validate_json(case.model_copy(update={"files": ()}).model_dump_json())
    with pytest.raises(ValidationError, match="sorted and unique"):
        FrozenCase.model_validate_json(
            case.model_copy(update={"files": ("graders/check.py",) * 2}).model_dump_json()
        )


@pytest.mark.integration
def test_agent_projections_exclude_hidden_inputs(
    store: ObjectStore, historical_repo, tmp_path: Path
) -> None:
    hidden = punctuation_phase().criterion[0]
    quiet = Criterion.model_validate_json(
        json.dumps({"id": "edge", "pass_if": "Empty names still get a comma."})
    )
    phase = punctuation_phase().model_copy(update={"criterion": (hidden, quiet)})
    folder, _ = curated(
        store,
        historical_repo,
        tmp_path,
        case={"phase": (phase,)},
        source={"written_by_hand": ("edge", "punctuation")},
    )
    identifier = freeze(store, folder, {}, fake_judge(tmp_path, {}, {})[0])
    frozen = load_frozen_case(store, identifier)
    projection = user_context(frozen.case)
    assert set(projection) == {"opening_prompt", "criteria", "background"}
    assert projection["criteria"] == [
        {
            "criterion_id": "punctuation",
            "user_knows": "Use a comma after Hello.",
            "user_volunteers": False,
        }
    ]
    voice = store.load(frozen.voice_id, Voice, kind=ObjectKind.VOICE)
    assert set(agent_safe_voice(voice)) == {
        "instructions",
        "disclosure_policy",
        "unknown_answer_policy",
        "examples",
    }


@pytest.mark.integration
@pytest.mark.parametrize("invalid", ["archive", "pack", "extra_blob", "reference"])
def test_freeze_rejects_invalid_repository_inputs_before_publication(
    invalid: str,
    store: ObjectStore,
    historical_repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder, draft = curated(store, historical_repo, tmp_path)
    repository = draft.source.repository
    snapshot = load_repository(store, repository)
    files = {name: store.read_blob(repository, name) for name in ("tree.tar", "ancestry.pack")}
    if invalid in {"archive", "pack"}:
        files.pop("tree.tar" if invalid == "archive" else "ancestry.pack")
    elif invalid == "extra_blob":
        files["undeclared"] = b"unexpected input"
    identifier = store.put(
        ObjectKind.REPOSITORY,
        snapshot,
        files=files,
        references=(draft.source.session,) if invalid == "reference" else (),
    )
    (folder / "source.json").write_text(
        draft.source.model_copy(
            update={"repository": identifier, "written_by_hand": ("punctuation",)}
        ).model_dump_json()
    )
    publish = Mock(wraps=store.put)
    monkeypatch.setattr(store, "put", publish)
    with pytest.raises(InputError, match="self-contained snapshot inputs"):
        freeze(store, folder, {})
    publish.assert_not_called()


@pytest.mark.integration
@pytest.mark.parametrize("invalid", ["blob", "reference"])
def test_freeze_rejects_invalid_voice_inputs_before_publication(
    invalid: str,
    store: ObjectStore,
    historical_repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder, draft = curated(store, historical_repo, tmp_path)
    identifier = store.put(
        ObjectKind.VOICE,
        VOICE,
        files={"undeclared": b"unexpected input"} if invalid == "blob" else {},
        references=(draft.source.session,) if invalid == "reference" else (),
    )
    publish = Mock(wraps=store.put)
    monkeypatch.setattr(store, "put", publish)
    with pytest.raises(InputError, match="self-contained curated text"):
        freeze(store, folder, {"greeting-voice": identifier} | {draft.case.voice: identifier})
    publish.assert_not_called()


@pytest.mark.parametrize(
    ("prompt", "slash", "skill_name"),
    [
        ("  /code-review --quick", True, "code-review"),
        ("/simplify", True, "simplify"),
        (" \n/release-notes", True, "release-notes"),
        ("/code-review\nfocus on auth", True, "code-review"),
        ("/code-review\tfocus on auth", True, "code-review"),
        ("fix the findings", False, None),
    ],
)
def test_follow_up_names_its_slash_skill(prompt: str, slash: bool, skill_name: str | None) -> None:
    from dryheave.cases import FollowUpStep, is_slash

    step = FollowUpStep("fix-follow-up-1", "fix", prompt, None)
    assert (step.slash, is_slash(prompt), step.skill_name) == (slash, slash, skill_name)


@pytest.mark.integration
def test_freeze_grades_an_after_run_verifier_and_a_short_after_run_pass_if(
    store: ObjectStore, historical_repo, tmp_path: Path
) -> None:
    from dryheave.case_file import AfterTheRun
    from dryheave.cases import after_run_checks

    after = AfterTheRun.model_validate_json(
        json.dumps(
            {
                "criterion": [
                    {"id": "style", "pass_if": "Reads well."},
                    {
                        "id": "greets",
                        "verifier": {
                            "script": "graders/check.py",
                            "run": [sys.executable, "{script}"],
                            "pass_marker": "GREETING_CHECK_EXECUTED",
                        },
                    },
                ]
            }
        )
    )
    folder, _ = curated(store, historical_repo, tmp_path, case={"after_the_run": after})
    identifier = freeze(store, folder, {}, fake_judge(tmp_path, {}, {})[0])
    checks = after_run_checks(load_frozen_case(store, identifier).case)
    assert [(item.phase, item.criterion.id) for item in checks] == [
        (None, "style"),
        (None, "greets"),
    ]


def _freeze_with_edit(store, historical_repo, tmp_path, sentinel, replacement):
    from dryheave.case_file import AfterTheRun, FollowUp, User

    phase = punctuation_phase().model_copy(
        update={"name": "SENTINELPHASE", "follow_up": (FollowUp(prompt="Now add tests."),)}
    )
    folder, _ = curated(
        store,
        historical_repo,
        tmp_path,
        case={
            "phase": (phase,),
            "user": User(background=("SENTINELBACKGROUND",)),
            "after_the_run": AfterTheRun.model_validate_json(
                json.dumps(
                    {
                        "criterion": [
                            {"id": "order", "pass_if": "SENTINELPASSIF keeps its order on reload."}
                        ],
                        "metric": [
                            {
                                "id": "speed",
                                "measures": "SENTINELMEASURES in milliseconds",
                                "script": "graders/metric.py",
                                "run": [sys.executable, "{script}"],
                            }
                        ],
                    }
                )
            ),
        },
        files={"graders/metric.py": "print(1)\n"},
    )
    path = folder / "case.toml"
    text = path.read_text()
    for key, value in {
        "SENTINELPHASE": "fix",
        "SENTINELBACKGROUND": "Background.",
        "SENTINELPASSIF": "Items",
        "SENTINELMEASURES": "Render time",
    }.items():
        text = text.replace(key, replacement.get(key, value))
    path.write_text(text)
    return folder


@pytest.mark.integration
@pytest.mark.parametrize(
    ("edit", "place"),
    [
        ({"SENTINELPASSIF": "TODO: items"}, "pass_if"),
        ({"SENTINELMEASURES": "TODO - list render time"}, "measures"),
        ({"SENTINELBACKGROUND": "b" * 8001}, "background"),
        ({"SENTINELPHASE": "p" * 117}, "phase"),
    ],
)
def test_freeze_refuses_placeholder_and_oversized_case_text(
    store: ObjectStore, historical_repo, tmp_path: Path, edit, place
) -> None:
    folder = _freeze_with_edit(store, historical_repo, tmp_path, None, edit)
    with pytest.raises(InputError, match=place):
        freeze(store, folder, {})


@pytest.mark.integration
def test_freeze_accepts_the_longest_background_line_and_phase_name(
    store: ObjectStore, historical_repo, tmp_path: Path
) -> None:
    from dryheave.cases import follow_ups

    edit = {"SENTINELBACKGROUND": "b" * 8000, "SENTINELPHASE": "p" * 116}
    folder = _freeze_with_edit(store, historical_repo, tmp_path, None, edit)
    identifier = freeze(store, folder, {}, fake_judge(tmp_path, {}, {})[0])
    case = load_frozen_case(store, identifier).case
    assert (case.phase[0].name, case.user.background) == ("p" * 116, ("b" * 8000,))
    assert follow_ups(case)[0].follow_up_id == f"{'p' * 116}-follow-up-1"


@pytest.mark.integration
@pytest.mark.parametrize(
    ("edit", "message"),
    [
        (
            lambda folder: (folder / "case.toml").write_text(
                (folder / "case.toml")
                .read_text()
                .replace('starting_changes = "starting_changes.patch"\n', "")
            ),
            "start.starting_changes is missing",
        ),
        (
            lambda folder: (folder / "starting_changes.patch").write_bytes(b"different"),
            "start.starting_changes differs from the snapshot's starting changes",
        ),
    ],
)
def test_freeze_refuses_starting_changes_that_do_not_match_the_snapshot(
    store: ObjectStore, historical_repo, tmp_path: Path, edit, message
) -> None:
    source_repo, starting, _, _ = historical_repo
    session_id = import_session(store, FIXTURES / "codex-recorded.jsonl", AgentKind.CODEX)
    patched = capture_repository(
        store,
        source_repo,
        starting,
        initial_patch=b"diff --git a/new.txt b/new.txt\nnew file mode 100644\n"
        b"--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1 @@\n+started\n",
    )
    folder = tmp_path / "draft"
    write_draft(folder, draft_case(store, session_id, repository_id=patched, voice="nobody"))
    edit(folder)
    with pytest.raises(InputError, match=message):
        freeze(store, folder, {})


@pytest.mark.integration
def test_freeze_reads_patches_up_to_16_mib_and_grader_files_up_to_4_mib(
    store: ObjectStore, historical_repo, tmp_path: Path
) -> None:
    patch_limit = 16 * 1024 * 1024
    grader_limit = 4 * 1024 * 1024
    folder, _ = curated(store, historical_repo, tmp_path)
    with (folder / "solution.patch").open("wb") as patch:
        patch.truncate(patch_limit)
    notes = b"n" * grader_limit
    (folder / "graders/notes.md").write_bytes(notes)
    identifier = freeze(store, folder, {})
    assert store.read_blob(identifier, "solution.patch") == bytes(patch_limit)
    assert store.read_blob(identifier, "graders/notes.md") == notes
    (folder / "graders/notes.md").write_bytes(notes + b"n")
    with pytest.raises(LimitError, match=f"{grader_limit}-byte limit"):
        freeze_case(store, folder, {}, name="greeting")
    (folder / "graders/notes.md").unlink()
    with (folder / "solution.patch").open("wb") as patch:
        patch.truncate(patch_limit + 1)
    with pytest.raises(LimitError, match=f"{patch_limit}-byte limit"):
        freeze_case(store, folder, {}, name="greeting")
