import re
from collections.abc import Mapping
from typing import Literal

from pydantic import Field

from dryheave.errors import ConflictError, DryheaveError, InputError
from dryheave.logs.base import EvidenceExcerpt
from dryheave.logs.service import verify_voice_examples
from dryheave.models import Name, ObjectId, ObjectKind, StrictModel
from dryheave.storage import ObjectStore

VOICE_ALIAS = "voice/"


class Voice(StrictModel):
    schema_version: Literal[1] = 1
    name: Name
    instructions: str = Field(max_length=16000)
    disclosure_policy: str = Field(max_length=8000)
    unknown_answer_policy: str = Field(max_length=8000)
    examples: tuple[EvidenceExcerpt, ...] = ()
    reviewed_agent_safe: bool = False
    set_id: ObjectId | None = None
    safety_review: str = Field(default="", max_length=8000)


def voice_alias(name: str) -> str:
    return VOICE_ALIAS + name


def validate_voice(voice: Voice) -> tuple[str, ...]:
    issues: list[str] = []
    for name in ("instructions", "disclosure_policy", "unknown_answer_policy"):
        if not getattr(voice, name).strip():
            issues.append(f"Voice {name} requires curator-authored content.")
    if not voice.safety_review.strip():
        issues.append(
            "Record a safety_review excluding solutions, secrets and injected instruction blocks."
        )
    if not voice.reviewed_agent_safe:
        issues.append(
            "Voice must be reviewed for solution-bearing text and marked reviewed_agent_safe."
        )
    if any(item.visibility != "agent" for item in voice.examples):
        issues.append("Voice examples must contain only curated agent-safe evidence.")
    return tuple(issues)


def check_voice(voice: Voice) -> None:
    issues = validate_voice(voice)
    if issues:
        raise InputError("; ".join(issues))


def freeze_voice(store: ObjectStore, voice: Voice, *, replace_alias: bool) -> str:
    check_voice(voice)
    verify_voice_examples(store, voice.examples)
    identifier = store.put(ObjectKind.VOICE, voice)
    alias = voice_alias(voice.name)
    try:
        store.set_alias(alias, identifier, replace=replace_alias)
    except ConflictError as error:
        existing = store.aliases().get(alias)
        raise ConflictError(
            f"{alias} already names another voice ({existing}); choose another name."
        ) from error
    return identifier


def agent_safe_voice(voice: Voice) -> dict[str, object]:
    check_voice(voice)
    return {
        "instructions": voice.instructions,
        "disclosure_policy": voice.disclosure_policy,
        "unknown_answer_policy": voice.unknown_answer_policy,
        "examples": [item.excerpt for item in voice.examples],
    }


def load_frozen_voice(store: ObjectStore, reference: str) -> Voice:
    voice = store.load(reference, Voice, kind=ObjectKind.VOICE)
    check_voice(voice)
    manifest = store.get(reference, kind=ObjectKind.VOICE)
    if manifest.references or manifest.files:
        raise InputError("Voice runtime inputs must be self-contained curated text.")
    return voice


def voice_reference(reference: str, voices: Mapping[str, str]) -> str:
    if reference in voices:
        return voices[reference]
    if re.fullmatch(r"[0-9a-f]{64}", reference) or reference.startswith(VOICE_ALIAS):
        return reference
    return voice_alias(reference)


def resolve_voice_id(store: ObjectStore, reference: str, voices: Mapping[str, str]) -> str:
    try:
        identifier = store.resolve(voice_reference(reference, voices))
        load_frozen_voice(store, identifier)
    except DryheaveError as error:
        raise InputError(
            f"{reference} is not a saved voice, a {VOICE_ALIAS}NAME alias or a voice ID ({error})"
        ) from error
    return identifier
