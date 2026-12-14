from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from dryheave.bench_models import FrozenBench
from dryheave.case_file import CaseFile
from dryheave.cases import FrozenCase, follow_ups, phase_criteria
from dryheave.errors import DryheaveError, IntegrityError, NotFoundError
from dryheave.feedback_loop import (
    DONE_CHECK_EVENT,
    DONE_CHECK_INTENT_EVENT,
    NUDGE_EVENT,
    blocking_phase,
    nudged_criteria,
)
from dryheave.judges import DoneCheck, NudgeEvent
from dryheave.models import JournalEvent, ObjectKind
from dryheave.result_models import Grading, report_word
from dryheave.role_models import RoleCall, SimulatedUserDecision
from dryheave.runner_models import (
    CapturedAttempt,
    FeedbackEvent,
    FeedbackRecord,
    QuarantinedCapture,
)
from dryheave.runner_state import ExecutionJournal
from dryheave.serialization import canonical_json, parse_model
from dryheave.storage import ObjectStore
from dryheave.transcript_models import (
    Author,
    CheckedCriterion,
    ConversationLine,
    GapCriterion,
    Gaps,
    ReviewLanes,
    SceneEntry,
    SimulatedUserPurpose,
)

INTERACTION_EVENT = "interaction"
SUBMISSION_EVENT = "submission-intent"
ROLE_INTENT_EVENT = "role-intent"
ROLE_RESULT_EVENT = "role-result"
FALLBACK_EVENT = "simulated-user-fallback"
FEEDBACK_EVENT = "feedback"
NO_JOURNAL_NOTE = (
    "No run journal is available here, so behind-the-scenes entries come from the capture: "
    "done checks carry no per-criterion verdicts and simulated user calls carry no turn."
)


@dataclass(frozen=True)
class AttemptMaterial:
    run_id: str
    attempt_id: str
    events: tuple[JournalEvent, ...] | None
    case_id: str | None = None
    case: CaseFile | None = None
    graded_case: CaseFile | None = None
    capture: CapturedAttempt | None = None
    grading: Grading | None = None
    stop_reason: str | None = None
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class AttemptRefs:
    run_id: str
    attempt_id: str
    capture_id: str | None
    quarantine_id: str | None
    grading_id: str | None
    case_id: str | None = None
    stop_reason: str | None = None


def _simulated_user(
    call: RoleCall, turn: int | None, purpose: SimulatedUserPurpose | None, handed: tuple[str, ...]
) -> SceneEntry:
    decision = call.decision
    return SceneEntry(
        kind="simulated_user",
        turn=turn,
        call_id=call.call_id,
        purpose=purpose,
        status=call.status,
        action=decision.action if decision else None,
        text=_decision_text(decision),
        reason=decision.reason if decision else None,
        cited=decision.criterion_ids if decision else (),
        handed=handed if purpose == "nudge" else (),
        rejection=call.error if call.status == "failed" else None,
    )


def _decision_text(decision: SimulatedUserDecision | None) -> str | None:
    if decision is None:
        return None
    if decision.choices:
        return ", ".join(decision.choices) + (f" ({decision.text})" if decision.text else "")
    if decision.screen_action is not None:
        action = decision.screen_action
        return action.text if action.text is not None else f"key {action.key}"
    return decision.text or None


def _done_check_scene(check: DoneCheck, turn: int) -> SceneEntry:
    return SceneEntry(
        kind="done_check",
        turn=turn,
        done_check_id=check.done_check_id,
        status=check.status,
        detail=check.error,
        criteria=tuple(
            CheckedCriterion(
                criterion_id=item.criterion_id,
                verdict=item.verdict,
                observation=item.observation,
                evidence=item.evidence,
            )
            for item in check.judgments
        ),
    )


def _nudge_scene(event: NudgeEvent) -> SceneEntry:
    return SceneEntry(
        kind="nudge",
        turn=event.turn,
        call_id=event.call_id,
        phase=event.phase,
        handed=event.criterion_ids,
        cited=event.cited,
        detail=event.cause if event.accepted else f"{event.cause}, not accepted",
    )


@dataclass
class _Lanes:
    case: CaseFile | None
    resolved: frozenset[str]
    answered: frozenset[str]
    lines: list[ConversationLine] = field(default_factory=list)
    scenes: list[SceneEntry] = field(default_factory=list)
    turn: int = 0
    delivering: bool = False
    nudging: tuple[str, tuple[str, ...]] | None = None
    nudgeable: dict[str, tuple[str, tuple[str, ...]]] = field(default_factory=dict)
    sources: list[tuple[Author, str | None, str]] = field(default_factory=list)

    def submission(self, _event: JournalEvent) -> None:
        self.delivering = True

    def interaction(self, event: JournalEvent) -> None:
        accepted = event.data.get("accepted_turns")
        prompt = event.data.get("prompt")
        observation = event.data.get("observation")
        if type(accepted) is int and accepted > self.turn:
            self.turn = accepted
            if isinstance(prompt, str):
                author, origin = self._author(prompt)
                self.lines.append(
                    ConversationLine(
                        turn=self.turn, role="user", text=prompt, author=author, origin=origin
                    )
                )
        text = observation.get("text") if isinstance(observation, dict) else None
        if isinstance(text, str) and text:
            self.lines.append(ConversationLine(turn=self.turn, role="assistant", text=text))
        self.delivering = False
        self.nudging = None
        self.sources = []

    def _author(self, prompt: str) -> tuple[Author, str | None]:
        if not any(line.role == "user" for line in self.lines):
            return "initial", None
        match = next((item for item in reversed(self.sources) if item[2] == prompt), None)
        return (match[0], match[1]) if match else ("unknown", None)

    def simulated_user_intent(self, event: JournalEvent) -> None:
        identifier = event.data.get("call_id")
        if isinstance(identifier, str) and identifier not in self.answered:
            self.scenes.append(
                SceneEntry(
                    kind="simulated_user",
                    turn=self.turn,
                    call_id=identifier,
                    status="unknown",
                    detail="The call started but recorded no result.",
                )
            )

    def role(self, event: JournalEvent) -> None:
        call = parse_model(canonical_json(event.data), RoleCall)
        if call.role != "simulated_user":
            return
        decision = call.decision
        purpose: SimulatedUserPurpose = (
            ("screen" if decision and decision.screen_kind else "dialog")
            if self.delivering
            else "nudge"
            if self.nudging is not None
            else "reply"
        )
        self.scenes.append(
            _simulated_user(
                call, self.turn, purpose, self.nudging[1] if self.nudging is not None else ()
            )
        )
        if (
            call.status == "completed"
            and decision is not None
            and decision.action == "reply"
            and purpose in {"reply", "nudge"}
        ):
            self.sources.append(("simulated_user", call.call_id, decision.text))

    def fallback(self, event: JournalEvent) -> None:
        decision = parse_model(canonical_json(event.data), SimulatedUserDecision)
        phase, handed = self.nudging if self.nudging is not None else (None, ())
        self.scenes.append(
            SceneEntry(
                kind="fallback",
                turn=self.turn,
                text=decision.text,
                reason=decision.reason,
                phase=phase,
                handed=handed,
            )
        )
        self.sources.append(("fallback", None, decision.text))

    def intent(self, event: JournalEvent) -> None:
        identifier = event.data.get("done_check_id")
        if isinstance(identifier, str) and identifier not in self.resolved:
            self.scenes.append(
                SceneEntry(
                    kind="done_check",
                    turn=self.turn,
                    done_check_id=identifier,
                    status="unknown",
                    detail="The done check started but recorded no result.",
                )
            )

    def done_check(self, event: JournalEvent) -> None:
        check = parse_model(canonical_json(event.data), DoneCheck)
        self.scenes.append(_done_check_scene(check, self.turn))
        if self.case is None or check.status != "completed":
            return
        verdicts = {item.criterion_id: item.verdict for item in check.judgments}
        phase = blocking_phase(self.case, verdicts)
        if phase is not None:
            self.nudgeable[check.done_check_id] = (
                phase,
                tuple(item.criterion.id for item in nudged_criteria(self.case, phase, verdicts)),
            )

    def feedback(self, event: JournalEvent) -> None:
        record = parse_model(canonical_json(event.data), FeedbackRecord).event
        if record.kind == "done_check" and record.outcome != "nudged" and record.call_ids:
            self._attach_calls(record)
        if record.kind == "done_check" and record.follow_up_id in self.nudgeable:
            self.nudging = (
                self.nudgeable[record.follow_up_id] if record.outcome == "failed" else None
            )
        elif record.kind == "follow_up" and record.outcome == "sent":
            self.scenes.append(_follow_up_scene(record, self.case, record.turn))
            self._attribute(record)

    def _attach_calls(self, record: FeedbackEvent) -> None:
        position = next(
            (
                index
                for index in range(len(self.scenes) - 1, -1, -1)
                if self.scenes[index].kind == "done_check"
                and self.scenes[index].done_check_id == record.follow_up_id
            ),
            None,
        )
        if position is not None:
            self.scenes[position] = self.scenes[position].model_copy(
                update={"call_ids": record.call_ids}
            )

    def _attribute(self, record: FeedbackEvent) -> None:
        position = next(
            (
                index
                for index in range(len(self.lines) - 1, -1, -1)
                if self.lines[index].role == "user"
                and self.lines[index].turn == record.turn + 1
                and self.lines[index].author == "unknown"
            ),
            None,
        )
        if position is not None:
            self.lines[position] = self.lines[position].model_copy(
                update={"author": "follow_up", "origin": record.follow_up_id}
            )

    def nudge(self, event: JournalEvent) -> None:
        scene = _nudge_scene(parse_model(canonical_json(event.data), NudgeEvent))
        known = next(
            (
                index
                for index, item in enumerate(self.scenes)
                if item.kind == "nudge" and item.call_id == scene.call_id
            ),
            None,
        )
        if known is None:
            self.scenes.append(scene)
        else:
            self.scenes[known] = scene


def _follow_up_scene(record: FeedbackEvent, case: CaseFile | None, turn: int | None) -> SceneEntry:
    declared = next(
        (
            step.prompt
            for step in (follow_ups(case) if case else ())
            if step.follow_up_id == record.follow_up_id
        ),
        None,
    )
    return SceneEntry(
        kind="follow_up",
        turn=turn,
        text=record.delivered_text or declared,
        detail=record.follow_up_id,
    )


def _journal_lanes(
    case: CaseFile | None, events: tuple[JournalEvent, ...]
) -> tuple[tuple[ConversationLine, ...], tuple[SceneEntry, ...]]:
    resolved = frozenset(
        identifier
        for event in events
        if event.event == DONE_CHECK_EVENT
        and isinstance(identifier := event.data.get("done_check_id"), str)
    )
    answered = frozenset(
        identifier
        for event in events
        if event.event == ROLE_RESULT_EVENT
        and isinstance(identifier := event.data.get("call_id"), str)
    )
    lanes = _Lanes(case=case, resolved=resolved, answered=answered)
    handlers: Mapping[str, Callable[[JournalEvent], None]] = {
        SUBMISSION_EVENT: lanes.submission,
        INTERACTION_EVENT: lanes.interaction,
        ROLE_INTENT_EVENT: lanes.simulated_user_intent,
        ROLE_RESULT_EVENT: lanes.role,
        FALLBACK_EVENT: lanes.fallback,
        DONE_CHECK_INTENT_EVENT: lanes.intent,
        DONE_CHECK_EVENT: lanes.done_check,
        FEEDBACK_EVENT: lanes.feedback,
        NUDGE_EVENT: lanes.nudge,
    }
    for event in events:
        handler = handlers.get(event.event)
        if handler is not None:
            handler(event)
    return tuple(lanes.lines), tuple(lanes.scenes)


def _capture_conversation(capture: CapturedAttempt) -> tuple[ConversationLine, ...]:
    replies = {
        call.decision.text: call.call_id
        for call in capture.role_calls
        if call.role == "simulated_user" and call.decision is not None and call.decision.text
    }
    lines: list[ConversationLine] = []
    turn = 0
    for message in capture.dialogue:
        if message.role == "assistant":
            lines.append(ConversationLine(turn=turn, role="assistant", text=message.text))
            continue
        author: Author = (
            "initial" if turn == 0 else "simulated_user" if message.text in replies else "unknown"
        )
        turn += 1
        lines.append(
            ConversationLine(
                turn=turn,
                role="user",
                text=message.text,
                author=author,
                origin=replies.get(message.text) if author == "simulated_user" else None,
            )
        )
    return tuple(lines)


def _feedback_scene(
    record: FeedbackEvent, case: CaseFile | None, calls: Mapping[str, RoleCall]
) -> SceneEntry | None:
    if record.kind == "follow_up" and record.outcome == "sent":
        return _follow_up_scene(record, case, record.turn)
    if record.kind == "done_check" and record.outcome == "nudged":
        return SceneEntry(
            kind="nudge",
            turn=record.turn,
            call_id=next((item for item in reversed(record.call_ids) if item in calls), None),
            phase=record.follow_up_id,
            handed=record.failed_criteria,
        )
    if record.kind == "done_check":
        return SceneEntry(
            kind="done_check",
            turn=record.turn,
            done_check_id=record.follow_up_id,
            call_ids=record.call_ids,
            status=record.outcome,
            handed=record.failed_criteria,
        )
    return None


def _capture_scenes(capture: CapturedAttempt, case: CaseFile | None) -> tuple[SceneEntry, ...]:
    calls = {call.call_id: call for call in capture.role_calls if call.role == "simulated_user"}
    simulated_users = tuple(_simulated_user(call, None, None, ()) for call in calls.values())
    feedback = capture.feedback.events if capture.feedback is not None else ()
    return (
        *simulated_users,
        *(
            scene
            for record in feedback
            if (scene := _feedback_scene(record, case, calls)) is not None
        ),
    )


def _gaps(grading: Grading | None, case: CaseFile | None) -> Gaps:
    if grading is None:
        return Gaps(graded=False)
    texts = (
        {item.criterion.id: item.criterion.user_knows for item in phase_criteria(case)}
        if case
        else {}
    )
    return Gaps(
        graded=True,
        criteria=tuple(
            GapCriterion(
                criterion_id=item.criterion_id,
                must=item.must,
                phase=item.phase,
                verdict=item.verdict,
                user_knows=texts.get(item.criterion_id),
                observation=item.observation,
                evidence=item.evidence,
                source=item.source,
            )
            for item in grading.criteria
            if item.verdict is not None
            and item.verdict != "met"
            and item.phase is not None
            and item.source != "rubric"
        ),
        other_problems=grading.other_problems,
        unreached_phases=grading.criterion_account.unreached_phases
        if grading.criterion_account is not None
        else (),
    )


def review_lanes(material: AttemptMaterial) -> ReviewLanes:
    capture, grading = material.capture, material.grading
    notes = list(material.notes)
    if material.events is not None:
        events = tuple(
            event for event in material.events if event.attempt_id == material.attempt_id
        )
        conversation, scenes = _journal_lanes(material.case, events)
    elif capture is not None:
        notes.append(NO_JOURNAL_NOTE)
        conversation, scenes = (
            _capture_conversation(capture),
            _capture_scenes(capture, material.case),
        )
    else:
        notes.append("Neither a run journal nor a capture is available for this attempt.")
        conversation, scenes = (), ()
    stop_reason = material.stop_reason or (capture.stop_reason if capture else None)
    if stop_reason is not None:
        scenes = (*scenes, SceneEntry(kind="stop", detail=stop_reason))
    return ReviewLanes(
        run_id=material.run_id,
        attempt_id=material.attempt_id,
        case_id=material.case_id,
        outcome=grading.outcome if grading else None,
        outcome_reason=grading.outcome_reason if grading else None,
        stop_reason=stop_reason,
        conversation=conversation,
        behind_the_scenes=scenes,
        gaps=_gaps(grading, material.graded_case or material.case),
        notes=tuple(notes),
    )


def _indented(text: str, depth: int = 6) -> list[str]:
    pad = " " * depth
    return [pad + line if line else "" for line in text.splitlines() or [""]]


def _ids(values: tuple[str, ...]) -> str:
    return ", ".join(values) if values else "none"


def _when(turn: int | None) -> str:
    return "  " if turn is None else f"  turn {turn} · "


def _conversation_lines(lanes: ReviewLanes) -> list[str]:
    if not lanes.conversation:
        return ["  (no conversation retained)"]
    rendered: list[str] = []
    for line in lanes.conversation:
        who = "agent" if line.role == "assistant" else "user"
        if line.author not in {None, "unknown"}:
            source = (line.author or "").replace("_", " ")
            who += f" ({source}{f' {line.origin}' if line.origin else ''})"
        rendered.append(f"  turn {line.turn} · {who}:")
        rendered.extend(_indented(line.text))
    return rendered


def _simulated_user_lines(entry: SceneEntry) -> list[str]:
    purpose = (entry.purpose or "call").replace("_", " ")
    status = (
        f"rejected ({entry.rejection})"
        if entry.status == "failed"
        else entry.action or entry.status or "unknown"
    )
    head = f"{_when(entry.turn)}simulated user {purpose} {entry.call_id}: {status}"
    rendered = [head + (f" ({entry.detail})" if entry.detail else "")]
    if entry.handed:
        rendered.append(f"      handed: {_ids(entry.handed)}")
    if entry.text:
        rendered.append("      said:")
        rendered.extend(_indented(entry.text, 8))
    if entry.reason:
        rendered.append(f"      reason: {entry.reason}")
    if entry.cited:
        rendered.append(f"      cites: {_ids(entry.cited)}")
    return rendered


def _done_check_lines(entry: SceneEntry) -> list[str]:
    head = f"{_when(entry.turn)}done check {entry.done_check_id}: {entry.status}"
    rendered = [head + (f" ({entry.detail})" if entry.detail else "")]
    if entry.call_ids:
        rendered.append(f"      calls: {_ids(entry.call_ids)}")
    if entry.handed:
        rendered.append(f"      not met: {_ids(entry.handed)}")
    for criterion in entry.criteria:
        rendered.append(
            f"      {criterion.criterion_id}: {report_word(criterion.verdict)} — "
            f"{criterion.observation}"
        )
        if criterion.evidence:
            rendered.append(f"        evidence: {criterion.evidence}")
    return rendered


def _scene_lines(entry: SceneEntry) -> list[str]:
    if entry.kind == "simulated_user":
        return _simulated_user_lines(entry)
    if entry.kind == "done_check":
        return _done_check_lines(entry)
    if entry.kind == "nudge":
        cause = f"; cause {entry.detail}" if entry.detail else ""
        cited = f"; simulated user cited {_ids(entry.cited)}" if entry.cited else ""
        return [
            (
                f"{_when(entry.turn)}nudge in phase {entry.phase} via {entry.call_id}: "
                f"nudged {_ids(entry.handed)}{cause}{cited}"
            )
        ]
    if entry.kind == "fallback":
        return [
            (
                f"{_when(entry.turn)}fallback nudge reply for phase {entry.phase}: "
                f"nudged {_ids(entry.handed)}"
            ),
            *_indented(entry.text or "", 8),
        ]
    if entry.kind == "follow_up":
        return [f"{_when(entry.turn)}follow-up {entry.detail}:", *_indented(entry.text or "")]
    return [f"  stopped: {entry.detail}"]


def _gap_lines(gaps: Gaps) -> list[str]:
    if not gaps.graded:
        return ["  (not graded yet)"]
    rendered: list[str] = []
    for gap in gaps.criteria:
        kind = "must" if gap.must else "nice-to-have"
        rendered.append(
            f"  {gap.criterion_id} ({kind}, phase {gap.phase}): {report_word(gap.verdict)} "
            f"[{gap.source}]"
        )
        if gap.user_knows:
            rendered.append(f"      wanted: {gap.user_knows}")
        rendered.append(f"      saw: {gap.observation or '(no observation)'}")
        if gap.evidence:
            rendered.append(f"      evidence: {gap.evidence}")
    if gaps.other_problems:
        rendered.append("  Other problems:")
        rendered.extend(f"    - {item}" for item in gaps.other_problems)
    if gaps.unreached_phases:
        rendered.append(f"  Unreached phases: {_ids(gaps.unreached_phases)}")
    return rendered or ["  (no gaps: every criterion was met and no other problems)"]


def render_lanes(lanes: ReviewLanes) -> str:
    outcome = (
        "not graded"
        if lanes.outcome is None
        else report_word(lanes.outcome)
        + (f" ({report_word(lanes.outcome_reason)})" if lanes.outcome_reason else "")
    )
    rendered = [
        f"Attempt {lanes.attempt_id} of run {lanes.run_id}",
        f"Case: {lanes.case_id or 'unknown'}",
        f"Outcome: {outcome} · stop: {lanes.stop_reason or 'unknown'}",
        "",
        "== Conversation (what the agent saw) ==",
        *_conversation_lines(lanes),
        "",
        "== Behind the scenes ==",
        *(line for entry in lanes.behind_the_scenes for line in _scene_lines(entry)),
        "",
        "== Gaps ==",
        *_gap_lines(lanes.gaps),
    ]
    if lanes.notes:
        rendered.extend(["", "Notes:", *(f"  - {note}" for note in lanes.notes)])
    return "\n".join(rendered)


def run_refs(store: ObjectStore, execution: ExecutionJournal, attempt_id: str) -> AttemptRefs:
    state = execution.attempts.get(attempt_id)
    if state is None:
        raise NotFoundError(f"Run has no attempt {attempt_id}.")
    try:
        bench = store.read_payload(
            execution.journal.metadata.bench_id, FrozenBench, kind=ObjectKind.BENCH
        )
        case_id = next(
            (trial.case_id for trial in bench.trials if trial.trial_id == state.trial_id),
            None,
        )
    except DryheaveError:
        case_id = None
    return AttemptRefs(
        run_id=execution.journal.metadata.run_id,
        attempt_id=attempt_id,
        capture_id=state.capture_id,
        quarantine_id=state.quarantine_id,
        grading_id=state.grading_id,
        case_id=case_id,
        stop_reason=state.stop_reason,
    )


def _capture(store: ObjectStore, refs: AttemptRefs) -> CapturedAttempt | None:
    identifier = refs.capture_id or refs.quarantine_id
    if identifier is None:
        return None
    envelope = store.read_envelope(identifier)
    if envelope.kind == ObjectKind.QUARANTINE:
        capture = parse_model(canonical_json(envelope.payload), QuarantinedCapture).capture
    elif envelope.kind == ObjectKind.CAPTURE:
        capture = parse_model(canonical_json(envelope.payload), CapturedAttempt)
    else:
        raise IntegrityError("Retained attempt evidence has an unexpected object kind.")
    if (capture.run_id, capture.attempt_id) != (refs.run_id, refs.attempt_id):
        raise IntegrityError("Captured payload identity differs from the retained attempt.")
    return capture


def _grading(store: ObjectStore, refs: AttemptRefs) -> Grading | None:
    if refs.grading_id is None:
        return None
    grading = store.read_payload(refs.grading_id, Grading, kind=ObjectKind.RESULT)
    if (grading.run_id, grading.attempt_id) != (refs.run_id, refs.attempt_id):
        raise IntegrityError("Grading identity differs from the retained attempt.")
    return grading


def _case(store: ObjectStore, case_id: str) -> CaseFile:
    return store.read_payload(case_id, FrozenCase, kind=ObjectKind.CASE).case


def _loaded[T](load: Callable[[], T | None], label: str, notes: list[str]) -> T | None:
    try:
        return load()
    except DryheaveError as error:
        notes.append(f"The {label} could not be read ({error.code}).")
        return None


def load_material(
    store: ObjectStore,
    refs: AttemptRefs,
    events: tuple[JournalEvent, ...] | None,
    *,
    grading: Grading | None = None,
) -> AttemptMaterial:
    notes: list[str] = []
    capture = _loaded(lambda: _capture(store, refs), "capture", notes)
    grading = grading or _loaded(lambda: _grading(store, refs), "grading", notes)
    case_id = refs.case_id or (capture.case_id if capture else None)
    case_id = case_id or (grading.case_id if grading else None)
    case = _loaded(lambda: _case(store, case_id), "case", notes) if case_id else None
    graded_id = grading.graded_case_id if grading else None
    graded = (
        _loaded(lambda: _case(store, graded_id), "graded case", notes)
        if graded_id is not None and graded_id != case_id
        else None
    )
    return AttemptMaterial(
        run_id=refs.run_id,
        attempt_id=refs.attempt_id,
        events=events,
        case_id=case_id,
        case=case,
        graded_case=graded,
        capture=capture,
        grading=grading,
        stop_reason=refs.stop_reason,
        notes=tuple(notes),
    )
