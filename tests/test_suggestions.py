import json

import pytest

from dryheave.case_file import Phase, read_case_folder, write_case_toml
from dryheave.cases import load_frozen_case
from dryheave.errors import ConflictError, InputError
from dryheave.log_catalog import read_catalog, voice_ids
from dryheave.red_green import case_name, freeze_case, run_red_green
from dryheave.suggestions import (
    accept_suggestion,
    mark_suggestion_frozen,
    record_suggestion,
    reject_suggestion,
    request_suggestions,
)
from dryheave.voice_evidence import save_voice


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ("source", "outside the set"),
        ("boundary", "event range is invalid"),
        ("reversed", "event range is invalid"),
        ("assistant", "must start with an actual user message"),
        ("evidence_range", "must belong to its session and event range"),
        ("blank_excerpt", "requires a nonempty actual user excerpt"),
        ("evidence_text", "does not match source event"),
    ],
)
def test_suggestions_reject_inconsistent_membership_and_ranges(store, set_context, fault, message):
    root, _, session, _, suggestion = set_context
    evidence = suggestion.evidence[0]
    if fault == "source":
        suggestion = suggestion.model_copy(update={"session_id": "a" * 64})
    elif fault == "boundary":
        suggestion = suggestion.model_copy(update={"end_event": "absent"})
    elif fault == "reversed":
        suggestion = suggestion.model_copy(
            update={"start_event": suggestion.end_event, "end_event": suggestion.start_event}
        )
    elif fault == "assistant":
        event = next(event for event in session.events if event.kind == "assistant")
        suggestion = suggestion.model_copy(update={"start_event": event.event_id})
    elif fault == "evidence_range":
        suggestion = suggestion.model_copy(
            update={
                "end_event": suggestion.start_event,
                "evidence": (
                    evidence.model_copy(update={"event_id": session.events[-1].event_id}),
                ),
            }
        )
    elif fault == "blank_excerpt":
        suggestion = suggestion.model_copy(
            update={"evidence": (evidence.model_copy(update={"excerpt": " "}),)}
        )
    else:
        suggestion = suggestion.model_copy(
            update={"evidence": (evidence.model_copy(update={"excerpt": "invented"}),)}
        )
    with pytest.raises(InputError, match=message):
        record_suggestion(store, root, suggestion, expected_revision=2)
    assert read_catalog(root).suggestions == {}


def test_a_rejected_suggestion_keeps_its_reason_and_can_be_recorded_again(store, set_context):
    root, _, _, _, suggestion = set_context
    catalog = record_suggestion(store, root, suggestion, expected_revision=2)
    assert catalog.suggestions["greeting"].state == "recorded"
    assert catalog.requests["tasks"].target_maximum == 6
    catalog = reject_suggestion(
        root, "greeting", "Cannot recover the starting commit.", expected_revision=3
    )
    rejected = catalog.suggestions["greeting"]
    assert (rejected.state, rejected.rejection) == (
        "rejected",
        "Cannot recover the starting commit.",
    )
    catalog = record_suggestion(store, root, suggestion, expected_revision=4)
    assert (catalog.suggestions["greeting"].state, catalog.revision) == ("recorded", 5)


def test_requests_and_suggestions_need_distinct_known_names(store, set_context):
    root, _, _, _, suggestion = set_context
    with pytest.raises(ConflictError, match="Request name already exists"):
        request_suggestions(root, "tasks", "chosen", "", micro_bug=False, expected_revision=2)
    with pytest.raises(ConflictError, match="A request already has this name"):
        record_suggestion(
            store, root, suggestion.model_copy(update={"name": "tasks"}), expected_revision=2
        )
    with pytest.raises(InputError, match="Unknown request"):
        record_suggestion(
            store, root, suggestion.model_copy(update={"request": "absent"}), expected_revision=2
        )
    with pytest.raises(InputError, match="Unknown suggestion"):
        reject_suggestion(root, "absent", "Not found.", expected_revision=2)
    assert read_catalog(root).revision == 2


@pytest.fixture
def recorded(store, historical_repo, set_context, tmp_path):
    root, _, _, voice, suggestion = set_context
    source, starting, _, _ = historical_repo
    save_voice(store, root, voice, expected_revision=2)
    suggestion = suggestion.model_copy(
        update={
            "repository": str(source),
            "starting_commit": starting,
            "starting_rationale": f"Fixture starting commit {starting}.",
            "dirty_state": "clean",
            "dirty_state_rationale": "Fixture starting commit has no initial patch.",
        }
    )
    record_suggestion(store, root, suggestion, expected_revision=3)
    workspace = tmp_path / "ws"
    return root, suggestion, workspace


def accept(store, root, workspace, name="greeting", revision=4):
    return accept_suggestion(
        store,
        root,
        name,
        voice="voice",
        cases_dir=workspace / "cases",
        workspace_root=workspace,
        expected_revision=revision,
    )


@pytest.mark.integration
def test_accept_writes_an_unfrozen_case_folder_from_the_starting_snapshot(store, recorded):
    root, suggestion, workspace = recorded
    catalog = accept(store, root, workspace)
    accepted = catalog.suggestions["greeting"]
    assert (accepted.state, accepted.case_path, accepted.case_id) == (
        "accepted",
        "cases/greeting",
        None,
    )
    folder = read_case_folder(workspace / "cases/greeting")
    assert (folder.source.session, folder.source.from_event, folder.source.to_event) == (
        suggestion.session_id,
        suggestion.start_event,
        suggestion.end_event,
    )
    assert folder.case.start.starting_commit == suggestion.starting_commit[:40]
    assert folder.case.voice == "voice"
    assert folder.case.phase == ()
    with pytest.raises(ConflictError, match="only a recorded suggestion"):
        accept(store, root, workspace, revision=5)
    with pytest.raises(ConflictError, match="accepted as cases/greeting"):
        record_suggestion(store, root, suggestion, expected_revision=5)
    with pytest.raises(ConflictError, match="accepted as cases/greeting"):
        reject_suggestion(root, "greeting", "Changed my mind.", expected_revision=5)
    assert read_catalog(root).revision == 5


@pytest.mark.integration
def test_freezing_the_accepted_folder_marks_the_suggestion_frozen(store, recorded):
    root, _, workspace = recorded
    accept(store, root, workspace)
    target = workspace / "cases/greeting"
    drafted = read_case_folder(target)
    phase = Phase.model_validate_json(
        json.dumps(
            {
                "name": "fix",
                "criterion": [
                    {
                        "id": "check",
                        "must": True,
                        "user_knows": "Greet with a comma and keep the name.",
                        "verifier": {
                            "script": "graders/hidden.py",
                            "run": ["python3", "{script}"],
                            "pass_marker": "fixture verifier",
                        },
                    }
                ],
            }
        )
    )
    (target / "case.toml").write_text(
        write_case_toml(drafted.case.model_copy(update={"phase": (phase,)}))
    )
    (target / "source.json").write_text(
        drafted.source.model_copy(update={"written_by_hand": ("check",)}).model_dump_json()
    )
    (target / "graders").mkdir()
    (target / "graders/hidden.py").write_text('print("fixture verifier")\n')
    voices = voice_ids(read_catalog(root))
    checked = run_red_green(store, target, voices, inherited={})
    identifier = freeze_case(store, target, voices, name=case_name(target))
    assert mark_suggestion_frozen(root, "cases/other", identifier) is None
    assert mark_suggestion_frozen(root, "cases/greeting", identifier) == "greeting"
    frozen = read_catalog(root).suggestions["greeting"]
    assert (frozen.state, frozen.case_id) == ("frozen", identifier)
    assert load_frozen_case(store, identifier).red_green_id == checked


@pytest.mark.integration
@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ("dirty", "Resolve the historical dirty state"),
        ("patch", "Dirty-state decision must match"),
        ("micro", "Micro-bug requests require"),
        ("folder", "already exists"),
    ],
)
def test_accept_requires_a_known_dirty_state_scope_and_a_free_folder(
    store, recorded, fault, message
):
    root, suggestion, workspace = recorded
    name, revision = "greeting", 4
    if fault in {"dirty", "patch"}:
        dirty = "unknown" if fault == "dirty" else "patch"
        record_suggestion(
            store, root, suggestion.model_copy(update={"dirty_state": dirty}), expected_revision=4
        )
        revision = 5
    elif fault == "micro":
        request_suggestions(root, "micro", "chosen", "", micro_bug=True, expected_revision=4)
        record_suggestion(
            store,
            root,
            suggestion.model_copy(update={"name": "small", "request": "micro"}),
            expected_revision=5,
        )
        name, revision = "small", 6
    else:
        (workspace / "cases/greeting").mkdir(parents=True)
    with pytest.raises((InputError, ConflictError), match=message):
        accept(store, root, workspace, name=name, revision=revision)
    assert read_catalog(root).suggestions[name].state == "recorded"
    assert read_catalog(root).revision == revision
    assert not (workspace / "cases" / name / "case.toml").exists()


@pytest.mark.integration
def test_a_micro_bug_request_accepts_only_one_suggestion(store, recorded):
    root, suggestion, workspace = recorded
    request_suggestions(root, "micro", "chosen", "", micro_bug=True, expected_revision=4)
    revision = 5
    for name in ("first", "second"):
        record_suggestion(
            store,
            root,
            suggestion.model_copy(
                update={
                    "name": name,
                    "request": "micro",
                    "micro_bug_rationale": "A single bounded command behavior.",
                }
            ),
            expected_revision=revision,
        )
        revision += 1
    accept(store, root, workspace, name="first", revision=revision)
    with pytest.raises(ConflictError, match="its maximum"):
        accept(store, root, workspace, name="second", revision=revision + 1)
    assert read_catalog(root).suggestions["second"].state == "recorded"
