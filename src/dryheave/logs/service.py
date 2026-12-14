from collections.abc import Callable
from pathlib import Path

from dryheave.errors import InputError
from dryheave.logs import base, claude, codex, droid, opencode, pi
from dryheave.logs.base import EvidenceExcerpt, ImportLimits, LogEvent, Session
from dryheave.logs.user_events import classify_user_event
from dryheave.models import AgentKind, ObjectKind
from dryheave.storage import ObjectStore

LogParser = Callable[[Path, ImportLimits | None], Session]
PARSERS: dict[AgentKind, LogParser] = {
    AgentKind.CLAUDE: claude.parse,
    AgentKind.CODEX: codex.parse,
    AgentKind.DROID: droid.parse,
    AgentKind.PI: pi.parse,
    AgentKind.OPENCODE: opencode.parse,
}
SourceFinder = Callable[[Path, ImportLimits], tuple[Path, ...]]
FINDERS: dict[AgentKind, SourceFinder] = {AgentKind.OPENCODE: opencode.discover}


AGENT_CHOICES = tuple(sorted(agent.value for agent in PARSERS))
AGENT_OPTIONS = " or ".join(
    (", ".join(f"--agent {agent}" for agent in AGENT_CHOICES[:-1]), f"--agent {AGENT_CHOICES[-1]}")
)


def parser_for(agent: AgentKind) -> LogParser:
    return PARSERS[agent]


def discover_sources(agent: AgentKind, root: Path, limits: ImportLimits) -> tuple[Path, ...]:
    return FINDERS.get(agent, base.discover)(root, limits)


def import_session(
    store: ObjectStore, path: Path, agent: AgentKind, limits: ImportLimits | None = None
) -> str:
    session = parser_for(agent)(path, limits)
    if not session.events:
        raise InputError("No supported dialogue or tool events found in the selected log.")
    return store.put(ObjectKind.SESSION, session)


def _source_events(
    store: ObjectStore, evidence: tuple[EvidenceExcerpt, ...]
) -> list[tuple[EvidenceExcerpt, LogEvent | None]]:
    sessions = {
        identifier: store.load(identifier, Session, kind=ObjectKind.SESSION)
        for identifier in dict.fromkeys(item.session_id for item in evidence)
    }
    return [
        (
            item,
            next(
                (
                    event
                    for event in sessions[item.session_id].events
                    if event.event_id == item.event_id
                ),
                None,
            ),
        )
        for item in evidence
    ]


def verify_evidence(store: ObjectStore, evidence: tuple[EvidenceExcerpt, ...]) -> None:
    for item, event in _source_events(store, evidence):
        if event is None or item.excerpt not in event.text:
            raise InputError(f"Evidence excerpt does not match source event {item.event_id}.")


def verify_voice_examples(store: ObjectStore, evidence: tuple[EvidenceExcerpt, ...]) -> None:
    for item, event in _source_events(store, evidence):
        if event is None or event.kind != "user" or not item.excerpt.strip():
            raise InputError(
                "Voice examples must be nonempty excerpts from actual user-role events; "
                f"{item.event_id} is not one."
            )
        if item.excerpt not in event.text:
            raise InputError(f"Evidence excerpt does not match source event {item.event_id}.")
        if item.excerpt not in classify_user_event(event.text)[2]:
            raise InputError(
                f"Voice example from {item.event_id} quotes harness-injected text, not what "
                "the user typed."
            )
