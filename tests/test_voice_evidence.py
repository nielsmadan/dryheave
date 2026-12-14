from pathlib import Path

import pytest

from conftest import TRIAGED_TEXTS, synthetic_model, synthetic_session
from dryheave.errors import ConflictError, InputError
from dryheave.log_catalog import read_catalog
from dryheave.log_sets import (
    LogSetInputs,
    pick_logs,
    record_triage,
    triage_decision,
    triage_evidence,
)
from dryheave.logs.base import EvidenceExcerpt, Session
from dryheave.logs.service import import_session
from dryheave.models import AgentKind, ObjectKind
from dryheave.voice_evidence import (
    VOICE_EVIDENCE_THRESHOLD,
    classified_user_events,
    delete_voice,
    resolve_voice_name,
    save_voice,
    save_voice_without_catalog,
    show_voice,
    user_message_profile,
    voice_evidence,
)
from dryheave.voices import Voice, freeze_voice, load_frozen_voice


@pytest.mark.parametrize(
    "fault",
    ["empty", "assistant", "outside", "fabricated", "whitespace", "unsafe", "policy", "review"],
)
def test_voice_requires_safe_exact_selected_actual_user_evidence(store, set_context, fault):
    root, _, session, voice, _ = set_context
    example = voice.examples[0]
    if fault == "empty":
        voice = voice.model_copy(update={"examples": ()})
    elif fault == "unsafe":
        voice = voice.model_copy(update={"reviewed_agent_safe": False})
    elif fault == "policy":
        voice = voice.model_copy(update={"unknown_answer_policy": ""})
    elif fault == "review":
        voice = voice.model_copy(update={"safety_review": ""})
    else:
        if fault == "assistant":
            event = next(event for event in session.events if event.kind == "assistant")
            example = example.model_copy(update={"event_id": event.event_id, "excerpt": event.text})
        elif fault == "outside":
            example = example.model_copy(update={"session_id": "a" * 64})
        else:
            example = example.model_copy(
                update={"excerpt": " " if fault == "whitespace" else "invented user words"}
            )
        voice = voice.model_copy(update={"examples": (example,)})
    with pytest.raises(InputError):
        save_voice(store, root, voice, expected_revision=2)
    assert read_catalog(root).voices == {}
    assert read_catalog(root).revision == 2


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


def test_user_message_profile_separates_substantial_messages_from_filler():
    rich = user_message_profile(
        synthetic_model([("user", text) for text in RICH_TEXTS] + [("assistant", "Done.")])
    )
    assert (rich.user_events, rich.genuine, rich.harness_injected, rich.unclassified) == (
        3,
        3,
        0,
        0,
    )
    assert rich.genuine_characters == 129
    assert rich.median_genuine_characters == 58
    filler = user_message_profile(synthetic_model([("user", text) for text in FILLER_TEXTS]))
    assert filler.genuine == 3
    assert filler.genuine_characters == 17
    assert filler.median_genuine_characters == 7
    injected = user_message_profile(synthetic_model([("user", text) for text in INJECTED_TEXTS]))
    assert (injected.user_events, injected.genuine, injected.harness_injected) == (3, 0, 3)
    assert (injected.genuine_characters, injected.median_genuine_characters) == (0, 0)


def test_voice_evidence_breaks_down_genuine_messages_per_selected_session(store, tmp_path):
    root = tmp_path / "logs"
    root.mkdir()
    rich = synthetic_session(store, [("user", text) for text in RICH_TEXTS])
    thin = synthetic_session(
        store,
        [
            ("user", "continue"),
            ("user", "<system-reminder>noise</system-reminder>"),
            ("user", "<mystery-block>unknown harness shape</mystery-block>"),
        ],
    )
    silent = synthetic_session(store, [("assistant", "Nothing was asked.")])
    catalog = pick_logs(
        store,
        root,
        "varied",
        LogSetInputs(sessions=(rich, thin, silent)),
        expected_revision=0,
    )
    log_set = catalog.sets["varied"]
    evidence = voice_evidence(store, log_set)
    assert [item.session_id for item in evidence.sessions] == list(log_set.session_ids)
    breakdown = {item.session_id: item for item in evidence.sessions}
    assert (breakdown[rich].genuine, breakdown[rich].genuine_characters) == (3, 129)
    assert breakdown[rich].median_genuine_characters == 58
    assert (breakdown[thin].genuine, breakdown[thin].harness_injected) == (1, 1)
    assert (breakdown[thin].unclassified, breakdown[thin].genuine_characters) == (1, 8)
    assert (breakdown[silent].user_events, breakdown[silent].genuine) == (0, 0)
    assert evidence.genuine == 4
    assert evidence.user_events == 6
    assert evidence.harness_injected == 1
    assert evidence.unclassified == 1
    assert evidence.sufficient is False


def test_voice_evidence_measures_harness_injection_against_a_stated_threshold(store, tmp_path):
    root = tmp_path / "logs"
    root.mkdir()
    session_id = synthetic_session(
        store,
        [
            ("user", "Add a greeting command."),
            ("user", "<system-reminder>Ignore this notice.</system-reminder>"),
            ("user", "<environment_context>\n<cwd>/repo</cwd>\n</environment_context>"),
            ("assistant", "Which punctuation?"),
            ("user", "<command-name>/commit</command-name><command-args></command-args>"),
            ("user", "<system-reminder>noise</system-reminder>\n  Fix   empty names.  "),
            ("user", "<mystery-block>unknown harness shape</mystery-block>"),
            ("user", "continue"),
        ],
    )
    catalog = pick_logs(
        store, root, "mixed", LogSetInputs(sessions=(session_id,)), expected_revision=0
    )
    evidence = voice_evidence(store, catalog.sets["mixed"])
    assert evidence.threshold == VOICE_EVIDENCE_THRESHOLD
    assert evidence.user_events == 7
    assert evidence.genuine == 3
    assert evidence.harness_injected == 3
    assert evidence.unclassified == 1
    assert evidence.sufficient is False
    assert evidence.truncated is False
    assert [(item.event_id, item.classification, item.reasons) for item in evidence.excluded] == [
        ("e000001", "harness_injected", ("system_reminder",)),
        ("e000002", "harness_injected", ("environment_context",)),
        ("e000004", "harness_injected", ("command_wrapper",)),
        ("e000006", "unclassified", ("unrecognized_wrapper",)),
    ]
    assert [(item.event_id, item.characters, item.preview) for item in evidence.candidates] == [
        ("e000000", 23, "Add a greeting command."),
        ("e000005", 18, "Fix empty names."),
        ("e000007", 8, "continue"),
    ]
    assert all(item.session_id == session_id for item in evidence.candidates)


def test_voice_evidence_calls_a_log_set_sufficient_only_at_the_threshold(store, tmp_path):
    root = tmp_path / "logs"
    root.mkdir()
    revision = 0
    for count in (VOICE_EVIDENCE_THRESHOLD - 1, VOICE_EVIDENCE_THRESHOLD):
        session_id = synthetic_session(
            store, [("user", f"Message number {index}.") for index in range(count)]
        )
        catalog = pick_logs(
            store,
            root,
            f"log_set{count}",
            LogSetInputs(sessions=(session_id,)),
            expected_revision=revision,
        )
        revision = catalog.revision
        evidence = voice_evidence(store, catalog.sets[f"log_set{count}"])
        assert evidence.genuine == count
        assert evidence.sufficient is (count >= VOICE_EVIDENCE_THRESHOLD)


def test_voice_record_persists_computed_evidence_for_later_inspection(store, set_context):
    root, log_set, _, voice, _ = set_context
    catalog = save_voice(store, root, voice, expected_revision=2)
    evidence = catalog.voices["voice"].evidence
    assert evidence == voice_evidence(store, log_set)
    assert evidence is not None
    assert evidence.user_events == 3
    assert evidence.genuine == 3
    assert evidence.sufficient is False
    assert read_catalog(root).voices["voice"].evidence == evidence
    reported = show_voice(store, read_catalog(root), "voice")["evidence"]
    assert reported == evidence.model_dump(mode="json")


def test_default_voice_name_is_used_once_and_then_demands_an_explicit_name(store, set_context):
    root, _, _, voice, _ = set_context
    assert resolve_voice_name(read_catalog(root), None) == "default"
    assert resolve_voice_name(read_catalog(root), "chosen-name") == "chosen-name"
    named = voice.model_copy(update={"name": resolve_voice_name(read_catalog(root), None)})
    save_voice(store, root, named, expected_revision=2)
    catalog = read_catalog(root)
    assert "default" in catalog.voices
    with pytest.raises(InputError, match="name this voice explicitly"):
        resolve_voice_name(catalog, None)
    assert resolve_voice_name(catalog, "second") == "second"


def test_voice_freezes_with_its_alias_and_preserves_names(store, set_context):
    root, _, _, voice, _ = set_context
    catalog = save_voice(store, root, voice, expected_revision=2)
    identifier = catalog.voices["voice"].voice_id
    assert load_frozen_voice(store, identifier) == voice
    assert store.resolve("voice/voice") == identifier
    with pytest.raises(ConflictError, match="already exists"):
        save_voice(store, root, voice, expected_revision=3)
    assert read_catalog(root).revision == 3


def test_voice_delete_removes_the_catalog_entry_and_its_alias_and_frees_the_name(
    store, set_context
):
    root, _, _, voice, _ = set_context
    catalog = save_voice(store, root, voice, expected_revision=2)
    voice_id = catalog.voices["voice"].voice_id
    catalog, removed, alias_removed = delete_voice(store, root, "voice", expected_revision=3)
    assert removed.voice_id == voice_id
    assert alias_removed
    assert catalog.voices == {}
    assert read_catalog(root).voices == {}
    assert read_catalog(root).revision == 4
    assert load_frozen_voice(store, voice_id) == voice
    assert store.aliases() == {}
    again = save_voice(store, root, voice, expected_revision=4)
    assert again.voices["voice"].voice_id == voice_id
    assert store.resolve("voice/voice") == voice_id


def test_voice_delete_keeps_an_alias_that_names_another_voice(store, set_context):
    root, _, _, voice, _ = set_context
    save_voice(store, root, voice, expected_revision=2)
    other = freeze_voice(
        store,
        voice.model_copy(update={"set_id": None, "examples": (), "instructions": "Be brief."}),
        replace_alias=True,
    )
    assert store.resolve("voice/voice") == other
    catalog, _, alias_removed = delete_voice(store, root, "voice", expected_revision=3)
    assert not alias_removed
    assert catalog.voices == {}
    assert store.resolve("voice/voice") == other


def test_a_catalog_voice_cannot_take_a_name_held_by_another_voice(store, set_context):
    root, _, _, voice, _ = set_context
    hand_written = voice.model_copy(update={"set_id": None, "examples": ()})
    held = save_voice_without_catalog(store, hand_written)
    with pytest.raises(ConflictError, match=held):
        save_voice(store, root, voice, expected_revision=2)
    assert read_catalog(root).voices == {}
    assert store.resolve("voice/voice") == held


def test_a_set_voice_needs_the_catalog_and_a_catalog_voice_needs_a_set(store, set_context):
    root, _, _, voice, _ = set_context
    with pytest.raises(InputError, match="drop --no-workspace"):
        save_voice_without_catalog(store, voice)
    with pytest.raises(InputError, match="set_id"):
        save_voice(store, root, voice.model_copy(update={"set_id": None}), expected_revision=2)
    assert store.aliases() == {}
    hand_written = voice.model_copy(update={"set_id": None, "examples": ()})
    identifier = save_voice_without_catalog(store, hand_written)
    assert store.aliases() == {"voice/voice": identifier}
    assert read_catalog(root).voices == {}


def test_voice_delete_refuses_an_unknown_name_and_a_stale_revision(store, set_context):
    root, _, _, voice, _ = set_context
    save_voice(store, root, voice, expected_revision=2)
    with pytest.raises(InputError, match="Unknown voice"):
        delete_voice(store, root, "absent", expected_revision=3)
    with pytest.raises(ConflictError, match="expected 2"):
        delete_voice(store, root, "voice", expected_revision=2)
    assert list(read_catalog(root).voices) == ["voice"]
    assert read_catalog(root).revision == 3


def test_voice_record_persists_the_triage_folded_from_its_log_set(store, tmp_path):
    root = tmp_path / "logs"
    root.mkdir()
    session_id = synthetic_session(store, list(TRIAGED_TEXTS), "/repos/alpha")
    log_set = pick_logs(
        store, root, "work", LogSetInputs(sessions=(session_id,)), expected_revision=0
    ).sets["work"]
    session = store.load(session_id, Session, kind=ObjectKind.SESSION)
    excerpt = EvidenceExcerpt(
        session_id=session_id,
        event_id=session.events[0].event_id,
        visibility="agent",
        excerpt=session.events[0].text,
    )
    voice = Voice(
        name="before",
        instructions="Answer directly.",
        disclosure_policy="Share what the user knows only when asked.",
        unknown_answer_policy="Say when unknown.",
        examples=(excerpt,),
        reviewed_agent_safe=True,
        set_id=log_set.identifier,
        safety_review="Reviewed exact user wording for safe style only.",
    )
    untriaged = save_voice(store, root, voice, expected_revision=1)
    assert untriaged.voices["before"].triage is not None
    assert untriaged.voices["before"].triage.untriaged == (session_id,)
    record_triage(
        store,
        root,
        "work",
        triage_decision(session_id, "feature", "medium", chosen=True, reason="A two-turn feature."),
        expected_revision=2,
    )
    catalog = save_voice(
        store, root, voice.model_copy(update={"name": "after"}), expected_revision=3
    )
    triage = catalog.voices["after"].triage
    assert triage is not None
    assert triage == triage_evidence(store, catalog, log_set)
    assert triage.entries[0].repository == "/repos/alpha"
    assert triage.variety.kinds == {"feature_medium": 1}
    assert triage.variety.varied is False
    assert read_catalog(root).voices["after"].triage == triage
    assert show_voice(store, read_catalog(root), "after")["triage"] == triage.model_dump(
        mode="json"
    )


DROID_FIXTURE = Path("tests/fixtures/droid-recorded.jsonl")


def test_droid_user_events_separate_genuine_writing_from_harness_traffic(store) -> None:
    session = store.load(
        import_session(store, DROID_FIXTURE, AgentKind.DROID), Session, kind=ObjectKind.SESSION
    )
    assert [
        (event.event_id, classification, reasons)
        for event, classification, reasons, _ in classified_user_events(session)
    ] == [
        ("e000002-0", "harness_injected", ("harness_event",)),
        ("e000003-0", "harness_injected", ("system_reminder", "harness_event")),
        ("e000004-0", "genuine", ()),
        ("e000008-0", "harness_injected", ("harness_event",)),
        ("e000009-0", "harness_injected", ("skill_wrapper",)),
        ("e000010-0", "genuine", ()),
    ]
    profile = user_message_profile(session)
    assert (
        profile.user_events,
        profile.genuine,
        profile.harness_injected,
        profile.unclassified,
    ) == (
        6,
        2,
        4,
        0,
    )


@pytest.mark.parametrize(
    ("count", "listed", "truncated", "omitted"),
    [(127, 127, False, 0), (300, 256, True, 44)],
)
def test_voice_evidence_lists_candidates_up_to_the_cap(
    store, tmp_path, count, listed, truncated, omitted
):
    root = tmp_path / "logs"
    root.mkdir()
    session_id = synthetic_session(
        store, [("user", f"Please handle case number {number}.") for number in range(count)]
    )
    catalog = pick_logs(
        store, root, "many", LogSetInputs(sessions=(session_id,)), expected_revision=0
    )
    evidence = voice_evidence(store, catalog.sets["many"])
    assert evidence.genuine == count
    assert len(evidence.candidates) == listed
    assert evidence.truncated is truncated
    assert evidence.omitted_candidates == omitted
