import json
from pathlib import Path

from conftest import (
    BUGFIX_TEXTS,
    FEATURE_TEXTS,
    FIXTURES,
    curate_voice,
    invoke,
    write_codex_log,
    write_opencode_database,
    write_starting_log,
)
from dryheave.cli import main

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
                "logs",
                "find",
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
    assert "logs pick NAME FILE [FILE ...]" in scanned["next"]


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
                "logs",
                "find",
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
    assert "logs find-commits --repo PATH" in scanned["starting_commits"]


def test_logs_accepts_droid_logs(tmp_path: Path, capsys) -> None:
    common = ["--store", str(tmp_path / "store"), "--json"]
    root = tmp_path / "logs"
    root.mkdir()
    (root / "droid.jsonl").write_bytes((FIXTURES / "droid-recorded.jsonl").read_bytes())
    assert main([*common, "logs", "find", "--agent", "droid", "--root", str(root)]) == 0
    scanned = json.loads(capsys.readouterr().out)["data"]["sessions"]
    assert [(item["source_id"], item["cwd"], item["starting_commit"]) for item in scanned] == [
        ("fixture-session", "/fixture/repository", None)
    ]
    assert scanned[0]["user_messages"]["genuine"] == 2
    assert scanned[0]["user_messages"]["harness_injected"] == 4
    assert (
        main([*common, "logs", "find", "--file", str(root / "droid.jsonl"), "--agent", "droid"])
        == 0
    )
    identifier = json.loads(capsys.readouterr().out)["data"]["id"]
    assert main(["logs", "show", "--session", identifier, *common]) == 0
    session = json.loads(capsys.readouterr().out)["data"]["session"]
    assert session["agent"] == "droid"
    assert session["source_version"] == "2"


def test_logs_accepts_pi_logs(tmp_path: Path, capsys) -> None:
    common = ["--store", str(tmp_path / "store"), "--json"]
    root = tmp_path / "logs"
    root.mkdir()
    (root / "pi.jsonl").write_bytes((FIXTURES / "pi-recorded.jsonl").read_bytes())
    assert main([*common, "logs", "find", "--agent", "pi", "--root", str(root)]) == 0
    scanned = json.loads(capsys.readouterr().out)["data"]["sessions"]
    assert [(item["source_id"], item["cwd"], item["starting_commit"]) for item in scanned] == [
        ("fixture-session", "/fixture/repository", None)
    ]
    assert (
        scanned[0]["user_messages"]["genuine"],
        scanned[0]["user_messages"]["harness_injected"],
    ) == (3, 2)
    assert main([*common, "logs", "find", "--file", str(root / "pi.jsonl"), "--agent", "pi"]) == 0
    identifier = json.loads(capsys.readouterr().out)["data"]["id"]
    assert main(["logs", "show", "--session", identifier, *common]) == 0
    session = json.loads(capsys.readouterr().out)["data"]["session"]
    assert (session["agent"], session["source_version"]) == ("pi", "3")


def test_logs_scans_and_imports_opencode_sessions(tmp_path: Path, capsys) -> None:
    common = ["--store", str(tmp_path / "store"), "--json"]
    root = tmp_path / "opencode"
    root.mkdir()
    database = write_opencode_database(root / "opencode.db", FIXTURES / "opencode-recorded.json")
    assert main([*common, "logs", "find", "--agent", "opencode", "--root", str(root)]) == 0
    scanned = json.loads(capsys.readouterr().out)["data"]["sessions"]
    assert [(item["path"], item["source_id"]) for item in scanned] == [
        (f"{database}#ses_fixture", "ses_fixture"),
        (f"{database}#ses_child", "ses_child"),
    ]
    assert (
        scanned[0]["user_messages"]["genuine"],
        scanned[0]["user_messages"]["harness_injected"],
    ) == (3, 1)
    assert main([*common, "logs", "find", "--file", scanned[0]["path"], "--agent", "opencode"]) == 0
    identifier = json.loads(capsys.readouterr().out)["data"]["id"]
    assert main(["logs", "show", "--session", identifier, *common]) == 0
    session = json.loads(capsys.readouterr().out)["data"]["session"]
    assert (session["agent"], session["source_id"]) == ("opencode", "ses_fixture")
    assert main([*common, "logs", "find", "--file", str(database), "--agent", "opencode"]) == 2
    assert "DATABASE#SESSION_ID" in json.loads(capsys.readouterr().err)["error"]["message"]


def test_log_set_commands_require_initialized_workspace(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["logs", "show", "--json"]) == 2
    assert "init first" in json.loads(capsys.readouterr().err)["error"]["message"]


def test_cli_recovers_starting_only_in_selected_session_metadata(logs_workspace, capsys):
    _, fixture = logs_workspace
    selected = invoke(
        capsys,
        "logs",
        "pick",
        "starting",
        str(fixture.with_name("codex-starting-metadata.jsonl")),
        "--agent",
        "codex",
    )
    session_id = selected["set"]["session_ids"][0]
    summary = invoke(capsys, "logs", "show", "starting")
    assert summary["sessions"][0]["metadata_command"] == (
        f"dryheave logs read {selected['id']} --session {session_id} --kind metadata --json"
    )
    events = invoke(capsys, "logs", "read", "starting", "--session", session_id)
    assert [(item["kind"], item["text"]) for item in events["events"]] == [
        ("user", "Fix the greeting command for empty names.")
    ]
    arguments = ["logs", "read", "starting", "--session", session_id, "--kind", "metadata"]
    metadata = invoke(capsys, *arguments)
    decoded = json.loads(metadata["metadata_json"])
    assert decoded["cwd"] == "/fixture/historical-repository"
    assert decoded["git"]["commit_hash"] == "0123456789abcdef0123456789abcdef01234567"
    assert metadata["truncated"] is False
    assert invoke(capsys, "logs", "show", "--session", session_id)["session"]["metadata"] == decoded
    first = invoke(capsys, *arguments, "--key", "git", "--text-limit", "25")
    assert first["text_next_offset"] == 25
    assert first["truncated"] is True
    second = invoke(capsys, *arguments, "--key", "git", "--text-offset", "25")
    assert second["text_next_offset"] is None
    assert second["text_offset"] == 25
    assert second["truncated"] is True
    assert json.loads(first["metadata_json"] + second["metadata_json"]) == decoded["git"]
    assert json.loads(invoke(capsys, *arguments, "--key", "cwd")["metadata_json"]) == decoded["cwd"]
    assert main([*arguments, "--key", "absent", "--json"]) == 2
    assert "No metadata key" in json.loads(capsys.readouterr().err)["error"]["message"]
    other = invoke(capsys, "logs", "pick", "other", str(fixture), "--agent", "codex")
    outside = other["set"]["session_ids"][0]
    assert (
        main(["logs", "read", "starting", "--session", outside, "--kind", "metadata", "--json"])
        == 2
    )
    assert "outside" in json.loads(capsys.readouterr().err)["error"]["message"]


def test_logs_triage_records_the_sampling_frame_against_a_checked_revision(
    logs_workspace, tmp_path, capsys
):
    feature = tmp_path / "feature.jsonl"
    bug = tmp_path / "bug.jsonl"
    write_codex_log(feature, FEATURE_TEXTS, cwd="/repos/alpha")
    write_codex_log(bug, BUGFIX_TEXTS, cwd="/repos/beta")
    selected = invoke(capsys, "logs", "pick", "varied", str(feature), str(bug), "--agent", "codex")
    first, second = selected["set"]["session_ids"]
    summary = invoke(capsys, "logs", "show", "varied")
    assert sorted(item["repository"] for item in summary["sessions"]) == [
        "/repos/alpha",
        "/repos/beta",
    ]
    assert all(item["triage"] is None for item in summary["sessions"])
    assert summary["triage"]["variety"] == {
        "sessions": 2,
        "triaged": 0,
        "untriaged": 2,
        "chosen": 0,
        "rejected": 0,
        "kinds": {},
        "repositories": {},
        "unknown_repositories": 0,
        "varied": False,
    }
    assert len(summary["warnings"]) == 1
    assert "Untriaged sessions: 2 of 2" in summary["warnings"][0]
    assert all(identifier in summary["warnings"][0] for identifier in (first, second))
    partial = invoke(
        capsys,
        "logs",
        "triage",
        "varied",
        "--session",
        first,
        "--kind",
        "feature",
        "--grade",
        "medium",
        "--decision",
        "chosen",
        "--reason",
        "Two turns of feature conversation.",
        "--expect-revision",
        "1",
    )
    assert partial["revision"] == 2
    assert partial["triage"]["untriaged"] == [second]
    assert len(partial["warnings"]) == 2
    assert "Untriaged sessions: 1 of 2" in partial["warnings"][0]
    assert "lack variety" in partial["warnings"][1]
    complete = invoke(
        capsys,
        "logs",
        "triage",
        "varied",
        "--session",
        second,
        "--kind",
        "bugfix",
        "--grade",
        "easy",
        "--decision",
        "chosen",
        "--reason",
        "A short bug hunt in another repository.",
        "--expect-revision",
        "2",
    )
    assert complete["revision"] == 3
    assert complete["triage"]["variety"]["kinds"] == {"feature_medium": 1, "bugfix_easy": 1}
    assert complete["triage"]["variety"]["repositories"] == {"/repos/alpha": 1, "/repos/beta": 1}
    assert complete["triage"]["variety"]["varied"] is True
    assert complete["warnings"] == []
    arguments = [
        "logs",
        "triage",
        "varied",
        "--session",
        second,
        "--kind",
        "bugfix",
        "--grade",
        "hard",
        "--decision",
        "rejected",
        "--reason",
        "Reconsidered after rereading.",
        "--expect-revision",
        "1",
        "--json",
    ]
    assert main(arguments) == 1
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "conflict"
    created = curate_voice(capsys, "varied", "balanced", 3)
    assert created["triage"]["variety"]["varied"] is True
    assert len(created["warnings"]) == 1
    assert "below threshold" in created["warnings"][0]
    assert invoke(capsys, "voice", "show", "balanced")["triage"] == created["triage"]


def test_logs_show_lists_sets_shows_one_set_or_one_session(logs_workspace, capsys):
    _, fixture = logs_workspace
    assert invoke(capsys, "logs", "show") == {"revision": 0, "sets": []}
    picked = invoke(capsys, "logs", "pick", "chosen", str(fixture), "--agent", "codex")
    [session_id] = picked["set"]["session_ids"]
    assert invoke(capsys, "logs", "show")["sets"] == [
        {"name": "chosen", "id": picked["id"], "sessions": 1}
    ]
    shown = invoke(capsys, "logs", "show", "chosen")
    assert (shown["id"], [item["id"] for item in shown["sessions"]]) == (picked["id"], [session_id])
    session = invoke(capsys, "logs", "show", "--session", session_id)
    assert (session["id"], session["session"]["agent"]) == (session_id, "codex")
    assert main(["logs", "show", "chosen", "--session", session_id, "--json"]) == 2
    assert "not both" in json.loads(capsys.readouterr().err)["error"]["message"]
    assert main(["logs", "show", "absent", "--json"]) == 2
    assert "Unknown set" in json.loads(capsys.readouterr().err)["error"]["message"]


def test_logs_read_keeps_metadata_keys_and_event_ids_apart(logs_workspace, capsys):
    _, fixture = logs_workspace
    picked = invoke(capsys, "logs", "pick", "chosen", str(fixture), "--agent", "codex")
    [session_id] = picked["set"]["session_ids"]
    read = ["logs", "read", "chosen", "--session", session_id]
    assert main([*read, "--key", "cwd", "--json"]) == 2
    assert "--kind metadata" in json.loads(capsys.readouterr().err)["error"]["message"]
    assert main([*read, "--kind", "metadata", "--event", "e000001", "--json"]) == 2
    assert "session metadata" in json.loads(capsys.readouterr().err)["error"]["message"]
    metadata = invoke(capsys, *read, "--kind", "metadata")
    session = invoke(capsys, "logs", "show", "--session", session_id)["session"]
    assert json.loads(metadata["metadata_json"]) == session["metadata"]
