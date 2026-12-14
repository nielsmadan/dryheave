import json
import subprocess
from pathlib import Path

import pytest

from conftest import BUGFIX_TEXTS, FEATURE_TEXTS, curate_voice, invoke, write_codex_log
from dryheave.cli import main


def test_cli_errors_preserve_catalog_and_existing_files(logs_workspace, capsys):
    workspace, fixture = logs_workspace
    assert main(["logs", "pick", "chosen", str(fixture), "--json"]) == 2
    assert "require --agent" in json.loads(capsys.readouterr().err)["error"]["message"]
    selected = invoke(capsys, "logs", "pick", "chosen", str(fixture), "--agent", "codex")
    session_id = selected["set"]["session_ids"][0]
    path = workspace / ".dryheave/logs/catalog.json"
    before = path.read_bytes()
    assert main(["logs", "pick", "chosen", "--session", session_id, "--json"]) == 1
    assert "immutable" in json.loads(capsys.readouterr().err)["error"]["message"]
    assert path.read_bytes() == before
    request = invoke(capsys, "case", "suggest", "--set", "chosen")
    assert request["target_maximum"] == 6
    assert request["request"]["description"] == ""
    before = path.read_bytes()
    reject = ["case", "suggestion", "reject", "absent", "Coverage gap", "--expect-revision", "1"]
    assert main([*reject, "--json"]) == 1
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "conflict"
    assert path.read_bytes() == before
    voice = invoke(capsys, "voice", "draft", "--set", "chosen")
    draft = Path(voice["path"])
    before = draft.read_bytes()
    assert main(["voice", "draft", "--set", "chosen", "--out", str(draft), "--json"]) == 1
    capsys.readouterr()
    assert draft.read_bytes() == before
    assert main(["voice", "save", "empty", str(draft), "--expect-revision", "2", "--json"]) == 2
    assert "Record a safety_review" in json.loads(capsys.readouterr().err)["error"]["message"]


def test_voice_save_without_a_workspace_takes_only_user_events_as_examples(
    logs_workspace, tmp_path, capsys
):
    _, fixture = logs_workspace
    selected = invoke(capsys, "logs", "pick", "chosen", str(fixture), "--agent", "codex")
    session_id = selected["set"]["session_ids"][0]

    def example(kind):
        page = invoke(capsys, "logs", "read", "chosen", "--session", session_id, "--kind", kind)
        event = page["events"][0]
        return {
            "session_id": session_id,
            "event_id": event["event_id"],
            "visibility": "agent",
            "excerpt": event["text"],
        }

    voice = {
        "name": "held",
        "instructions": "Ask direct questions.",
        "disclosure_policy": "Share what the user knows only when asked.",
        "unknown_answer_policy": "Say when unknown.",
        "reviewed_agent_safe": True,
        "safety_review": "Reviewed exact wording.",
        "examples": [example("assistant")],
    }
    path = tmp_path / "held.json"
    path.write_text(json.dumps(voice))
    assert main(["voice", "save", str(path), "--no-workspace", "--json"]) == 2
    message = json.loads(capsys.readouterr().err)["error"]["message"]
    assert "Voice examples must be nonempty excerpts from actual user-role events" in message
    path.write_text(json.dumps(voice | {"examples": [example("user")]}))
    saved = invoke(capsys, "voice", "save", str(path), "--no-workspace")
    assert saved["alias"] == "voice/held"


def test_voice_defaults_to_one_default_name_and_reports_computed_evidence(logs_workspace, capsys):
    _, fixture = logs_workspace
    selected = invoke(capsys, "logs", "pick", "chosen", str(fixture), "--agent", "codex")
    session_id = selected["set"]["session_ids"][0]
    page = invoke(capsys, "logs", "read", "chosen", "--session", session_id, "--kind", "user")
    user = page["events"][0]
    drafted = invoke(capsys, "voice", "draft", "--set", "chosen")
    assert drafted["name"] == "default"
    evidence = drafted["evidence"]
    assert evidence["threshold"] == 8
    assert evidence["user_events"] == 3
    assert evidence["genuine"] == 3
    assert evidence["harness_injected"] == 0
    assert evidence["unclassified"] == 0
    assert evidence["sufficient"] is False
    assert evidence["candidates"][0] == {
        "session_id": session_id,
        "event_id": user["event_id"],
        "characters": len(user["text"]),
        "preview": user["text"],
    }
    assert len(drafted["warnings"]) == 2
    assert "below threshold" in drafted["warnings"][0]
    assert "threshold of 8" in drafted["warnings"][0]
    assert "Untriaged sessions: 1 of 1" in drafted["warnings"][1]
    path = Path(drafted["path"])
    payload = json.loads(path.read_text())
    assert (payload["name"], payload["set_id"]) == ("default", drafted["set_id"])
    payload["safety_review"] = "Reviewed direct user wording without injected blocks."
    payload.update(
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
    path.write_text(json.dumps(payload))
    created = invoke(capsys, "voice", "save", str(path), "--expect-revision", "1")
    assert created["name"] == "default"
    assert created["alias"] == "voice/default"
    assert created["evidence"] == evidence
    assert created["warnings"] == drafted["warnings"]
    inspected = invoke(capsys, "voice", "show", "default")
    assert inspected["evidence"] == evidence
    assert inspected["voice"]["name"] == "default"
    assert invoke(capsys, "voice", "show")["voices"][0]["name"] == "default"
    assert main(["voice", "draft", "--set", "chosen", "--json"]) == 2
    assert "name this voice explicitly" in json.loads(capsys.readouterr().err)["error"]["message"]
    assert main(["voice", "save", str(path), "--expect-revision", "2", "--json"]) == 1
    assert "Voice name already exists" in json.loads(capsys.readouterr().err)["error"]["message"]
    named = invoke(capsys, "voice", "draft", "--set", "chosen", "--name", "second")
    assert named["name"] == "second"
    assert named["evidence"] == evidence
    path = Path(named["path"])
    payload["name"] = "second"
    path.write_text(json.dumps(payload))
    again = invoke(capsys, "voice", "save", "second", str(path), "--expect-revision", "2")
    assert again["name"] == "second"
    assert again["evidence"]["sufficient"] is False
    assert {item["name"] for item in invoke(capsys, "voice", "show")["voices"]} == {
        "default",
        "second",
    }
    assert main(["voice", "draft", "--set", "chosen", "--name", "second", "--json"]) != 0
    error = json.loads(capsys.readouterr().err)["error"]
    assert (error["code"], error["message"]) == (
        "conflict",
        "A voice named 'second' already exists; choose another --name.",
    )


def test_voice_draft_reports_per_session_coverage_and_asks_for_more_sessions(
    logs_workspace, tmp_path, capsys
):
    rich = tmp_path / "rich.jsonl"
    filler = tmp_path / "filler.jsonl"
    write_codex_log(
        rich,
        (
            "Can you add a greeting command that takes a name and prints it back?",
            "I want the empty name case handled too, and a test for it.",
        ),
    )
    write_codex_log(filler, ("continue", "<system-reminder>noise</system-reminder>"))
    selected = invoke(capsys, "logs", "pick", "varied", str(rich), str(filler), "--agent", "codex")
    assert len(selected["set"]["session_ids"]) == 2
    drafted = invoke(capsys, "voice", "draft", "--set", "varied")
    evidence = drafted["evidence"]
    assert evidence["genuine"] == 3
    assert [item["session_id"] for item in evidence["sessions"]] == selected["set"]["session_ids"]
    breakdown = {item["session_id"]: item for item in evidence["sessions"]}
    assert sorted(item["genuine"] for item in breakdown.values()) == [1, 2]
    assert sorted(item["genuine_characters"] for item in breakdown.values()) == [8, 126]
    assert sum(item["harness_injected"] for item in breakdown.values()) == 1
    assert len(drafted["warnings"]) == 2
    warning = drafted["warnings"][0]
    assert "Genuine messages per session in the set (2 in the set)" in warning
    assert all(f"{identifier}: " in warning for identifier in breakdown)
    assert "logs pick NAME FILE [FILE ...] --agent AGENT" in warning
    assert "Untriaged sessions: 2 of 2" in drafted["warnings"][1]


def test_voice_draft_warns_when_candidates_were_left_out(logs_workspace, tmp_path, capsys):
    log = tmp_path / "many.jsonl"
    write_codex_log(log, tuple(f"Please handle case number {number}." for number in range(300)))
    invoke(capsys, "logs", "pick", "many", str(log), "--agent", "codex")
    drafted = invoke(capsys, "voice", "draft", "--set", "many")
    assert drafted["evidence"]["truncated"] is True
    assert drafted["evidence"]["omitted_candidates"] == 44
    assert (
        "Evidence lists 256 of 300 genuine candidates; 44 were left out" in drafted["warnings"][0]
    )


def test_voice_draft_does_not_warn_about_candidates_when_only_exclusions_are_cut(
    logs_workspace, tmp_path, capsys
):
    log = tmp_path / "noisy.jsonl"
    texts = tuple(f"Please handle case number {number}." for number in range(127)) + tuple(
        f"<system-reminder>noise {number}</system-reminder>" for number in range(100)
    )
    write_codex_log(log, texts)
    invoke(capsys, "logs", "pick", "noisy", str(log), "--agent", "codex")
    drafted = invoke(capsys, "voice", "draft", "--set", "noisy")
    assert drafted["evidence"]["omitted_candidates"] == 0
    assert not any("were left out" in warning for warning in drafted["warnings"])


def test_voice_save_warns_about_untriaged_sessions_and_a_narrow_chosen_set(
    logs_workspace, tmp_path, capsys
):
    first = tmp_path / "first.jsonl"
    second = tmp_path / "second.jsonl"
    write_codex_log(first, FEATURE_TEXTS, cwd="/repos/alpha")
    write_codex_log(second, BUGFIX_TEXTS, cwd="/repos/alpha")
    invoke(capsys, "logs", "pick", "narrow", str(first), str(second), "--agent", "codex")
    untriaged = curate_voice(capsys, "narrow", "untriaged", 1)
    assert untriaged["triage"]["variety"]["untriaged"] == 2
    assert len(untriaged["warnings"]) == 2
    assert "below threshold" in untriaged["warnings"][0]
    assert "Untriaged sessions: 2 of 2" in untriaged["warnings"][1]
    assert "logs triage SET" in untriaged["warnings"][1]
    assert invoke(capsys, "voice", "show", "untriaged")["warnings"] == untriaged["warnings"]
    revision = untriaged["revision"]
    for identifier in invoke(capsys, "logs", "show", "narrow")["set"]["session_ids"]:
        revision = invoke(
            capsys,
            "logs",
            "triage",
            "narrow",
            "--session",
            identifier,
            "--kind",
            "bugfix",
            "--grade",
            "easy",
            "--decision",
            "chosen",
            "--reason",
            "A short bug hunt in the same repository.",
            "--expect-revision",
            str(revision),
        )["revision"]
    narrow = curate_voice(capsys, "narrow", "one-kind", revision)
    assert narrow["triage"]["variety"]["kinds"] == {"bugfix_easy": 2}
    assert narrow["triage"]["variety"]["repositories"] == {"/repos/alpha": 2}
    assert narrow["triage"]["variety"]["varied"] is False
    assert len(narrow["warnings"]) == 2
    assert "below threshold" in narrow["warnings"][0]
    warning = narrow["warnings"][1]
    assert "Chosen sessions lack variety: 2 chosen" in warning
    assert "bugfix_easy: 2" in warning and "/repos/alpha: 2" in warning
    assert invoke(capsys, "voice", "show", "one-kind")["warnings"] == narrow["warnings"]


def test_voice_delete_frees_the_name_and_alias_and_keeps_the_frozen_voice(
    logs_workspace, tmp_path, capsys
):
    source = tmp_path / "source.jsonl"
    write_codex_log(source, FEATURE_TEXTS, cwd="/repos/alpha")
    invoke(capsys, "logs", "pick", "chosen", str(source), "--agent", "codex")
    created = curate_voice(capsys, "chosen", "mistake", 1)
    assert main(["voice", "delete", "absent", "--expect-revision", "2", "--json"]) == 2
    assert "Unknown voice" in json.loads(capsys.readouterr().err)["error"]["message"]
    assert main(["voice", "delete", "mistake", "--expect-revision", "1", "--json"]) == 1
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "conflict"
    assert invoke(capsys, "voice", "show")["voices"][0]["name"] == "mistake"
    removed = invoke(capsys, "voice", "delete", "mistake", "--expect-revision", "2")
    assert removed == {
        "revision": 3,
        "name": "mistake",
        "id": created["id"],
        "deleted": True,
        "alias_removed": True,
        "next": removed["next"],
    }
    assert "voice/mistake alias was removed" in removed["next"]
    assert created["id"] in removed["next"]
    assert "frozen voice object" in removed["next"]
    assert invoke(capsys, "advanced", "store", "alias", "list")["aliases"] == {}
    assert invoke(capsys, "voice", "show")["voices"] == []
    assert main(["voice", "show", "mistake", "--json"]) == 2
    assert "Unknown voice" in json.loads(capsys.readouterr().err)["error"]["message"]
    assert (
        invoke(capsys, "advanced", "store", "inspect", created["id"])["manifest"]["kind"] == "voice"
    )
    again = curate_voice(capsys, "chosen", "mistake", 3)
    assert again["id"] == created["id"]
    assert invoke(capsys, "voice", "show")["voices"][0]["name"] == "mistake"


def test_voice_drafts_land_in_the_voices_folder_without_overwriting_earlier_ones(
    logs_workspace, tmp_path, capsys
):
    workspace, _ = logs_workspace
    source = tmp_path / "source.jsonl"
    write_codex_log(source, FEATURE_TEXTS, cwd="/repos/alpha")
    invoke(capsys, "logs", "pick", "chosen", str(source), "--agent", "codex")
    first = invoke(capsys, "voice", "draft", "--set", "chosen", "--name", "terse")
    second = invoke(capsys, "voice", "draft", "--set", "chosen", "--name", "terse")
    assert first["path"] == str(workspace / "voices/terse.json")
    assert second["path"] == str(workspace / "voices/terse-2.json")
    assert (workspace / "voices/terse.json").is_file()


@pytest.mark.parametrize("name", ["../x", "/abs/path", "a/b"])
def test_voice_draft_rejects_names_that_are_not_catalog_names(
    logs_workspace, tmp_path, capsys, name
):
    workspace, _ = logs_workspace
    source = tmp_path / "source.jsonl"
    write_codex_log(source, FEATURE_TEXTS, cwd="/repos/alpha")
    invoke(capsys, "logs", "pick", "chosen", str(source), "--agent", "codex")
    assert main(["voice", "draft", "--set", "chosen", "--name", name, "--json"]) == 2
    message = json.loads(capsys.readouterr().err)["error"]["message"]
    assert message.startswith(f"Voice name {name!r} must start with a letter or digit")
    assert not (workspace / "voices").exists()


@pytest.mark.integration
@pytest.mark.parametrize("mode", ["ask", "auto"])
def test_voice_save_reports_its_draft_and_commits_it_only_in_auto_mode(
    logs_workspace, tmp_path, capsys, git_identity, mode
):
    workspace, _ = logs_workspace
    invoke(capsys, "init", str(workspace), "--git-commit", mode)
    source = tmp_path / "source.jsonl"
    write_codex_log(source, FEATURE_TEXTS, cwd="/repos/alpha")
    invoke(capsys, "logs", "pick", "chosen", str(source), "--agent", "codex")
    created = curate_voice(capsys, "chosen", "terse", 1)
    assert created["commit_paths"] == ["voices/terse.json"]
    log = subprocess.run(
        ["git", "log", "--format=%s"], cwd=workspace, capture_output=True, text=True, check=False
    )
    if mode == "auto":
        assert created["commit"]["state"] == "committed"
        assert log.stdout.splitlines() == ["voice: save terse", "workspace: initialize"]
    else:
        assert "commit" not in created
        assert log.stdout.splitlines() == ["workspace: initialize"]
