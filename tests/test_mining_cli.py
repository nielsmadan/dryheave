import json
import shutil
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest

from conftest import fake_judge
from dryheave.case_file import Phase, read_case_folder, write_case_toml
from dryheave.cli import main
from dryheave.red_green import run_red_green
from dryheave.storage import ObjectStore
from dryheave.workspaces import initialize_workspace, initialized_workspace


@pytest.fixture
def authoring_workspace(tmp_path, monkeypatch, capsys):
    fixture = Path("tests/fixtures/codex-recorded.jsonl").absolute()
    runtime = (Path(".cache") / ("m" + uuid4().hex[:5])).absolute()
    workspace = tmp_path / "bench"
    initialize_workspace(workspace, runtime_root=runtime)
    nested = workspace / "nested"
    nested.mkdir()
    monkeypatch.chdir(nested)
    yield workspace, fixture
    shutil.rmtree(runtime)


def invoke(capsys, *arguments):
    assert main([*arguments, "--json"]) == 0
    captured = capsys.readouterr()
    return json.loads(captured.out)["data"]


PROBLEM_FREEZE = ("problem", "freeze", "mine", "greeting", "--expect-revision", "5")


def red_green_before_problem_freeze(capsys, workspace: Path, case_path: Path, voice: str) -> str:
    assert main([*PROBLEM_FREEZE, "--json"]) == 2
    refused = json.loads(capsys.readouterr().err)["error"]["message"]
    assert refused == (
        f"run case red-green {case_path.name} first: the case has no red/green check"
    )
    store = ObjectStore(initialized_workspace().path("store"))
    recipe, _ = fake_judge(workspace.parent, {"command": "unmet"})
    return run_red_green(store, case_path, {"my-voice": voice}, judge=recipe)


@pytest.mark.integration
@pytest.mark.parametrize("draft_directory", ["cases/greeting", "drafts"])
def test_selected_log_public_cli_voice_decision_validate_freeze(
    authoring_workspace, historical_repo, capsys, monkeypatch, draft_directory
):
    workspace, fixture = authoring_workspace
    source, starting, _, _ = historical_repo
    selected = invoke(capsys, "collect", "select", "chosen", str(fixture), "--agent", "codex")
    session_id = selected["selection"]["session_ids"][0]
    assert selected["revision"] == 1
    assert invoke(capsys, "collect", "selections")["selections"][0]["name"] == "chosen"
    summary = invoke(capsys, "collect", "selection", selected["id"])
    assert summary["sessions"][0]["id"] == session_id
    page = invoke(
        capsys,
        "collect",
        "evidence",
        "chosen",
        "--session",
        session_id,
        "--kind",
        "user",
        "--limit",
        "1",
    )
    user = page["events"][0]
    assert user["text"] == "Add a greeting command."
    request = invoke(
        capsys,
        "problem",
        "request",
        "Find one command fix",
        "--selection",
        "chosen",
        "--name",
        "mine",
        "--micro-bug",
    )
    assert request["target_maximum"] == 1
    assert request["request"]["description"] == "Find one command fix"
    assert invoke(capsys, "problem", "list")["requests"][0]["name"] == "mine"
    assert invoke(capsys, "problem", "inspect", request["id"])["revision"] == 2
    voice_path = Path(invoke(capsys, "voice", "draft", "--selection", "chosen")["path"])
    payload = json.loads(voice_path.read_text())
    payload["safety_review"] = (
        "Reviewed direct user wording, without hidden solutions or injected blocks."
    )
    payload.update(
        instructions="Use concise factual replies.",
        disclosure_policy="Disclose approved case facts only.",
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
    voice = invoke(capsys, "voice", "create", "my-voice", str(voice_path), "--expect-revision", "2")
    assert invoke(capsys, "voice", "list")["voices"][0]["voice_id"] == voice["id"]
    assert (
        invoke(capsys, "voice", "inspect", "my-voice")["voice"]["examples"][0]["excerpt"]
        == user["text"]
    )
    assert invoke(capsys, "voice", "inspect", "my-voice")["id"] == voice["id"]
    case_path = workspace / draft_directory
    invoke(
        capsys,
        "case",
        "draft",
        session_id,
        "--repo",
        str(source),
        "--commit",
        starting,
        "--start",
        user["event_id"],
        "--end",
        user["event_id"],
        "--out",
        str(case_path),
    )
    drafted = read_case_folder(case_path)
    assert drafted.case.voice == "my-voice"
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
    record = [
        "problem",
        "record",
        "mine",
        "greeting",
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
        "--starting-rationale",
        f"Fixture historical SHA {starting}",
        "--dirty-state",
        "clean",
        "--dirty-state-rationale",
        "Known clean fixture start",
        "--micro-bug-rationale",
        "One bounded CLI behavior",
        "--state",
        "drafted",
        "--draft",
        str(case_path),
    ]
    recorded = invoke(capsys, *record, "--expect-revision", "3")
    assert recorded["revision"] == 4
    assert recorded["request"]["decisions"]["greeting"]["draft_path"] == draft_directory
    validated = invoke(capsys, "problem", "validate", "mine", "greeting", "--expect-revision", "4")
    assert validated["valid"] is True
    assert validated["next"] == (
        f"Check red/green before freezing with case red-green {draft_directory} "
        "--judge MODEL[@EFFORT]. Then freeze with problem freeze mine greeting "
        "--expect-revision 5."
    )
    checked = red_green_before_problem_freeze(capsys, workspace, case_path, voice["id"])
    frozen = invoke(capsys, *PROBLEM_FREEZE)
    assert frozen["decision"]["state"] == "frozen"
    assert frozen["commit_paths"] == [
        f"{draft_directory}/case.toml",
        f"{draft_directory}/source.json",
    ]
    assert "commit_paths" not in validated
    aliases = invoke(capsys, "store", "alias", "list")["aliases"]
    assert invoke(capsys, "case", "inspect", frozen["id"])["case"]["red_green_id"] == checked
    assert frozen["next"] == "Use the case in an experiment and pilot it before benchmark spend."
    if draft_directory == "cases/greeting":
        assert frozen["alias"] == "greeting"
        assert aliases == {
            "greeting": frozen["id"],
            "red-green/greeting": checked,
            "voice/my-voice": voice["id"],
        }
    else:
        assert "alias" not in frozen
        assert aliases == {"red-green/drafts": checked, "voice/my-voice": voice["id"]}
    assert invoke(capsys, "case", "inspect", frozen["id"])["case"]["voice_id"] == voice["id"]
    outside = ("--store", str(initialized_workspace().path("store")), "case", "freeze")
    monkeypatch.chdir(workspace.parent)
    assert invoke(capsys, *outside, str(case_path))["id"] == frozen["id"]
    monkeypatch.chdir(workspace)
    gap = invoke(
        capsys,
        "problem",
        "gap",
        "mine",
        "Only the command category is supported.",
        "--expect-revision",
        "6",
    )
    assert gap["request"]["gaps"] == ["Only the command category is supported."]


def test_cli_errors_preserve_catalog_and_existing_files(authoring_workspace, capsys):
    workspace, fixture = authoring_workspace
    assert main(["collect", "select", "chosen", str(fixture), "--json"]) == 2
    assert "require --agent" in json.loads(capsys.readouterr().err)["error"]["message"]
    selected = invoke(capsys, "collect", "select", "chosen", str(fixture), "--agent", "codex")
    session_id = selected["selection"]["session_ids"][0]
    path = workspace / ".dryheave/authoring/catalog.json"
    before = path.read_bytes()
    assert main(["collect", "select", "chosen", "--session", session_id, "--json"]) == 1
    assert "immutable" in json.loads(capsys.readouterr().err)["error"]["message"]
    assert path.read_bytes() == before
    request = invoke(capsys, "problem", "request", "--selection", "chosen")
    assert request["target_maximum"] == 6
    assert request["request"]["description"] == ""
    before = path.read_bytes()
    assert (
        main(["problem", "gap", request["id"], "Coverage gap", "--expect-revision", "1", "--json"])
        == 1
    )
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "conflict"
    assert path.read_bytes() == before
    voice = invoke(capsys, "voice", "draft", "--selection", "chosen")
    draft = Path(voice["path"])
    before = draft.read_bytes()
    assert main(["voice", "draft", "--selection", "chosen", "--out", str(draft), "--json"]) == 1
    capsys.readouterr()
    assert draft.read_bytes() == before
    assert main(["voice", "create", "empty", str(draft), "--expect-revision", "2", "--json"]) == 2
    assert "Record a safety_review" in json.loads(capsys.readouterr().err)["error"]["message"]


def test_voice_defaults_to_one_default_name_and_reports_computed_evidence(
    authoring_workspace, capsys
):
    _, fixture = authoring_workspace
    selected = invoke(capsys, "collect", "select", "chosen", str(fixture), "--agent", "codex")
    session_id = selected["selection"]["session_ids"][0]
    page = invoke(
        capsys, "collect", "evidence", "chosen", "--session", session_id, "--kind", "user"
    )
    user = page["events"][0]
    drafted = invoke(capsys, "voice", "draft", "--selection", "chosen")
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
    assert (payload["name"], payload["set_id"]) == ("default", drafted["selection_id"])
    payload["safety_review"] = "Reviewed direct user wording without injected blocks."
    payload.update(
        instructions="Use concise factual replies.",
        disclosure_policy="Disclose approved case facts only.",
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
    created = invoke(capsys, "voice", "create", str(path), "--expect-revision", "1")
    assert created["name"] == "default"
    assert created["alias"] == "voice/default"
    assert created["evidence"] == evidence
    assert created["warnings"] == drafted["warnings"]
    inspected = invoke(capsys, "voice", "inspect", "default")
    assert inspected["evidence"] == evidence
    assert inspected["voice"]["name"] == "default"
    assert invoke(capsys, "voice", "list")["voices"][0]["name"] == "default"
    assert main(["voice", "draft", "--selection", "chosen", "--json"]) == 2
    assert "name this voice explicitly" in json.loads(capsys.readouterr().err)["error"]["message"]
    assert main(["voice", "create", str(path), "--expect-revision", "2", "--json"]) == 1
    assert "Voice name already exists" in json.loads(capsys.readouterr().err)["error"]["message"]
    named = invoke(capsys, "voice", "draft", "--selection", "chosen", "--name", "second")
    assert named["name"] == "second"
    assert named["evidence"] == evidence
    path = Path(named["path"])
    payload["name"] = "second"
    path.write_text(json.dumps(payload))
    again = invoke(capsys, "voice", "create", "second", str(path), "--expect-revision", "2")
    assert again["name"] == "second"
    assert again["evidence"]["sufficient"] is False
    assert {item["name"] for item in invoke(capsys, "voice", "list")["voices"]} == {
        "default",
        "second",
    }
    assert main(["voice", "draft", "--selection", "chosen", "--name", "second", "--json"]) != 0
    error = json.loads(capsys.readouterr().err)["error"]
    assert (error["code"], error["message"]) == (
        "conflict",
        "A voice named 'second' already exists; choose another --name.",
    )


def test_selection_commands_require_initialized_workspace(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["collect", "selections", "--json"]) == 2
    assert "init first" in json.loads(capsys.readouterr().err)["error"]["message"]


def test_cli_recovers_starting_only_in_selected_session_metadata(authoring_workspace, capsys):
    _, fixture = authoring_workspace
    selected = invoke(
        capsys,
        "collect",
        "select",
        "starting",
        str(fixture.with_name("codex-starting-metadata.jsonl")),
        "--agent",
        "codex",
    )
    session_id = selected["selection"]["session_ids"][0]
    summary = invoke(capsys, "collect", "selection", "starting")
    assert summary["sessions"][0]["metadata_command"] == (
        f"dryheave collect metadata {selected['id']} --session {session_id} --json"
    )
    events = invoke(capsys, "collect", "evidence", "starting", "--session", session_id)
    assert [(item["kind"], item["text"]) for item in events["events"]] == [
        ("user", "Fix the greeting command for empty names.")
    ]
    arguments = ["collect", "metadata", "starting", "--session", session_id]
    metadata = invoke(capsys, *arguments)
    decoded = json.loads(metadata["metadata_json"])
    assert decoded["cwd"] == "/fixture/historical-repository"
    assert decoded["git"]["commit_hash"] == "0123456789abcdef0123456789abcdef01234567"
    assert metadata["truncated"] is False
    assert invoke(capsys, "collect", "show", session_id)["session"]["metadata"] == decoded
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
    other = invoke(capsys, "collect", "select", "other", str(fixture), "--agent", "codex")
    outside = other["selection"]["session_ids"][0]
    assert main(["collect", "metadata", "starting", "--session", outside, "--json"]) == 2
    assert "outside" in json.loads(capsys.readouterr().err)["error"]["message"]


@pytest.mark.parametrize("link_kind", ["file", "directory", "parent_traversal"])
def test_cli_refuses_symlink_draft_paths_without_changing_request(
    authoring_workspace, capsys, link_kind
):
    workspace, fixture = authoring_workspace
    selected = invoke(capsys, "collect", "select", "chosen", str(fixture), "--agent", "codex")
    session_id = selected["selection"]["session_ids"][0]
    user = invoke(
        capsys, "collect", "evidence", "chosen", "--session", session_id, "--kind", "user"
    )["events"][0]
    request = invoke(capsys, "problem", "request", "--selection", "chosen", "--name", "mine")
    drafts = workspace / "drafts"
    drafts.mkdir()
    draft = drafts / "case.json"
    draft.write_text("{}")
    if link_kind == "file":
        reference = drafts / "linked.json"
        reference.symlink_to(draft)
    else:
        linked = workspace / "linked"
        linked.symlink_to(drafts, target_is_directory=True)
        reference = (
            linked / "case.json"
            if link_kind == "directory"
            else linked / ".." / "drafts" / "case.json"
        )
    arguments = [
        "problem",
        "record",
        "mine",
        "candidate",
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
        "Explicit request",
        "--boundary-rationale",
        "One request",
        "--starting-rationale",
        "Fixture starting",
        "--dirty-state",
        "clean",
        "--dirty-state-rationale",
        "Known fixture state",
        "--state",
        "drafted",
        "--draft",
        str(reference),
        "--expect-revision",
        str(request["revision"]),
        "--json",
    ]
    assert main(arguments) == 2
    assert "symlink" in json.loads(capsys.readouterr().err)["error"]["message"]
    assert invoke(capsys, "problem", "inspect", "mine") == request


def write_codex_log(path: Path, texts: tuple[str, ...], cwd: str | None = None) -> None:
    header = (
        json.dumps({"type": "session_meta", "payload": {"id": path.stem, "cwd": cwd}}) + "\n"
        if cwd is not None
        else ""
    )
    path.write_text(
        header
        + "".join(
            json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": text}})
            + "\n"
            for text in texts
        )
    )


def test_voice_draft_reports_per_session_coverage_and_asks_for_more_sessions(
    authoring_workspace, tmp_path, capsys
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
    selected = invoke(
        capsys, "collect", "select", "varied", str(rich), str(filler), "--agent", "codex"
    )
    assert len(selected["selection"]["session_ids"]) == 2
    drafted = invoke(capsys, "voice", "draft", "--selection", "varied")
    evidence = drafted["evidence"]
    assert evidence["genuine"] == 3
    assert [item["session_id"] for item in evidence["sessions"]] == selected["selection"][
        "session_ids"
    ]
    breakdown = {item["session_id"]: item for item in evidence["sessions"]}
    assert sorted(item["genuine"] for item in breakdown.values()) == [1, 2]
    assert sorted(item["genuine_characters"] for item in breakdown.values()) == [8, 126]
    assert sum(item["harness_injected"] for item in breakdown.values()) == 1
    assert len(drafted["warnings"]) == 2
    warning = drafted["warnings"][0]
    assert "Genuine messages per selected session (2 selected)" in warning
    assert all(f"{identifier}: " in warning for identifier in breakdown)
    assert "collect select NAME FILE [FILE ...] --agent AGENT" in warning
    assert "Untriaged sessions: 2 of 2" in drafted["warnings"][1]


def test_voice_draft_warns_when_candidates_were_left_out(authoring_workspace, tmp_path, capsys):
    log = tmp_path / "many.jsonl"
    write_codex_log(log, tuple(f"Please handle case number {number}." for number in range(300)))
    invoke(capsys, "collect", "select", "many", str(log), "--agent", "codex")
    drafted = invoke(capsys, "voice", "draft", "--selection", "many")
    assert drafted["evidence"]["truncated"] is True
    assert drafted["evidence"]["omitted_candidates"] == 44
    assert (
        "Evidence lists 256 of 300 genuine candidates; 44 were left out" in drafted["warnings"][0]
    )


def test_voice_draft_does_not_warn_about_candidates_when_only_exclusions_are_cut(
    authoring_workspace, tmp_path, capsys
):
    log = tmp_path / "noisy.jsonl"
    texts = tuple(f"Please handle case number {number}." for number in range(127)) + tuple(
        f"<system-reminder>noise {number}</system-reminder>" for number in range(100)
    )
    write_codex_log(log, texts)
    invoke(capsys, "collect", "select", "noisy", str(log), "--agent", "codex")
    drafted = invoke(capsys, "voice", "draft", "--selection", "noisy")
    assert drafted["evidence"]["omitted_candidates"] == 0
    assert not any("were left out" in warning for warning in drafted["warnings"])


FEATURE_TEXTS = (
    "Can you add a greeting command that takes a name and prints it back?",
    "I want the empty name case handled too, and a test for it.",
)
BUGFIX_TEXTS = (
    "The parser drops the trailing flag; can you work out why?",
    "Yes, the second one, and keep the fix small.",
)


def curate_voice(capsys, selection: str, name: str, revision: int) -> dict:
    drafted = invoke(capsys, "voice", "draft", "--selection", selection, "--name", name)
    candidate = drafted["evidence"]["candidates"][0]
    page = invoke(
        capsys,
        "collect",
        "evidence",
        selection,
        "--session",
        candidate["session_id"],
        "--event",
        candidate["event_id"],
    )
    path = Path(drafted["path"])
    payload = json.loads(path.read_text())
    payload["safety_review"] = "Reviewed direct user wording without injected blocks."
    payload.update(
        instructions="Use concise factual replies.",
        disclosure_policy="Disclose approved case facts only.",
        unknown_answer_policy="Say when unknown.",
        reviewed_agent_safe=True,
        examples=[
            {
                "session_id": candidate["session_id"],
                "event_id": candidate["event_id"],
                "visibility": "agent",
                "excerpt": page["events"][0]["text"],
            }
        ],
    )
    path.write_text(json.dumps(payload))
    return invoke(capsys, "voice", "create", name, str(path), "--expect-revision", str(revision))


def test_collect_triage_records_the_sampling_frame_against_a_checked_revision(
    authoring_workspace, tmp_path, capsys
):
    feature = tmp_path / "feature.jsonl"
    bug = tmp_path / "bug.jsonl"
    write_codex_log(feature, FEATURE_TEXTS, cwd="/repos/alpha")
    write_codex_log(bug, BUGFIX_TEXTS, cwd="/repos/beta")
    selected = invoke(
        capsys, "collect", "select", "varied", str(feature), str(bug), "--agent", "codex"
    )
    first, second = selected["selection"]["session_ids"]
    summary = invoke(capsys, "collect", "selection", "varied")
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
        "collect",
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
        "collect",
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
        "collect",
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
    assert invoke(capsys, "voice", "inspect", "balanced")["triage"] == created["triage"]


def test_voice_create_warns_about_untriaged_sessions_and_a_narrow_chosen_set(
    authoring_workspace, tmp_path, capsys
):
    first = tmp_path / "first.jsonl"
    second = tmp_path / "second.jsonl"
    write_codex_log(first, FEATURE_TEXTS, cwd="/repos/alpha")
    write_codex_log(second, BUGFIX_TEXTS, cwd="/repos/alpha")
    invoke(capsys, "collect", "select", "narrow", str(first), str(second), "--agent", "codex")
    untriaged = curate_voice(capsys, "narrow", "untriaged", 1)
    assert untriaged["triage"]["variety"]["untriaged"] == 2
    assert len(untriaged["warnings"]) == 2
    assert "below threshold" in untriaged["warnings"][0]
    assert "Untriaged sessions: 2 of 2" in untriaged["warnings"][1]
    assert "collect triage SELECTION" in untriaged["warnings"][1]
    assert invoke(capsys, "voice", "inspect", "untriaged")["warnings"] == untriaged["warnings"]
    revision = untriaged["revision"]
    for identifier in invoke(capsys, "collect", "selection", "narrow")["selection"]["session_ids"]:
        revision = invoke(
            capsys,
            "collect",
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
    assert invoke(capsys, "voice", "inspect", "one-kind")["warnings"] == narrow["warnings"]


def test_voice_delete_frees_the_name_and_alias_and_keeps_the_frozen_voice(
    authoring_workspace, tmp_path, capsys
):
    source = tmp_path / "source.jsonl"
    write_codex_log(source, FEATURE_TEXTS, cwd="/repos/alpha")
    invoke(capsys, "collect", "select", "chosen", str(source), "--agent", "codex")
    created = curate_voice(capsys, "chosen", "mistake", 1)
    assert main(["voice", "delete", "absent", "--expect-revision", "2", "--json"]) == 2
    assert "Unknown voice" in json.loads(capsys.readouterr().err)["error"]["message"]
    assert main(["voice", "delete", "mistake", "--expect-revision", "1", "--json"]) == 1
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "conflict"
    assert invoke(capsys, "voice", "list")["voices"][0]["name"] == "mistake"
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
    assert invoke(capsys, "store", "alias", "list")["aliases"] == {}
    assert invoke(capsys, "voice", "list")["voices"] == []
    assert main(["voice", "inspect", "mistake", "--json"]) == 2
    assert "Unknown voice" in json.loads(capsys.readouterr().err)["error"]["message"]
    assert invoke(capsys, "store", "inspect", created["id"])["manifest"]["kind"] == "voice"
    again = curate_voice(capsys, "chosen", "mistake", 3)
    assert again["id"] == created["id"]
    assert invoke(capsys, "voice", "list")["voices"][0]["name"] == "mistake"


def test_voice_drafts_land_in_the_voices_folder_without_overwriting_earlier_ones(
    authoring_workspace, tmp_path, capsys
):
    workspace, _ = authoring_workspace
    source = tmp_path / "source.jsonl"
    write_codex_log(source, FEATURE_TEXTS, cwd="/repos/alpha")
    invoke(capsys, "collect", "select", "chosen", str(source), "--agent", "codex")
    first = invoke(capsys, "voice", "draft", "--selection", "chosen", "--name", "terse")
    second = invoke(capsys, "voice", "draft", "--selection", "chosen", "--name", "terse")
    assert first["path"] == str(workspace / "voices/terse.json")
    assert second["path"] == str(workspace / "voices/terse-2.json")
    assert (workspace / "voices/terse.json").is_file()


@pytest.mark.parametrize("name", ["../x", "/abs/path", "a/b"])
def test_voice_draft_rejects_names_that_are_not_catalog_names(
    authoring_workspace, tmp_path, capsys, name
):
    workspace, _ = authoring_workspace
    source = tmp_path / "source.jsonl"
    write_codex_log(source, FEATURE_TEXTS, cwd="/repos/alpha")
    invoke(capsys, "collect", "select", "chosen", str(source), "--agent", "codex")
    assert main(["voice", "draft", "--selection", "chosen", "--name", name, "--json"]) == 2
    assert "Invalid voice name" in json.loads(capsys.readouterr().err)["error"]["message"]
    assert not (workspace / "voices").exists()


@pytest.mark.integration
@pytest.mark.parametrize("mode", ["ask", "auto"])
def test_voice_create_reports_its_draft_and_commits_it_only_in_auto_mode(
    authoring_workspace, tmp_path, capsys, git_identity, mode
):
    workspace, _ = authoring_workspace
    invoke(capsys, "init", str(workspace), "--git-commit", mode)
    source = tmp_path / "source.jsonl"
    write_codex_log(source, FEATURE_TEXTS, cwd="/repos/alpha")
    invoke(capsys, "collect", "select", "chosen", str(source), "--agent", "codex")
    created = curate_voice(capsys, "chosen", "terse", 1)
    assert created["commit_paths"] == ["voices/terse.json"]
    log = subprocess.run(
        ["git", "log", "--format=%s"], cwd=workspace, capture_output=True, text=True, check=False
    )
    if mode == "auto":
        assert created["commit"]["state"] == "committed"
        assert log.stdout.splitlines() == ["voice: create terse", "workspace: initialize"]
    else:
        assert "commit" not in created
        assert log.stdout.splitlines() == ["workspace: initialize"]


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
    from dryheave.case_file import CaseFile
    from dryheave.mining_cli import red_green_next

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
