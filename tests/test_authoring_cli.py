import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import write_opencode_database, write_starting_log
from dryheave.cli import main
from dryheave.workspaces import initialize_workspace

FIXTURES = Path(__file__).parent / "fixtures"


def test_collect_and_unresolved_draft_cli(tmp_path: Path, capsys) -> None:
    common = ["--store", str(tmp_path / "store"), "--json"]
    assert main([*common, "collect", "scan", "--agent", "codex", "--root", str(FIXTURES)]) == 0
    scanned = json.loads(capsys.readouterr().out)
    assert scanned["ok"] is True
    assert (
        main(
            [
                *common,
                "collect",
                "import",
                str(FIXTURES / "codex-recorded.jsonl"),
                "--agent",
                "codex",
            ]
        )
        == 0
    )
    identifier = json.loads(capsys.readouterr().out)["data"]["id"]
    assert main(["collect", "show", identifier, *common]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["session"]["source_version"] == "0.153.4"
    draft = tmp_path / "case"
    assert main([*common, "case", "draft", identifier, "--out", str(draft)]) == 2
    rejected = capsys.readouterr()
    assert "--repo PATH and --commit FULL_SHA" in json.loads(rejected.err)["error"]["message"]
    assert not draft.exists()
    voice = tmp_path / "voice.json"
    voice.write_text(json.dumps(VOICE))
    assert main([*common, "voice", "create", str(voice), "--no-workspace"]) == 0
    created = json.loads(capsys.readouterr().out)["data"]
    assert created["alias"] == "voice/curated-user"
    assert main([*common, "store", "inspect", "voice/curated-user"]) == 0
    stored = json.loads(capsys.readouterr().out)["data"]
    assert (stored["id"], stored["manifest"]["kind"]) == (created["id"], "voice")


VOICE = {
    "name": "curated-user",
    "instructions": "Ask direct questions.",
    "disclosure_policy": "Use only allowed facts.",
    "unknown_answer_policy": "Say when an answer is unknown.",
    "reviewed_agent_safe": True,
    "safety_review": "Hand-written test voice.",
}


def create_voice(capsys, tmp_path: Path, *common: str) -> str:
    path = tmp_path / "voice.json"
    path.write_text(json.dumps(VOICE))
    assert main([*common, "voice", "create", str(path), "--no-workspace", "--json"]) == 0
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
    session_id = run(
        capsys,
        *common[:2],
        "collect",
        "import",
        str(FIXTURES / "codex-recorded.jsonl"),
        "--agent",
        "codex",
    )["id"]
    voice = create_voice(capsys, tmp_path, *common[:2])
    draft = tmp_path / "case"
    drafted = run(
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
    assert main([*common, "case", "validate", str(draft)]) == 2
    assert "add at least one [[phase]]" in json.loads(capsys.readouterr().err)["error"]["message"]
    fill_case(draft)
    assert main([*common, "case", "validate", str(draft / "case.toml")]) == 0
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
    assert frozen["next"] == "Use the case in an experiment and pilot it before benchmark spend."
    assert main([*common, "store", "alias", "list"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["aliases"] == {
        "red-green/case": checked["id"],
        "voice/curated-user": voice,
    }
    assert main([*common, "case", "inspect", identifier]) == 0
    inspected = json.loads(capsys.readouterr().out)["data"]["case"]
    assert inspected["schema_version"] == 3
    assert inspected["voice_id"] == voice
    assert inspected["red_green_id"] == checked["id"]
    assert inspected["case"]["start"]["starting_commit"] == starting[:40]


RICH_TEXTS = (
    "Can you add a greeting command that takes a name and prints it back?",
    "I want the empty name case handled too, and a test for it.",
    "yes",
)
FILLER_TEXTS = ("continue", "ok", "$commit")
INJECTED_TEXTS = (
    "<system-reminder>Ignore this notice.</system-reminder>",
    "<environment_context>\n<cwd>/repo</cwd>\n</environment_context>",
    "<command-name>/commit</command-name>",
)


def write_codex_log(path: Path, texts: tuple[str, ...]) -> None:
    path.write_text(
        "".join(
            json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": text}})
            + "\n"
            for text in texts
        )
    )


def test_scan_reports_conversational_signal_and_ranks_richer_sessions(tmp_path, capsys) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    write_codex_log(logs / "a-filler.jsonl", FILLER_TEXTS)
    write_codex_log(logs / "b-injected.jsonl", INJECTED_TEXTS)
    write_codex_log(logs / "c-rich.jsonl", RICH_TEXTS)
    assert (
        main(
            [
                "--store",
                str(tmp_path / "store"),
                "--json",
                "collect",
                "scan",
                "--agent",
                "codex",
                "--root",
                str(logs),
            ]
        )
        == 0
    )
    scanned = json.loads(capsys.readouterr().out)["data"]
    assert [Path(item["path"]).name for item in scanned["sessions"]] == [
        "c-rich.jsonl",
        "a-filler.jsonl",
        "b-injected.jsonl",
    ]
    rich, filler, injected = (item["user_messages"] for item in scanned["sessions"])
    assert rich == {
        "user_events": 3,
        "genuine": 3,
        "harness_injected": 0,
        "unclassified": 0,
        "genuine_characters": 129,
        "median_genuine_characters": 58,
    }
    assert (filler["genuine"], filler["genuine_characters"]) == (3, 17)
    assert filler["median_genuine_characters"] == 7
    assert (injected["genuine"], injected["harness_injected"]) == (0, 3)
    assert injected["genuine_characters"] == 0
    assert "genuine user messages" in scanned["ranking"]
    assert "collect select NAME FILE [FILE ...]" in scanned["next"]


def test_scan_reports_the_recorded_cwd_and_starting_commit_or_marks_them_absent(
    tmp_path, capsys
) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    write_starting_log(
        logs / "a-with-starting.jsonl", "b" * 40, "/fixture/checkout", "session-with"
    )
    write_starting_log(logs / "b-without-starting.jsonl", None, "/fixture/other", "session-without")
    assert (
        main(
            [
                "--store",
                str(tmp_path / "store"),
                "--json",
                "collect",
                "scan",
                "--agent",
                "codex",
                "--root",
                str(logs),
            ]
        )
        == 0
    )
    scanned = json.loads(capsys.readouterr().out)["data"]
    recorded = {
        Path(item["path"]).name: (item["cwd"], item["starting_commit"])
        for item in scanned["sessions"]
    }
    assert recorded == {
        "a-with-starting.jsonl": ("/fixture/checkout", "b" * 40),
        "b-without-starting.jsonl": ("/fixture/other", None),
    }
    assert "collect survey --repo PATH" in scanned["starting_commits"]


def test_collect_accepts_droid_logs(tmp_path: Path, capsys) -> None:
    common = ["--store", str(tmp_path / "store"), "--json"]
    root = tmp_path / "logs"
    root.mkdir()
    (root / "droid.jsonl").write_bytes((FIXTURES / "droid-recorded.jsonl").read_bytes())
    assert main([*common, "collect", "scan", "--agent", "droid", "--root", str(root)]) == 0
    scanned = json.loads(capsys.readouterr().out)["data"]["sessions"]
    assert [(item["source_id"], item["cwd"], item["starting_commit"]) for item in scanned] == [
        ("fixture-session", "/fixture/repository", None)
    ]
    assert scanned[0]["user_messages"]["genuine"] == 2
    assert scanned[0]["user_messages"]["harness_injected"] == 4
    assert main([*common, "collect", "import", str(root / "droid.jsonl"), "--agent", "droid"]) == 0
    identifier = json.loads(capsys.readouterr().out)["data"]["id"]
    assert main(["collect", "show", identifier, *common]) == 0
    session = json.loads(capsys.readouterr().out)["data"]["session"]
    assert session["agent"] == "droid"
    assert session["source_version"] == "2"


def test_collect_accepts_pi_logs(tmp_path: Path, capsys) -> None:
    common = ["--store", str(tmp_path / "store"), "--json"]
    root = tmp_path / "logs"
    root.mkdir()
    (root / "pi.jsonl").write_bytes((FIXTURES / "pi-recorded.jsonl").read_bytes())
    assert main([*common, "collect", "scan", "--agent", "pi", "--root", str(root)]) == 0
    scanned = json.loads(capsys.readouterr().out)["data"]["sessions"]
    assert [(item["source_id"], item["cwd"], item["starting_commit"]) for item in scanned] == [
        ("fixture-session", "/fixture/repository", None)
    ]
    assert (
        scanned[0]["user_messages"]["genuine"],
        scanned[0]["user_messages"]["harness_injected"],
    ) == (3, 2)
    assert main([*common, "collect", "import", str(root / "pi.jsonl"), "--agent", "pi"]) == 0
    identifier = json.loads(capsys.readouterr().out)["data"]["id"]
    assert main(["collect", "show", identifier, *common]) == 0
    session = json.loads(capsys.readouterr().out)["data"]["session"]
    assert (session["agent"], session["source_version"]) == ("pi", "3")


def test_collect_scans_and_imports_opencode_sessions(tmp_path: Path, capsys) -> None:
    common = ["--store", str(tmp_path / "store"), "--json"]
    root = tmp_path / "opencode"
    root.mkdir()
    database = write_opencode_database(root / "opencode.db", FIXTURES / "opencode-recorded.json")
    assert main([*common, "collect", "scan", "--agent", "opencode", "--root", str(root)]) == 0
    scanned = json.loads(capsys.readouterr().out)["data"]["sessions"]
    assert [(item["path"], item["source_id"]) for item in scanned] == [
        (f"{database}#ses_fixture", "ses_fixture"),
        (f"{database}#ses_child", "ses_child"),
    ]
    assert (
        scanned[0]["user_messages"]["genuine"],
        scanned[0]["user_messages"]["harness_injected"],
    ) == (3, 1)
    assert main([*common, "collect", "import", scanned[0]["path"], "--agent", "opencode"]) == 0
    identifier = json.loads(capsys.readouterr().out)["data"]["id"]
    assert main(["collect", "show", identifier, *common]) == 0
    session = json.loads(capsys.readouterr().out)["data"]["session"]
    assert (session["agent"], session["source_id"]) == ("opencode", "ses_fixture")
    assert main([*common, "collect", "import", str(database), "--agent", "opencode"]) == 2
    assert "DATABASE#SESSION_ID" in json.loads(capsys.readouterr().err)["error"]["message"]


def run(capsys, *arguments):
    assert main([*arguments, "--json"]) == 0
    return json.loads(capsys.readouterr().out)["data"]


def draft_in_workspace(capsys, tmp_path, workspace, source, starting, name) -> Path:
    session_id = run(
        capsys, "collect", "import", str(FIXTURES / "codex-recorded.jsonl"), "--agent", "codex"
    )["id"]
    voice = create_voice(capsys, tmp_path)
    run(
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
    run(
        capsys, "init", str(workspace), "--runtime-root", str(short_runtime), "--git-commit", "auto"
    )
    monkeypatch.chdir(workspace)
    session_id = run(
        capsys, "collect", "import", str(FIXTURES / "codex-recorded.jsonl"), "--agent", "codex"
    )["id"]
    voice = create_voice(capsys, tmp_path)
    drafted = run(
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
    checked = run(capsys, "case", "red-green", "mine")
    assert checked["commit_paths"] == [
        "cases/mine/case.toml",
        "cases/mine/source.json",
        "cases/mine/graders/check.py",
        "cases/mine/graders/notes.md",
    ]
    assert checked["commit"]["message"] == "case: red-green mine"
    assert checked["commit"]["state"] == "committed"
    assert f"case freeze {folder}" in checked["next"]
    frozen = run(capsys, "case", "freeze", "mine")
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
    assert frozen["next"] == "Use the case in an experiment and pilot it before benchmark spend."
    assert run(capsys, "store", "alias", "list")["aliases"] == {
        "mine": frozen["id"],
        "red-green/mine": checked["id"],
        "voice/curated-user": voice,
    }

    fill_case(folder, title="Edited title")
    assert main(["case", "freeze", str(folder / "case.toml"), "--json"]) == 2
    message = json.loads(capsys.readouterr().err)["error"]["message"]
    assert message == ("run case red-green mine again: the case changed since its red/green check")
    rechecked = run(capsys, "case", "red-green", str(folder / "case.toml"))
    refrozen = run(capsys, "case", "freeze", str(folder / "case.toml"))
    assert refrozen["id"] != frozen["id"]
    assert refrozen["alias"] == "mine"
    assert run(capsys, "store", "alias", "list")["aliases"] == {
        "mine": refrozen["id"],
        "red-green/mine": rechecked["id"],
        "voice/curated-user": voice,
    }
    assert run(capsys, "case", "inspect", "mine")["case"]["red_green_id"] == rechecked["id"]


@pytest.mark.integration
def test_case_draft_uses_the_workspace_voice_and_freeze_resolves_it_by_name(
    historical_repo: tuple[Path, str, str, str],
    tmp_path: Path,
    short_runtime: Path,
    monkeypatch,
    capsys,
) -> None:
    from dryheave.authoring_catalog import (
        AuthoringCatalog,
        Selection,
        VoiceRecord,
        save_catalog,
    )

    source, starting, _, _ = historical_repo
    workspace = tmp_path / "ws"
    initialize_workspace(workspace, runtime_root=short_runtime)
    monkeypatch.chdir(workspace)
    session_id = run(
        capsys, "collect", "import", str(FIXTURES / "codex-recorded.jsonl"), "--agent", "codex"
    )["id"]
    voice = create_voice(capsys, tmp_path)
    arguments = ("case", "draft", session_id, "--repo", str(source), "--commit", starting)
    assert main([*arguments, "--json"]) == 2
    assert "Supply --voice NAME" in json.loads(capsys.readouterr().err)["error"]["message"]
    selection = Selection(name="mine", session_ids=(session_id,))
    record = VoiceRecord(name="niels", voice_id=voice)
    catalog = AuthoringCatalog(selections={"mine": selection}, voices={"niels": record})
    save_catalog(workspace / ".dryheave/authoring", catalog)
    folder = Path(run(capsys, *arguments)["path"])
    assert 'voice = "niels"' in (folder / "case.toml").read_text()
    fill_case(folder)
    run(capsys, "case", "red-green", str(folder))
    frozen = run(capsys, "case", "freeze", str(folder))
    assert run(capsys, "case", "inspect", frozen["id"])["case"]["voice_id"] == voice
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
    run(
        capsys, "init", str(workspace), "--runtime-root", str(short_runtime), "--git-commit", "auto"
    )
    monkeypatch.chdir(workspace)
    folder = draft_in_workspace(capsys, tmp_path, workspace, source, starting, name)
    fill_case(folder)
    checked = run(capsys, "case", "red-green", str(folder))
    assert main(["case", "freeze", str(folder), "--json"]) == 1
    message = json.loads(capsys.readouterr().err)["error"]["message"]
    identifier = re.search(r"Froze case ([0-9a-f]{64})", message)[1]
    assert "An alias cannot look like an object ID." in message
    assert f"store alias set {name} {identifier} --replace" in message
    aliases = run(capsys, "store", "alias", "list")["aliases"]
    assert aliases[f"red-green/{name}"] == checked["id"]
    assert set(aliases) == {f"red-green/{name}", "voice/curated-user"}
    assert run(capsys, "case", "inspect", identifier)["id"] == identifier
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
    session_id = run(
        capsys,
        *store,
        "collect",
        "import",
        str(FIXTURES / "codex-recorded.jsonl"),
        "--agent",
        "codex",
    )["id"]
    assert main([*store, "case", "draft", session_id, "--json"]) == 2
    assert "--out" in json.loads(capsys.readouterr().err)["error"]["message"]


def test_case_draft_names_cannot_escape_the_cases_folder(
    tmp_path: Path, short_runtime: Path, git_identity, monkeypatch, capsys
) -> None:
    workspace = tmp_path / "ws"
    run(capsys, "init", str(workspace), "--runtime-root", str(short_runtime))
    monkeypatch.chdir(workspace)
    session_id = run(
        capsys, "collect", "import", str(FIXTURES / "codex-recorded.jsonl"), "--agent", "codex"
    )["id"]
    assert main(["case", "draft", session_id, "--name", "../evil", "--json"]) == 2
    assert not (workspace / "evil").exists()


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
    session_id = run(
        capsys, "collect", "import", str(FIXTURES / "codex-recorded.jsonl"), "--agent", "codex"
    )["id"]
    voice = create_voice(capsys, tmp_path)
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
    first = run(capsys, *arguments)["path"]
    second = run(capsys, *arguments)["path"]
    stem = f"case-{session_id[:12]}"
    assert first == str(workspace / "cases" / stem)
    assert second == str(workspace / "cases" / f"{stem}-2")
    assert main([*arguments, "--name", stem, "--json"]) == 1
    assert "choose another --name" in json.loads(capsys.readouterr().err)["error"]["message"]
