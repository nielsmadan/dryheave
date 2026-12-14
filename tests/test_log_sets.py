import json

import pytest
from pydantic import ValidationError

from conftest import FIXTURES, TRIAGED_TEXTS, synthetic_session
from dryheave.errors import ConflictError, InputError
from dryheave.log_catalog import read_catalog
from dryheave.log_sets import (
    EvidenceQuery,
    LogSetInputs,
    MetadataQuery,
    evidence_page,
    metadata_page,
    pick_logs,
    record_triage,
    triage_decision,
    triage_evidence,
)
from dryheave.logs.service import import_session
from dryheave.models import AgentKind, ObjectKind

FIXTURE = FIXTURES / "codex-recorded.jsonl"


def test_log_set_pins_ids_and_refuses_replacement_without_editing_sources(
    store, set_context, tmp_path
):
    root, log_set, session, _, _ = set_context
    source = tmp_path / "copy.jsonl"
    source.write_bytes(FIXTURE.read_bytes())
    before = source.read_bytes()
    imported = import_session(store, source, AgentKind.CODEX)
    store.set_alias("picked", imported)
    selected = pick_logs(
        store,
        root,
        "second",
        LogSetInputs(paths=(source,), sessions=("picked",), agent=AgentKind.CODEX),
        expected_revision=2,
    )
    assert selected.sets["second"].session_ids == (imported,)
    changed = store.put(ObjectKind.SESSION, session.model_copy(update={"source_id": "different"}))
    store.set_alias("picked", changed, replace=True)
    assert read_catalog(root).sets["second"].session_ids == (imported,)
    with pytest.raises(ConflictError, match="immutable"):
        pick_logs(store, root, "second", LogSetInputs(sessions=(changed,)), expected_revision=3)
    assert source.read_bytes() == before
    assert read_catalog(root).sets["chosen"] == log_set
    assert read_catalog(root).revision == 3


@pytest.mark.parametrize(
    "inputs",
    [
        LogSetInputs(),
        LogSetInputs(paths=(FIXTURE,)),
        LogSetInputs(sessions=("a" * 64,) * 25),
    ],
)
def test_log_set_requires_explicit_bounded_inputs(store, tmp_path, inputs):
    with pytest.raises(InputError):
        pick_logs(store, tmp_path, "test", inputs, expected_revision=0)
    assert read_catalog(tmp_path).revision == 0


def test_evidence_pages_actual_user_and_tool_context_with_clipping(store, set_context):
    _, log_set, session, _, suggestion = set_context
    page = evidence_page(
        store, log_set, suggestion.session_id, EvidenceQuery(kind="user", limit=1, text_limit=5)
    )
    assert page["events"][0]["text"] == "Add a"
    assert page["events"][0]["text_next_offset"] == 5
    assert page["next_offset"] == 1
    continuation = evidence_page(
        store,
        log_set,
        suggestion.session_id,
        EvidenceQuery(event_id=suggestion.start_event, text_offset=5),
    )
    assert continuation["events"][0]["text"] == " greeting command."
    tool = next(event for event in session.events if event.kind == "tool_call")
    page = evidence_page(
        store, log_set, suggestion.session_id, EvidenceQuery(event_id=tool.event_id, text_limit=3)
    )
    assert (
        page["events"][0]["tool_context"]
        == json.dumps(tool.data, ensure_ascii=False, sort_keys=True)[:3]
    )
    assert page["events"][0]["context_truncated"] is True
    assert (
        evidence_page(store, log_set, suggestion.session_id, EvidenceQuery(offset=100))["events"]
        == []
    )
    with pytest.raises(InputError, match="outside"):
        evidence_page(store, log_set, "a" * 64)
    with pytest.raises(InputError, match="No matching"):
        evidence_page(store, log_set, suggestion.session_id, EvidenceQuery(event_id="absent"))
    for value in ({"limit": 26}, {"offset": -1}, {"text_limit": 8001}, {"text_offset": -1}):
        with pytest.raises(ValidationError):
            EvidenceQuery(**value)


def test_metadata_pagination_preserves_large_values_and_targeted_keys(store, set_context):
    root, _, session, _, _ = set_context
    metadata = {
        "cwd": "/fixture/repository",
        "git": {"commit_hash": "a" * 40},
        "source": "λ" * 18000,
    }
    identifier = store.put(ObjectKind.SESSION, session.model_copy(update={"metadata": metadata}))
    log_set = pick_logs(
        store, root, "large", LogSetInputs(sessions=(identifier,)), expected_revision=2
    ).sets["large"]
    offset = 0
    parts = []
    while True:
        page = metadata_page(store, log_set, identifier, MetadataQuery(text_offset=offset))
        parts.append(page["metadata_json"])
        assert len(page["metadata_json"]) <= 4000
        assert page["text_offset"] == offset
        assert page["truncated"] is True
        if page["text_next_offset"] is None:
            break
        offset = page["text_next_offset"]
    assert json.loads("".join(parts)) == metadata
    assert page["text_characters"] == len("".join(parts))
    git = metadata_page(store, log_set, identifier, MetadataQuery(key="git"))
    assert json.loads(git["metadata_json"]) == metadata["git"]
    assert git["truncated"] is False
    assert git["text_next_offset"] is None
    past_end = metadata_page(store, log_set, identifier, MetadataQuery(text_offset=100000))
    assert past_end["metadata_json"] == ""
    assert past_end["text_next_offset"] is None
    assert past_end["truncated"] is True
    for value in ({"text_limit": 0}, {"text_limit": 8001}, {"text_offset": -1}):
        with pytest.raises(ValidationError):
            MetadataQuery(**value)


def triaged_log_set(store, root, name, sessions, *, expected_revision):
    return pick_logs(
        store,
        root,
        name,
        LogSetInputs(sessions=tuple(sessions)),
        expected_revision=expected_revision,
    ).sets[name]


def test_triage_decision_requires_the_grade_scale_of_its_own_kind():
    decision = triage_decision(
        "a" * 64, "bugfix", "hard", chosen=True, reason="A long debugging session."
    )
    assert decision.category == "bugfix_hard"
    assert triage_decision(
        "a" * 64, "config_change", None, chosen=False, reason="Config"
    ).category == ("config_change")
    with pytest.raises(InputError, match="easy/medium/hard"):
        triage_decision("a" * 64, "bugfix", "large", chosen=True, reason="Wrong scale.")
    with pytest.raises(InputError, match="needs --grade"):
        triage_decision("a" * 64, "feature", None, chosen=True, reason="No grade.")
    with pytest.raises(InputError, match="carries no grade"):
        triage_decision("a" * 64, "extraneous", "small", chosen=False, reason="Graded nothing.")


def test_triage_records_one_decision_per_session_at_a_checked_revision(store, tmp_path):
    root = tmp_path / "logs"
    root.mkdir()
    first = synthetic_session(store, list(TRIAGED_TEXTS), "/repos/alpha")
    second = synthetic_session(
        store, [("user", "Why does the parser drop the flag?")], "/repos/beta"
    )
    log_set = triaged_log_set(store, root, "work", (first, second), expected_revision=0)
    outside = synthetic_session(store, [("user", "Unrelated work.")])
    catalog = record_triage(
        store,
        root,
        "work",
        triage_decision(first, "feature", "medium", chosen=True, reason="A two-turn feature."),
        expected_revision=1,
    )
    assert catalog.triage["work"].set_id == log_set.identifier
    assert catalog.triage["work"].decisions[first].category == "feature_medium"
    catalog = record_triage(
        store,
        root,
        "work",
        triage_decision(first, "feature", "large", chosen=False, reason="Reread: far too broad."),
        expected_revision=2,
    )
    assert catalog.triage["work"].decisions[first].chosen is False
    assert catalog.triage["work"].decisions[first].grade == "large"
    with pytest.raises(ConflictError, match="expected 1"):
        record_triage(
            store,
            root,
            "work",
            triage_decision(second, "bugfix", "easy", chosen=True, reason="Short bug hunt."),
            expected_revision=1,
        )
    with pytest.raises(InputError, match="outside the set"):
        record_triage(
            store,
            root,
            "work",
            triage_decision(outside, "bugfix", "easy", chosen=True, reason="Not selected."),
            expected_revision=3,
        )
    assert list(read_catalog(root).triage["work"].decisions) == [first]
    assert read_catalog(root).revision == 3


def test_triage_evidence_reports_chosen_kinds_and_repository_spread(store, tmp_path):
    root = tmp_path / "logs"
    root.mkdir()
    feature = synthetic_session(store, list(TRIAGED_TEXTS), "/repos/alpha")
    bug = synthetic_session(store, [("user", "The parser drops the trailing flag.")])
    config = synthetic_session(store, [("user", "Bump the linter settings.")], "/repos/beta")
    untriaged = synthetic_session(
        store, [("user", "Anything else worth doing here?")], "/repos/beta"
    )
    log_set = triaged_log_set(
        store, root, "work", (feature, bug, config, untriaged), expected_revision=0
    )
    revision = 1
    for session_id, kind, grade, chosen, reason in (
        (feature, "feature", "medium", True, "A two-turn feature request."),
        (bug, "bugfix", "easy", True, "A short bug hunt with no recorded cwd."),
        (config, "config_change", None, False, "Only a settings edit; no conversation."),
    ):
        revision = record_triage(
            store,
            root,
            "work",
            triage_decision(session_id, kind, grade, chosen=chosen, reason=reason),
            expected_revision=revision,
        ).revision
    triage = triage_evidence(store, read_catalog(root), log_set)
    assert [item.session_id for item in triage.entries] == [
        item for item in log_set.session_ids if item != untriaged
    ]
    assert triage.untriaged == (untriaged,)
    assert {item.session_id: item.repository for item in triage.entries} == {
        feature: "/repos/alpha",
        bug: None,
        config: "/repos/beta",
    }
    variety = triage.variety
    assert (variety.sessions, variety.triaged, variety.untriaged) == (4, 3, 1)
    assert (variety.chosen, variety.rejected) == (2, 1)
    assert variety.kinds == {"feature_medium": 1, "bugfix_easy": 1}
    assert variety.repositories == {"/repos/alpha": 1}
    assert variety.unknown_repositories == 1
    assert variety.varied is True
    partial = triage_evidence(store, read_catalog(root), log_set, {feature: "/repos/gamma"})
    assert {item.session_id: item.repository for item in partial.entries} == {
        feature: "/repos/gamma",
        bug: None,
        config: "/repos/beta",
    }


def test_triage_evidence_calls_one_kind_or_one_repository_unvaried(store, tmp_path):
    root = tmp_path / "logs"
    root.mkdir()
    first = synthetic_session(store, list(TRIAGED_TEXTS), "/repos/alpha")
    second = synthetic_session(
        store, [("user", "Another bug in the same repository.")], "/repos/alpha"
    )
    log_set = triaged_log_set(store, root, "narrow", (first, second), expected_revision=0)
    revision = 1
    for session_id, kind in ((first, "bugfix"), (second, "bugfix")):
        revision = record_triage(
            store,
            root,
            "narrow",
            triage_decision(session_id, kind, "easy", chosen=True, reason="A short bug hunt."),
            expected_revision=revision,
        ).revision
    variety = triage_evidence(store, read_catalog(root), log_set).variety
    assert variety.kinds == {"bugfix_easy": 2}
    assert variety.repositories == {"/repos/alpha": 2}
    assert variety.varied is False
    revision = record_triage(
        store,
        root,
        "narrow",
        triage_decision(second, "feature", "small", chosen=True, reason="A small feature."),
        expected_revision=revision,
    ).revision
    variety = triage_evidence(store, read_catalog(root), log_set).variety
    assert variety.kinds == {"bugfix_easy": 1, "feature_small": 1}
    assert variety.repositories == {"/repos/alpha": 2}
    assert variety.varied is False
