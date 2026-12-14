import pytest

from dryheave.errors import ConflictError, InputError
from dryheave.logs.base import EvidenceExcerpt
from dryheave.models import ObjectKind
from dryheave.voices import Voice, agent_safe_voice, freeze_voice, resolve_voice_id

VOICE = Voice(
    name="terse",
    instructions="Answer in as few words as possible.",
    disclosure_policy="Share what the user knows only when asked.",
    unknown_answer_policy="Say you do not know.",
    reviewed_agent_safe=True,
    safety_review="Hand-written test voice.",
)
CURATOR_EXAMPLE = EvidenceExcerpt(
    session_id="a" * 64, event_id="e1", visibility="curator", excerpt="Keep it short."
)


def test_freezing_a_voice_names_it_with_its_voice_alias(store):
    identifier = freeze_voice(store, VOICE, replace_alias=False)
    assert store.get(identifier).kind == ObjectKind.VOICE
    assert store.aliases() == {"voice/terse": identifier}


def test_a_different_voice_under_a_taken_name_needs_an_explicit_replace(store):
    first = freeze_voice(store, VOICE, replace_alias=False)
    edited = VOICE.model_copy(update={"instructions": "Answer in full sentences."})
    with pytest.raises(ConflictError, match="voice/terse already names another voice"):
        freeze_voice(store, edited, replace_alias=False)
    assert store.resolve("voice/terse") == first
    second = freeze_voice(store, edited, replace_alias=True)
    assert store.resolve("voice/terse") == second != first


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"safety_review": " "}, "Record a safety_review"),
        ({"reviewed_agent_safe": False}, "marked reviewed_agent_safe"),
        ({"disclosure_policy": ""}, "disclosure_policy requires curator-authored content"),
        ({"examples": (CURATOR_EXAMPLE,)}, "only curated agent-safe evidence"),
    ],
)
def test_an_unreviewed_voice_is_refused_before_it_is_stored(store, change, message):
    with pytest.raises(InputError, match=message):
        freeze_voice(store, VOICE.model_copy(update=change), replace_alias=False)
    assert store.aliases() == {}
    with pytest.raises(InputError, match=message):
        agent_safe_voice(VOICE.model_copy(update=change))


def test_a_case_voice_resolves_by_catalog_name_id_or_voice_alias(store):
    identifier = freeze_voice(store, VOICE, replace_alias=False)
    assert resolve_voice_id(store, "mine", {"mine": identifier}) == identifier
    assert resolve_voice_id(store, identifier, {}) == identifier
    assert resolve_voice_id(store, "terse", {}) == identifier
    assert resolve_voice_id(store, "voice/terse", {}) == identifier
    with pytest.raises(InputError, match="nobody is not a saved voice, a voice/NAME alias"):
        resolve_voice_id(store, "nobody", {})
