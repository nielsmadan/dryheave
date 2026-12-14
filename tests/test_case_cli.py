import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import FIXTURES, fake_judge, invoke
from dryheave.case_file import Metric, Phase, read_case_folder, write_case_toml
from dryheave.cli import main
from dryheave.red_green import run_red_green
from dryheave.storage import ObjectStore
from dryheave.workspaces import initialize_workspace, initialized_workspace


def test_logs_and_unresolved_draft_cli(tmp_path: Path, capsys) -> None:
    common = ["--store", str(tmp_path / "store"), "--json"]
    assert main([*common, "logs", "find", "--agent", "codex", "--root", str(FIXTURES)]) == 0
    scanned = json.loads(capsys.readouterr().out)
    assert scanned["ok"] is True
    assert (
        main(
            [
                *common,
                "logs",
                "find",
                "--file",
                str(FIXTURES / "codex-recorded.jsonl"),
                "--agent",
                "codex",
            ]
        )
        == 0
    )
    identifier = json.loads(capsys.readouterr().out)["data"]["id"]
    assert main(["logs", "show", "--session", identifier, *common]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["session"]["source_version"] == "0.153.4"
    draft = tmp_path / "case"
    assert main([*common, "case", "draft", identifier, "--out", str(draft)]) == 2
    rejected = json.loads(capsys.readouterr().err)["error"]["message"]
    assert "the following arguments are required: --repo, --commit" in rejected
    assert not draft.exists()
    voice = tmp_path / "voice.json"
    voice.write_text(json.dumps(VOICE))
    assert main([*common, "voice", "save", str(voice), "--no-workspace"]) == 0
    created = json.loads(capsys.readouterr().out)["data"]
    assert created["alias"] == "voice/curated-user"
    assert main([*common, "advanced", "store", "inspect", "voice/curated-user"]) == 0
    stored = json.loads(capsys.readouterr().out)["data"]
    assert (stored["id"], stored["manifest"]["kind"]) == (created["id"], "voice")


VOICE = {
    "name": "curated-user",
    "instructions": "Ask direct questions.",
    "disclosure_policy": "Use only allowed criteria.",
    "unknown_answer_policy": "Say when an answer is unknown.",
    "reviewed_agent_safe": True,
    "safety_review": "Hand-written test voice.",
}


def save_voice(capsys, tmp_path: Path, *common: str) -> str:
    path = tmp_path / "voice.json"
    path.write_text(json.dumps(VOICE))
    assert main([*common, "voice", "save", str(path), "--no-workspace", "--json"]) == 0
    return json.loads(capsys.readouterr().out)["data"]["id"]


CHECK = (
    'import runpy\ngreet = runpy.run_path("greet.py")["greet"]\n'
    'if greet("Ada") != "Hello, Ada":\n'
    '    print("GREETING_WRONG", flush=True)\n'
    "    raise SystemExit(1)\n"
    'print("GREETING_RIGHT", flush=True)\n'
)


def fill_case(folder: Path, **changes) -> None:
    from dryheave.case_file import Phase, read_case_folder, write_case_toml

    drafted = read_case_folder(folder)
    phase = Phase.model_validate_json(
        json.dumps(
            {
                "name": "fix",
                "criterion": (
                    {
                        "id": "punctuation",
                        "must": True,
                        "user_knows": "Use a comma after Hello.",
                        "verifier": {
                            "script": "graders/check.py",
                            "run": [sys.executable, "{script}"],
                            "pass_marker": "GREETING_RIGHT",
                            "fail_marker": "GREETING_WRONG",
                        },
                    },
                ),
            }
        )
    )
    case = drafted.case.model_copy(update={"phase": (phase,), **changes})
    (folder / "case.toml").write_text(write_case_toml(case))
    source = drafted.source.model_copy(update={"written_by_hand": ("punctuation",)})
    (folder / "source.json").write_text(source.model_dump_json(indent=2))
    (folder / "graders").mkdir(exist_ok=True)
    (folder / "graders/check.py").write_text(CHECK)


@pytest.mark.integration
def test_case_cli_freeze_and_inspect(
    historical_repo: tuple[Path, str, str, str], tmp_path: Path, capsys
) -> None:
    source, starting, _, _ = historical_repo
    common = ["--store", str(tmp_path / "store"), "--json"]
    session_id = invoke(
        capsys,
        *common[:2],
        "logs",
        "find",
        "--file",
        str(FIXTURES / "codex-recorded.jsonl"),
        "--agent",
        "codex",
    )["id"]
    voice = save_voice(capsys, tmp_path, *common[:2])
    draft = tmp_path / "case"
    drafted = invoke(
        capsys,
        *common[:2],
        "case",
        "draft",
        session_id,
        "--repo",
        str(source),
        "--commit",
        starting,
        "--out",
        str(draft),
        "--voice",
        voice,
    )
    assert drafted["path"] == str(draft)
    assert sorted(path.name for path in draft.iterdir()) == ["case.toml", "source.json"]
    assert main([*common, "case", "check", str(draft)]) == 2
    assert "add at least one [[phase]]" in json.loads(capsys.readouterr().err)["error"]["message"]
    fill_case(draft)
    assert main([*common, "case", "check", str(draft / "case.toml")]) == 0
    validated = json.loads(capsys.readouterr().out)["data"]
    assert validated["valid"] is True
    assert validated["next"] == (f"Check red/green before freezing with case red-green {draft}.")
    assert main([*common, "case", "freeze", str(draft)]) == 2
    refused = json.loads(capsys.readouterr().err)["error"]["message"]
    assert refused == "run case red-green case first: the case has no red/green check"
    assert main([*common, "case", "red-green", str(draft)]) == 0
    checked = json.loads(capsys.readouterr().out)["data"]
    assert checked["alias"] == "red-green/case"
    assert checked["red_green"]["status"] == "unavailable"
    assert checked["red_green"]["criteria"][0]["red"] == "unmet"
    assert main([*common, "case", "freeze", str(draft)]) == 0
    frozen = json.loads(capsys.readouterr().out)["data"]
    identifier = frozen["id"]
    assert "alias" not in frozen
    assert (
        frozen["next"]
        == "Run a baseline for the case, then add it to a bench before benchmark spend."
    )
    assert main([*common, "advanced", "store", "alias", "list"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["aliases"] == {
        "red-green/case": checked["id"],
        "voice/curated-user": voice,
    }
    assert main([*common, "case", "show", identifier]) == 0
    inspected = json.loads(capsys.readouterr().out)["data"]["case"]
    assert inspected["schema_version"] == 3
    assert inspected["voice_id"] == voice
    assert inspected["red_green_id"] == checked["id"]
    assert inspected["case"]["start"]["starting_commit"] == starting[:40]


def draft_in_workspace(capsys, tmp_path, workspace, source, starting, name) -> Path:
    session_id = invoke(
        capsys, "logs", "find", "--file", str(FIXTURES / "codex-recorded.jsonl"), "--agent", "codex"
    )["id"]
    voice = save_voice(capsys, tmp_path)
    invoke(
        capsys,
        "case",
        "draft",
        session_id,
        "--repo",
        str(source),
        "--commit",
        starting,
        "--name",
        name,
        "--voice",
        voice,
    )
    return workspace / "cases" / name


@pytest.mark.integration
def test_case_draft_and_freeze_use_the_cases_folder_and_commit_in_auto_mode(
    historical_repo: tuple[Path, str, str, str],
    tmp_path: Path,
    short_runtime: Path,
    git_identity,
    monkeypatch,
    capsys,
) -> None:
    source, starting, _, _ = historical_repo
    workspace = tmp_path / "ws"
    invoke(
        capsys, "init", str(workspace), "--runtime-root", str(short_runtime), "--git-commit", "auto"
    )
    monkeypatch.chdir(workspace)
    session_id = invoke(
        capsys, "logs", "find", "--file", str(FIXTURES / "codex-recorded.jsonl"), "--agent", "codex"
    )["id"]
    voice = save_voice(capsys, tmp_path)
    drafted = invoke(
        capsys,
        "case",
        "draft",
        session_id,
        "--repo",
        str(source),
        "--commit",
        starting,
        "--name",
        "mine",
        "--voice",
        voice,
    )
    folder = workspace / "cases/mine"
    assert drafted["path"] == str(folder)
    assert drafted["commit_paths"] == ["cases/mine/case.toml", "cases/mine/source.json"]
    assert drafted["commit"]["state"] == "committed"
    assert drafted["commit"]["message"] == "case: draft mine"
    fill_case(folder)
    (folder / "graders" / "notes.md").write_text("Grader notes.\n")
    checked = invoke(capsys, "case", "red-green", "mine")
    assert checked["commit_paths"] == [
        "cases/mine/case.toml",
        "cases/mine/source.json",
        "cases/mine/graders/check.py",
        "cases/mine/graders/notes.md",
    ]
    assert checked["commit"]["message"] == "case: red-green mine"
    assert checked["commit"]["state"] == "committed"
    assert f"case freeze {folder}" in checked["next"]
    frozen = invoke(capsys, "case", "freeze", "mine")
    assert frozen["commit"]["message"] == "case: freeze mine"
    assert frozen["commit"]["state"] == "nothing_to_commit"
    log = subprocess.run(
        ["git", "log", "--format=%s"], cwd=workspace, capture_output=True, text=True, check=False
    )
    assert log.stdout.splitlines() == [
        "case: red-green mine",
        "case: draft mine",
        "workspace: initialize",
    ]
    assert frozen["alias"] == "mine"
    assert (
        frozen["next"]
        == "Run a baseline for the case, then add it to a bench before benchmark spend."
    )
    assert invoke(capsys, "advanced", "store", "alias", "list")["aliases"] == {
        "mine": frozen["id"],
        "red-green/mine": checked["id"],
        "voice/curated-user": voice,
    }

    fill_case(folder, title="Edited title")
    assert main(["case", "freeze", str(folder / "case.toml"), "--json"]) == 2
    message = json.loads(capsys.readouterr().err)["error"]["message"]
    assert message == ("run case red-green mine again: the case changed since its red/green check")
    rechecked = invoke(capsys, "case", "red-green", str(folder / "case.toml"))
    refrozen = invoke(capsys, "case", "freeze", str(folder / "case.toml"))
    assert refrozen["id"] != frozen["id"]
    assert refrozen["alias"] == "mine"
    assert invoke(capsys, "advanced", "store", "alias", "list")["aliases"] == {
        "mine": refrozen["id"],
        "red-green/mine": rechecked["id"],
        "voice/curated-user": voice,
    }
    assert invoke(capsys, "case", "show", "mine")["case"]["red_green_id"] == rechecked["id"]


@pytest.mark.integration
def test_case_draft_uses_the_workspace_voice_and_freeze_resolves_it_by_name(
    historical_repo: tuple[Path, str, str, str],
    tmp_path: Path,
    short_runtime: Path,
    monkeypatch,
    capsys,
) -> None:
    from dryheave.log_catalog import (
        LogCatalog,
        LogSet,
        VoiceRecord,
        save_catalog,
    )

    source, starting, _, _ = historical_repo
    workspace = tmp_path / "ws"
    initialize_workspace(workspace, runtime_root=short_runtime)
    monkeypatch.chdir(workspace)
    session_id = invoke(
        capsys, "logs", "find", "--file", str(FIXTURES / "codex-recorded.jsonl"), "--agent", "codex"
    )["id"]
    voice = save_voice(capsys, tmp_path)
    arguments = ("case", "draft", session_id, "--repo", str(source), "--commit", starting)
    assert main([*arguments, "--json"]) == 2
    assert "Supply --voice NAME" in json.loads(capsys.readouterr().err)["error"]["message"]
    log_set = LogSet(name="mine", session_ids=(session_id,))
    record = VoiceRecord(name="niels", voice_id=voice)
    catalog = LogCatalog(sets={"mine": log_set}, voices={"niels": record})
    save_catalog(workspace / ".dryheave/logs", catalog)
    folder = Path(invoke(capsys, *arguments)["path"])
    assert 'voice = "niels"' in (folder / "case.toml").read_text()
    fill_case(folder)
    invoke(capsys, "case", "red-green", str(folder))
    frozen = invoke(capsys, "case", "freeze", str(folder))
    assert invoke(capsys, "case", "show", frozen["id"])["case"]["voice_id"] == voice
    fill_case(folder, voice="nobody")
    assert main(["case", "freeze", str(folder), "--json"]) == 2
    message = json.loads(capsys.readouterr().err)["error"]["message"]
    assert "case.toml: voice: nobody is not a saved voice" in message


@pytest.mark.integration
def test_case_freeze_with_an_unusable_folder_name_freezes_and_names_the_alias_retry(
    historical_repo: tuple[Path, str, str, str],
    tmp_path: Path,
    short_runtime: Path,
    git_identity,
    monkeypatch,
    capsys,
) -> None:
    source, starting, _, _ = historical_repo
    name = "a" * 64
    workspace = tmp_path / "ws"
    invoke(
        capsys, "init", str(workspace), "--runtime-root", str(short_runtime), "--git-commit", "auto"
    )
    monkeypatch.chdir(workspace)
    folder = draft_in_workspace(capsys, tmp_path, workspace, source, starting, name)
    fill_case(folder)
    checked = invoke(capsys, "case", "red-green", str(folder))
    assert main(["case", "freeze", str(folder), "--json"]) == 1
    message = json.loads(capsys.readouterr().err)["error"]["message"]
    identifier = re.search(r"Froze case ([0-9a-f]{64})", message)[1]
    assert "An alias cannot look like an object ID." in message
    assert f"store alias set {name} {identifier} --replace" in message
    aliases = invoke(capsys, "advanced", "store", "alias", "list")["aliases"]
    assert aliases[f"red-green/{name}"] == checked["id"]
    assert set(aliases) == {f"red-green/{name}", "voice/curated-user"}
    assert invoke(capsys, "case", "show", identifier)["id"] == identifier
    log = subprocess.run(
        ["git", "log", "--format=%s", "-1"],
        cwd=workspace,
        capture_output=True,
        text=True,
        check=True,
    )
    assert log.stdout.strip() == f"case: red-green {name}"


def test_case_draft_outside_a_workspace_still_needs_an_explicit_out(tmp_path: Path, capsys) -> None:
    store = ["--store", str(tmp_path / "store")]
    session_id = invoke(
        capsys,
        *store,
        "logs",
        "find",
        "--file",
        str(FIXTURES / "codex-recorded.jsonl"),
        "--agent",
        "codex",
    )["id"]
    snapshot = ("--repo", str(tmp_path), "--commit", "0" * 40)
    assert main([*store, "case", "draft", session_id, *snapshot, "--json"]) == 2
    assert "Supply --out FOLDER" in json.loads(capsys.readouterr().err)["error"]["message"]


def test_case_draft_names_cannot_escape_the_cases_folder(
    tmp_path: Path, short_runtime: Path, git_identity, monkeypatch, capsys
) -> None:
    workspace = tmp_path / "ws"
    invoke(capsys, "init", str(workspace), "--runtime-root", str(short_runtime))
    monkeypatch.chdir(workspace)
    session_id = invoke(
        capsys, "logs", "find", "--file", str(FIXTURES / "codex-recorded.jsonl"), "--agent", "codex"
    )["id"]
    snapshot = ("--repo", str(tmp_path), "--commit", "0" * 40)
    assert main(["case", "draft", session_id, *snapshot, "--name", "../evil", "--json"]) == 2
    assert json.loads(capsys.readouterr().err)["error"]["message"] == (
        "Case name '../evil' must start with a letter or digit and use only letters, digits, "
        "'.', '_' and '-' (at most 128 characters)."
    )
    assert not (workspace / "evil").exists()
    assert main(["case", "draft", session_id, *snapshot, "--name", "a", "--out", "b"]) == 2
    assert "not allowed with argument" in capsys.readouterr().err


@pytest.mark.integration
def test_a_second_case_draft_from_one_session_takes_the_next_free_folder(
    historical_repo: tuple[Path, str, str, str],
    tmp_path: Path,
    short_runtime: Path,
    monkeypatch,
    capsys,
) -> None:
    source, starting, _, _ = historical_repo
    workspace = tmp_path / "ws"
    initialize_workspace(workspace, runtime_root=short_runtime)
    monkeypatch.chdir(workspace)
    session_id = invoke(
        capsys, "logs", "find", "--file", str(FIXTURES / "codex-recorded.jsonl"), "--agent", "codex"
    )["id"]
    voice = save_voice(capsys, tmp_path)
    arguments = (
        "case",
        "draft",
        session_id,
        "--repo",
        str(source),
        "--commit",
        starting,
        "--voice",
        voice,
    )
    first = invoke(capsys, *arguments)["path"]
    second = invoke(capsys, *arguments)["path"]
    stem = f"case-{session_id[:12]}"
    assert first == str(workspace / "cases" / stem)
    assert second == str(workspace / "cases" / f"{stem}-2")
    assert main([*arguments, "--name", stem, "--json"]) == 1
    assert "choose another --name" in json.loads(capsys.readouterr().err)["error"]["message"]


def record_arguments(name, session_id, user, source, starting, *extra):
    return [
        "case",
        "suggestion",
        "record",
        name,
        "--request",
        "mine",
        "--title",
        "Greeting command",
        "--category",
        "CLI behavior",
        "--session",
        session_id,
        "--start",
        user["event_id"],
        "--end",
        user["event_id"],
        "--evidence",
        user["event_id"],
        user["text"],
        "--rationale",
        "Explicit command request",
        "--boundary-rationale",
        "Single explicit request",
        "--repo",
        str(source),
        "--commit",
        starting,
        "--starting-rationale",
        f"Fixture historical SHA {starting}",
        "--dirty-state-rationale",
        "Known fixture start",
        *extra,
    ]


def picked_user(capsys, fixture):
    selected = invoke(capsys, "logs", "pick", "chosen", str(fixture), "--agent", "codex")
    session_id = selected["set"]["session_ids"][0]
    page = invoke(
        capsys, "logs", "read", "chosen", "--session", session_id, "--kind", "user", "--limit", "1"
    )
    return session_id, page["events"][0]


def saved_voice(capsys, session_id, user, revision):
    voice_path = Path(invoke(capsys, "voice", "draft", "--set", "chosen")["path"])
    payload = json.loads(voice_path.read_text())
    payload.update(
        safety_review="Reviewed direct user wording, without hidden solutions or injected blocks.",
        instructions="Use concise factual replies.",
        disclosure_policy="Share what the user knows only when asked.",
        unknown_answer_policy="Say when unknown.",
        reviewed_agent_safe=True,
        examples=[
            {
                "session_id": session_id,
                "event_id": user["event_id"],
                "visibility": "agent",
                "excerpt": user["text"],
            }
        ],
    )
    voice_path.write_text(json.dumps(payload))
    return invoke(
        capsys, "voice", "save", "my-voice", str(voice_path), "--expect-revision", str(revision)
    )


def judged_phase(case_path: Path) -> None:
    drafted = read_case_folder(case_path)
    phase = Phase.model_validate_json(
        json.dumps(
            {
                "name": "fix",
                "criterion": [
                    {
                        "id": "command",
                        "must": True,
                        "user_knows": "The greeting command takes a name.",
                        "pass_if": (
                            "The requested greeting command behaves correctly for normal "
                            "and empty names."
                        ),
                    }
                ],
            }
        )
    )
    (case_path / "case.toml").write_text(
        write_case_toml(drafted.case.model_copy(update={"phase": (phase,)}))
    )
    (case_path / "source.json").write_text(
        drafted.source.model_copy(update={"written_by_hand": ("command",)}).model_dump_json()
    )


@pytest.mark.integration
def test_suggest_record_accept_check_red_green_and_freeze_through_the_cli(
    logs_workspace, historical_repo, capsys, monkeypatch
):
    workspace, fixture = logs_workspace
    source, starting, _, _ = historical_repo
    session_id, user = picked_user(capsys, fixture)
    assert user["text"] == "Add a greeting command."
    request = invoke(
        capsys,
        "case",
        "suggest",
        "Find one command fix",
        "--set",
        "chosen",
        "--name",
        "mine",
        "--micro-bug",
    )
    assert request["target_maximum"] == 1
    assert request["request"]["description"] == "Find one command fix"
    assert invoke(capsys, "case", "suggestion", "show")["requests"][0]["name"] == "mine"
    assert invoke(capsys, "case", "suggestion", "show", request["id"])["revision"] == 2
    voice = saved_voice(capsys, session_id, user, 2)
    recorded = invoke(
        capsys,
        *record_arguments("greeting", session_id, user, source, starting),
        "--dirty-state",
        "clean",
        "--micro-bug-rationale",
        "One bounded CLI behavior",
        "--expect-revision",
        "3",
    )
    assert (recorded["revision"], recorded["suggestion"]["state"]) == (4, "recorded")
    assert recorded["next"] == (
        "Show the user the suggestion, then run case suggestion accept greeting "
        "--expect-revision 4, or case suggestion reject greeting REASON --expect-revision 4."
    )
    assert invoke(capsys, "case", "suggestion", "show", "mine")["suggestions"] == {
        "greeting": "recorded"
    }
    accepted = invoke(capsys, "case", "suggestion", "accept", "greeting", "--expect-revision", "4")
    case_path = workspace / "cases/greeting"
    assert accepted["path"] == str(case_path)
    assert accepted["suggestion"]["state"] == "accepted"
    assert accepted["suggestion"]["case_path"] == "cases/greeting"
    assert read_case_folder(case_path).case.voice == "my-voice"
    assert "case check cases/greeting" in accepted["next"]
    assert main(["case", "freeze", "greeting", "--json"]) == 2
    assert "add at least one [[phase]]" in json.loads(capsys.readouterr().err)["error"]["message"]
    judged_phase(case_path)
    checked = invoke(capsys, "case", "check", "greeting")
    assert checked["next"] == (
        f"Check red/green before freezing with case red-green {case_path} --judge MODEL[@EFFORT]."
    )
    store = ObjectStore(initialized_workspace().path("store"))
    recipe, _ = fake_judge(workspace.parent, {"command": "unmet"})
    red_green = run_red_green(
        store, case_path, {"my-voice": voice["id"]}, judge=recipe, inherited={}
    )
    assert invoke(capsys, "case", "show")["cases"] == [
        {"name": "greeting", "path": str(case_path), "id": None}
    ]
    frozen = invoke(capsys, "case", "freeze", "greeting")
    assert (frozen["suggestion"], frozen["alias"]) == ("greeting", "greeting")
    assert (
        frozen["next"]
        == "Run a baseline for the case, then add it to a bench before benchmark spend."
    )
    shown = invoke(capsys, "case", "suggestion", "show", "greeting")["suggestion"]
    assert (shown["state"], shown["case_id"]) == ("frozen", frozen["id"])
    assert invoke(capsys, "case", "show")["cases"] == [
        {"name": "greeting", "path": str(case_path), "id": frozen["id"]}
    ]
    case = invoke(capsys, "case", "show", "greeting")["case"]
    assert (case["red_green_id"], case["voice_id"]) == (red_green, voice["id"])
    assert invoke(capsys, "advanced", "store", "alias", "list")["aliases"] == {
        "greeting": frozen["id"],
        "red-green/greeting": red_green,
        "voice/my-voice": voice["id"],
    }
    outside = ("--store", str(initialized_workspace().path("store")), "case", "freeze")
    monkeypatch.chdir(workspace.parent)
    assert invoke(capsys, *outside, str(case_path))["id"] == frozen["id"]
    monkeypatch.chdir(workspace)
    reject = ["case", "suggestion", "reject", "greeting", "Too small.", "--expect-revision", "6"]
    assert main([*reject, "--json"]) == 1
    assert "frozen as cases/greeting" in json.loads(capsys.readouterr().err)["error"]["message"]


@pytest.mark.parametrize("link_kind", ["file", "directory"])
def test_suggestion_accept_refuses_a_symlinked_initial_patch_without_changing_the_catalog(
    logs_workspace, tmp_path, capsys, link_kind
):
    workspace, fixture = logs_workspace
    session_id, user = picked_user(capsys, fixture)
    invoke(capsys, "case", "suggest", "--set", "chosen", "--name", "mine")
    patches = tmp_path / "patches"
    patches.mkdir()
    (patches / "start.patch").write_text("diff --git a/x b/x\n")
    if link_kind == "file":
        patch = patches / "linked.patch"
        patch.symlink_to(patches / "start.patch")
    else:
        (tmp_path / "linked").symlink_to(patches, target_is_directory=True)
        patch = tmp_path / "linked" / "start.patch"
    recorded = invoke(
        capsys,
        *record_arguments("greeting", session_id, user, tmp_path / "source", "a" * 40),
        "--dirty-state",
        "patch",
        "--initial-patch",
        str(patch),
        "--expect-revision",
        "2",
    )
    accept = ["case", "suggestion", "accept", "greeting", "--voice", "anyone"]
    assert main([*accept, "--expect-revision", "3", "--json"]) == 2
    assert "symlink" in json.loads(capsys.readouterr().err)["error"]["message"]
    assert invoke(capsys, "case", "suggestion", "show", "greeting") == recorded
    assert not (workspace / "cases/greeting").exists()


VERIFIED = {
    "id": "punctuation",
    "must": True,
    "user_knows": "Use a comma after Hello.",
    "verifier": {"script": "graders/check.py", "run": ["python3", "{script}"], "pass_marker": "OK"},
}
JUDGED = {
    "id": "punctuation",
    "must": True,
    "user_knows": "Use a comma after Hello.",
    "pass_if": "greet('Ada') returns 'Hello, Ada'.",
}
RUBRIC = {"id": "review", "rubric_file": "graders/review.md"}
AFTER_PASS_IF = {"id": "style", "pass_if": "The greeting keeps the comma before the name."}


@pytest.mark.parametrize(
    ("criterion", "after", "suffix"),
    [
        (VERIFIED, [], ""),
        (VERIFIED, [RUBRIC], ""),
        (JUDGED, [], " --judge MODEL[@EFFORT]"),
        (VERIFIED, [AFTER_PASS_IF, RUBRIC], " --judge MODEL[@EFFORT]"),
    ],
)
def test_red_green_next_asks_for_a_judge_only_when_red_green_judges_a_criterion(
    criterion, after, suffix
):
    from dryheave.case_cli import red_green_next
    from dryheave.case_file import CaseFile

    case = CaseFile.model_validate_json(
        json.dumps(
            {
                "title": "Greeting",
                "voice": "user",
                "start": {"starting_commit": "a" * 40, "opening_prompt": "Fix the greeting."},
                "phase": [{"name": "fix", "criterion": [criterion]}],
                "after_the_run": {"criterion": after},
            }
        )
    )
    assert red_green_next(case, "cases/greeting") == (
        f"Check red/green before freezing with case red-green cases/greeting{suffix}."
    )


def drafted_workspace_case(
    capsys, tmp_path, short_runtime, git_identity, monkeypatch, historical_repo
):
    source, starting, _, _ = historical_repo
    workspace = tmp_path / "ws"
    invoke(capsys, "init", str(workspace), "--runtime-root", str(short_runtime))
    monkeypatch.chdir(workspace)
    folder = draft_in_workspace(capsys, tmp_path, workspace, source, starting, "mine")
    fill_case(folder)
    return workspace, folder


@pytest.mark.integration
def test_case_check_reports_untrusted_verifier_and_metric_commands(
    historical_repo, tmp_path, short_runtime, git_identity, monkeypatch, capsys
) -> None:
    _, folder = drafted_workspace_case(
        capsys, tmp_path, short_runtime, git_identity, monkeypatch, historical_repo
    )
    assert invoke(capsys, "case", "check", "mine")["valid"] is True
    toml = (folder / "case.toml").read_text()
    assert sys.executable in toml
    (folder / "case.toml").write_text(toml.replace(sys.executable, "no-such-runner-for-dryheave"))
    assert main(["case", "check", "mine", "--json"]) == 2
    message = json.loads(capsys.readouterr().err)["error"]["message"]
    assert (
        message == "case.toml: criterion punctuation: Trusted verifier executable is unavailable."
    )

    (folder / "case.toml").write_text(toml)
    case = read_case_folder(folder).case
    metric = Metric(
        id="size",
        measures="Counts the lines of the greeting module.",
        script="graders/size.py",
        run=("tools/python", "{script}"),
    )
    after = case.after_the_run.model_copy(update={"metric": (metric,)})
    (folder / "case.toml").write_text(
        write_case_toml(case.model_copy(update={"after_the_run": after}))
    )
    (folder / "graders/size.py").write_text("print('OK')\n")
    assert main(["case", "check", "mine", "--json"]) == 2
    message = json.loads(capsys.readouterr().err)["error"]["message"]
    assert message == (
        "case.toml: metric size: Verifier executable must be an absolute trusted path or a "
        "system executable name."
    )


@pytest.mark.integration
@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            {"to_event": "elsewhere"},
            "Case provenance must match suggestion greeting's session and event range.",
        ),
        (
            {"repository": "f" * 64},
            (
                "Case source.json repository must stay the starting snapshot suggestion "
                "greeting was accepted with"
            ),
        ),
    ],
)
def test_case_freeze_refuses_when_source_no_longer_matches_the_accepted_suggestion(
    logs_workspace, historical_repo, capsys, change, message
):
    workspace, fixture = logs_workspace
    source, starting, _, _ = historical_repo
    session_id, user = picked_user(capsys, fixture)
    invoke(capsys, "case", "suggest", "Find one command fix", "--set", "chosen", "--name", "mine")
    saved_voice(capsys, session_id, user, 2)
    invoke(
        capsys,
        *record_arguments("greeting", session_id, user, source, starting),
        "--dirty-state",
        "clean",
        "--expect-revision",
        "3",
    )
    invoke(capsys, "case", "suggestion", "accept", "greeting", "--expect-revision", "4")
    case_path = workspace / "cases/greeting"
    judged_phase(case_path)
    folder = read_case_folder(case_path)
    moved = folder.source.model_copy(update=change)
    (case_path / "source.json").write_text(moved.model_dump_json())
    assert main(["case", "freeze", "greeting", "--json"]) == 2
    assert json.loads(capsys.readouterr().err)["error"]["message"].startswith(message)
    shown = invoke(capsys, "case", "suggestion", "show", "greeting")["suggestion"]
    assert (shown["state"], shown["case_id"]) == ("accepted", None)


@pytest.mark.integration
def test_suggestion_accept_commits_the_case_folder_in_auto_mode(
    historical_repo, tmp_path, short_runtime, git_identity, monkeypatch, capsys
):
    source, starting, _, _ = historical_repo
    workspace = tmp_path / "ws"
    invoke(
        capsys, "init", str(workspace), "--runtime-root", str(short_runtime), "--git-commit", "auto"
    )
    monkeypatch.chdir(workspace)
    session_id, user = picked_user(capsys, FIXTURES / "codex-recorded.jsonl")
    invoke(capsys, "case", "suggest", "Find one command fix", "--set", "chosen", "--name", "mine")
    saved_voice(capsys, session_id, user, 2)
    invoke(
        capsys,
        *record_arguments("greeting", session_id, user, source, starting),
        "--dirty-state",
        "clean",
        "--expect-revision",
        "3",
    )
    accepted = invoke(capsys, "case", "suggestion", "accept", "greeting", "--expect-revision", "4")
    assert accepted["commit"]["state"] == "committed"
    assert accepted["commit"]["message"] == "case: accept greeting"
    assert accepted["commit_paths"] == [
        "cases/greeting/case.toml",
        "cases/greeting/source.json",
    ]
    log = subprocess.run(
        ["git", "log", "--format=%s", "-1"],
        cwd=workspace,
        capture_output=True,
        text=True,
        check=True,
    )
    assert log.stdout.strip() == "case: accept greeting"
