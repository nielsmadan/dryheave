import os
import sys
import time
import traceback
from collections.abc import Callable, Mapping
from collections.abc import Set as AbstractSet
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import Literal
from uuid import uuid4

import psutil
from pydantic import JsonValue

from dryheave.attempt_layout import (
    AGENT_HOME,
    RECOVERY_TERMINAL,
    ROLES,
    SCRATCH,
    SETUP,
    SIMULATED_USER,
    TERMINAL,
)
from dryheave.bench_models import (
    FrozenBench,
    ScoringConfig,
    TrialSpec,
    done_check_judge_recipe,
)
from dryheave.benches import load_role
from dryheave.cases import (
    FollowUpStep,
    load_case,
    must_criteria,
    phase_criteria,
    saved_files_limits,
)
from dryheave.done_checks import (
    DONE_CHECKS_DIR,
    DoneCheckRequest,
    DoneCheckResult,
    run_done_check,
)
from dryheave.drivers.artifacts import ArtifactWriter
from dryheave.drivers.auth import RuntimeBindings
from dryheave.drivers.base import TerminalTimeoutError
from dryheave.drivers.dialogs import (
    awaits_screen,
    delivered_prompt,
    menu_unsent,
    review_may_follow,
    screen_identity,
)
from dryheave.drivers.fake import FakeEventSource
from dryheave.drivers.log_source import NativeLogSource, native_log_root
from dryheave.drivers.models import (
    CleanupReport,
    DriverLimits,
    LaunchObservation,
    Observation,
    ProcessIdentity,
    QuestionDialog,
    Screen,
    ScreenAction,
    StalledCall,
    UsageObservation,
)
from dryheave.drivers.session import (
    SCREEN_ACTION_REFUSED,
    SCREEN_KEY_UNCERTAIN,
    SCREEN_WAIT_EXPIRED,
    DriverSession,
)
from dryheave.drivers.stalls import format_stall_message
from dryheave.drivers.tui_test import TuiTestTerminal
from dryheave.errors import DryheaveError, InputError
from dryheave.feedback_loop import (
    DONE_CHECK_EVENT,
    DONE_CHECK_INTENT_EVENT,
    NUDGE_EVENT,
    blocking_phase,
    dialog_source,
    done_check_verdict,
    done_checks_enabled,
    follow_up_steps,
    next_feedback_action,
    nudged_criteria,
)
from dryheave.filesystem import ensure_directory
from dryheave.fixture_agent import FixtureTerminal
from dryheave.judges import (
    DoneCheck,
    NudgeEvent,
    TranscriptEntry,
    judge_transcript_from_events,
)
from dryheave.models import AgentKind, JournalEvent, ObjectKind, StrictModel, TrialStage
from dryheave.process_ownership import ProcessOwner
from dryheave.processes import CommandControl, run_command
from dryheave.profile_launch import (
    LaunchOptions,
    LiveSnapshots,
    launch_environment,
    materialize_profile,
)
from dryheave.profile_models import LiveConfigManifest
from dryheave.repositories import materialize_repository
from dryheave.role_calls import (
    TEXT_DIALOG_EMPTY,
    CallContext,
    dialog_problem,
    dialog_projection,
    dialog_selection,
    invoke_role,
    is_empty_reply,
    is_role_limit_error,
    menu_as_turn,
    screen_answer,
    screen_projection,
    simulated_user_projection,
    with_answered_menus,
)
from dryheave.role_models import (
    CORRECTION_RULE,
    AnsweredMenu,
    DialogPrompt,
    DialogueMessage,
    NudgedCriterion,
    RoleCall,
    RoleRecipe,
    SimulatedUserDecision,
)
from dryheave.runner_models import (
    AttemptState,
    CapturedAttempt,
    FeedbackEvent,
    FeedbackProgress,
    FeedbackRecord,
    QuarantinedCapture,
)
from dryheave.runner_state import SCRATCH_DIRECTORY, ExecutionJournal
from dryheave.saved_files import EVIDENCE_LIMITS, SavedFilesBuilder, save_files
from dryheave.saved_files_models import SavedFileOmission, SavedFiles
from dryheave.serialization import canonical_json, digest, parse_model
from dryheave.storage import ObjectStore
from dryheave.voices import load_frozen_voice

type SubmissionPolicy = Literal["conversation", "curated-native-command"]

DONE_CHECK_ATTEMPTS = 2
DONE_CHECK_SECONDS = 600
STOP_WITH_FINDINGS = "stop_with_findings"
STOP_CORRECTION = (
    "You answered stop, but the result does not match what nudges asks for yet. Do not stop: "
    "tell the assistant, in this user's words, that it does not match what you want yet and "
    "say again what nudges asks for, as a wish and never as a finding about the result, "
    "without adding wishes or details and without claiming to have run, tried, tested or seen "
    "anything."
)
FALLBACK_NUDGE_REPLY = "It still doesn't match what I described."
FALLBACK_DECISION = SimulatedUserDecision(
    action="reply",
    text=FALLBACK_NUDGE_REPLY,
    reason="Fallback nudge: the simulated user stopped twice although "
    "the done check found problems.",
)
FEEDBACK_EVENT = "feedback"
STALLED_CALL_EVENT = "stalled-call"
INVALID_DIALOG_ANSWER = "invalid_dialog_answer"
INVALID_DIALOG_PREFIX = f"{INVALID_DIALOG_ANSWER}: "
INVALID_SCREEN_ANSWER = "invalid_screen_answer"
PLAIN_WITH_CHOICES = "plain_reply_with_choices"
PLAIN_CHOICES_CORRECTION = (
    "Your reply included choices, but there is no selection dialog. Put your entire answer "
    "in text and leave choices empty."
)
RETRIED_REJECTIONS = frozenset({STOP_WITH_FINDINGS, "empty_reply", PLAIN_WITH_CHOICES})
SCREEN_ACTIONS = 8
SCREEN_WAITS = 4
SCREEN_STEPS = 32
SCREEN_WAIT_SECONDS = 60.0
TURN_PENDING = frozenset({"working", "accepted", "delivery_uncertain"})
SCREEN_UNSETTLED = frozenset({"cancelled", "timeout", "exited", "error"})


def _unanswered(error: str | None) -> bool:
    return error == INVALID_SCREEN_ANSWER or (error or "").startswith(INVALID_DIALOG_PREFIX)


def _correction(error: str | None) -> str | None:
    if error == STOP_WITH_FINDINGS:
        return STOP_CORRECTION
    if error == PLAIN_WITH_CHOICES:
        return PLAIN_CHOICES_CORRECTION
    if error is None or not error.startswith(INVALID_DIALOG_PREFIX):
        return None
    return f"Your answer to the dialog was rejected: {error.removeprefix(INVALID_DIALOG_PREFIX)}."


@dataclass(frozen=True)
class ScreenTally:
    identity: tuple[str, ...]
    before: frozenset[str]
    screen: str
    sent: tuple[ScreenAction, ...] = ()
    target: str | None = None
    acted: int = 0
    waited: int = 0
    wait_until: float | None = None

    @property
    def pressed(self) -> bool:
        return bool(self.sent)


@dataclass(frozen=True)
class DialogAsk:
    prompt: DialogPrompt | None
    if_asked: str | None
    dialogue: tuple[DialogueMessage, ...]
    screen: str | None = None

    @property
    def user_messages(self) -> int:
        return sum(message.role == "user" for message in self.dialogue)


def _declined_dialog(decision: SimulatedUserDecision | None, dialog: DialogAsk | None) -> bool:
    return (
        dialog is not None
        and dialog.prompt is not None
        and decision is not None
        and decision.action == "stop"
        and decision.stop_kind == "declined"
    )


def _combine_cleanup(*reports: CleanupReport) -> CleanupReport:
    owned = {(item.pid, item.created): item for report in reports for item in report.owned}
    survivors = {(item.pid, item.created): item for report in reports for item in report.survivors}
    return CleanupReport(
        terminal_closed=all(report.terminal_closed for report in reports),
        known_writers_stopped=not survivors
        and all(report.known_writers_stopped for report in reports),
        logs_drained=all(report.logs_drained for report in reports),
        owned=tuple(owned.values()),
        survivors=tuple(survivors.values()),
        errors=tuple(
            dict.fromkeys(
                error
                for report in reports
                for error in report.errors
                if not is_role_limit_error(error)
            )
        ),
        coverage="fixture"
        if all(report.coverage == "fixture" for report in reports)
        else "partial-native",
    )


def feedback_progress(
    steps: tuple[FollowUpStep, ...],
    events: tuple[JournalEvent, ...],
    attempt_id: str,
    *,
    enabled: bool,
) -> FeedbackProgress | None:
    records = tuple(
        parse_model(canonical_json(event.data), FeedbackRecord)
        for event in events
        if event.attempt_id == attempt_id and event.event == FEEDBACK_EVENT
    )
    if not enabled and not records:
        return None
    return FeedbackProgress(
        follow_ups=tuple(step.follow_up_id for step in steps),
        position=records[-1].position if records else 0,
        events=tuple(record.event for record in records),
    )


def describe_error(error: BaseException) -> str:
    frames = traceback.extract_tb(error.__traceback__)
    origin = f" ({Path(frames[-1].filename).name}:{frames[-1].lineno})" if frames else ""
    return f"{type(error).__name__}: {error}{origin}"


def _default_progress(message: str) -> None:
    print(f"dryheave: {message}", file=sys.stderr, flush=True)


class TrialExecution:
    def __init__(  # noqa: PLR0913
        self,
        store: ObjectStore,
        journal: ExecutionJournal,
        bench: FrozenBench,
        trial: TrialSpec,
        state: AttemptState,
        cancelled: Event,
        *,
        progress: Callable[[str], None] | None = None,
    ) -> None:
        if journal.options is None:
            raise InputError("Run execution options are missing.")
        self.store, self.journal, self.bench, self.trial = store, journal, bench, trial
        self.state, self.cancelled = state, cancelled
        self._progress = progress or _default_progress
        self.options = journal.options.for_case(trial.case_id)
        self.root = journal.attempt_root(state)
        self.workspace = journal.workspace_path(state)
        self.case = load_case(store, trial.case_id)
        self.content = self.case.frozen.case
        self.voice = load_frozen_voice(store, self.case.frozen.voice_id)
        self.recipe = load_role(
            store, bench.simulated_user_id, RoleRecipe, ObjectKind.SIMULATED_USER
        )
        self.done_check_judge = (
            done_check_judge_recipe(
                load_role(store, bench.scoring_id, ScoringConfig, ObjectKind.SCORING)
            )
            if done_checks_enabled(self.options)
            else None
        )
        self.steps = follow_up_steps(self.content, self.options)
        self.position = state.follow_up_position or 0
        self.done_checks = 0
        self.done_check_seconds = 0.0
        self.checked: list[DoneCheck] = []
        self.pending: FeedbackEvent | None = None
        self.pending_nudge: tuple[NudgeEvent, FeedbackEvent] | None = None
        self.done_check_root = journal.journal.path / DONE_CHECKS_DIR / state.attempt_id
        self.driver: DriverSession | None = None
        self.terminal: TuiTestTerminal | None = None
        self.dialogue: list[DialogueMessage] = []
        self.answered_menus: tuple[AnsweredMenu, ...] = ()
        self.held_menus: tuple[AnsweredMenu, ...] = ()
        self.observation: Observation | None = None
        self.accepted = self.deliveries = 0
        self.agent_seconds: float | None = 0.0
        self.setup_seconds: float | None = None
        self.recovered = False
        self.started: float | None = None
        self.deadline = 0.0
        self.errors: list[str] = []
        self.cleanup = CleanupReport(
            terminal_closed=True,
            known_writers_stopped=True,
            logs_drained=True,
            coverage="fixture" if self.options.mode == "offline-fixture" else "partial-native",
        )
        self.usage = UsageObservation(
            records=(), unattributed=(), session_graph={}, missing_session_usage=()
        )
        self.stalled_calls: tuple[StalledCall, ...] = ()

    def _on_stall(self, call: StalledCall, idle_seconds: float) -> None:
        self.journal.record(
            self.state,
            STALLED_CALL_EVENT,
            call.model_dump(mode="json") | {"idle_seconds": idle_seconds},
        )
        self._progress(format_stall_message(call, idle_seconds=idle_seconds))

    def update(self, **changes: object) -> None:
        self.state = self.state.model_copy(update=changes)
        self.journal.save(self.state)

    def own(self, identities: tuple[ProcessIdentity, ...]) -> None:
        self.state = self.journal.own(self.state, identities)

    def _transport_event(self, name: str, model: StrictModel | dict[str, JsonValue]) -> None:
        if isinstance(model, LaunchObservation):
            self.update(launch=model)
        if self.terminal is not None:
            self.terminal.owner.publish(self.own, force=isinstance(model, LaunchObservation))

    def _setup(self, inherited: Mapping[str, str]) -> None:
        started = time.monotonic()
        deadline = started + self.content.limits.setup_seconds
        evidence = ArtifactWriter(self.root / SETUP, 16 * 1024 * 1024)
        owner = ProcessOwner()

        def claim(pid: int) -> None:
            owner.add(psutil.Process(pid))
            publish(force=True)

        def publish(*, force: bool = False) -> None:
            owner.publish(self.own, force=force)

        try:
            for command in self.content.start.setup:
                if self.cancelled.is_set() or time.monotonic() >= deadline:
                    raise InputError("Setup cancelled or exhausted its overall deadline.")
                environment = {
                    name: inherited[name]
                    for name in ("PATH", "HOME", "LANG", "LC_ALL")
                    if name in inherited
                }
                for reference in command.environment:
                    if reference.name not in inherited:
                        raise InputError(f"Missing setup environment reference: {reference.name}.")
                    environment[reference.name] = inherited[reference.name]
                evidence.record("intent", command)
                self.journal.evidence(self.state, "setup-intent", command)
                result = run_command(
                    command,
                    self.workspace,
                    environment=environment,
                    on_start=claim,
                    control=CommandControl(
                        cancelled=self.cancelled, deadline=deadline, on_poll=publish
                    ),
                )
                evidence.record(
                    "result",
                    {
                        "returncode": result.returncode,
                        "outcome": result.outcome,
                        "stdout": result.stdout.decode(errors="replace"),
                        "stderr": result.stderr.decode(errors="replace"),
                    },
                )
                if result.returncode or result.outcome != "exited":
                    raise InputError(
                        "Setup command failed; retained evidence describes the outcome."
                    )
        finally:
            self.setup_seconds = time.monotonic() - started
            owner.flush(self.own)
            self.cleanup = owner.stop(timeout=3, terminal_closed=True).model_copy(
                update={"logs_drained": True}
            )
            publish(force=True)
            evidence.record("cleanup", self.cleanup)
            if not self.cleanup.known_writers_stopped:
                raise InputError("Setup cleanup could not stop every known writer.")

    def _driver(self) -> DriverSession:
        if self.state.launch_plan is None:
            raise InputError("Driver needs a saved launch plan.")
        limits = DriverLimits.for_duration(float(self.content.limits.agent_seconds))
        artifacts = ArtifactWriter(self.root / TERMINAL, limits.max_artifact_bytes)
        if self.options.mode == "offline-fixture":
            source = FakeEventSource([])
            return DriverSession(
                FixtureTerminal(self.bench.fixture, source, self.state.launch_plan.agent),
                source,
                artifacts,
                agent=self.state.launch_plan.agent,
                limits=limits,
                cancelled=self.cancelled,
                on_stall=self._on_stall,
                workspace_root=str(self.workspace),
            )
        if self.options.runtime_root is None:
            raise InputError("Native mode requires an explicit short runtime root.")
        runtime = Path(self.options.runtime_root) / uuid4().hex[:10]
        terminal = TuiTestTerminal(runtime, limits=limits)
        self.terminal = terminal
        terminal.artifacts.on_record = self._transport_event
        self.update(
            runtime=runtime.name,
            runtime_parent=str(runtime.parent),
            terminal_session=terminal.session,
        )
        source_native = NativeLogSource(
            native_log_root(
                Path(self.state.launch_plan.config_roots["config"]),
                self.state.launch_plan.agent,
            ),
            self.state.launch_plan.agent,
            artifacts,
            limits=limits,
        )
        return DriverSession(
            terminal,
            source_native,
            artifacts,
            agent=self.state.launch_plan.agent,
            limits=limits,
            cancelled=self.cancelled,
            on_stall=self._on_stall,
            workspace_root=str(self.workspace),
        )

    def execute(
        self, inherited: Mapping[str, str], manifests: Mapping[AgentKind, LiveConfigManifest]
    ) -> None:
        try:
            self.update(stage=TrialStage.PREPARING)
            ensure_directory(self.root)
            materialize_repository(self.store, self.case.frozen.source.repository, self.workspace)
            self._setup(inherited)
            plan = materialize_profile(
                self.store,
                self.trial.profile_id,
                self.root / AGENT_HOME,
                self.workspace,
                LaunchOptions(
                    strict=self.options.strict,
                    probe_version=True,
                    live=LiveSnapshots(self.journal.journal.path, manifests),
                ),
            )
            self.update(launch_plan=plan)
            if not plan.launchable:
                raise InputError("Frozen profile preflight is not launchable.")
            if self.cancelled.is_set():
                raise InputError("Agent cancelled before launch.")
            self.started = time.monotonic()
            self.deadline = self.started + self.content.limits.agent_seconds
            self.driver = self._driver()
            with RuntimeBindings(plan, inherited), self.driver:
                self.update(stage=TrialStage.LAUNCHING, launch_attempted=True)
                observation = self.driver.start(plan, launch_environment(plan, inherited))
                self.update(launch=self.driver.launch, stage=TrialStage.INTERACTING)
                self.observation = observation
                self._interact(inherited)
        except KeyboardInterrupt:
            self.cancelled.set()
            self.update(stop_reason="cancelled")
        except TerminalTimeoutError:
            self.update(stop_reason="cancelled" if self.cancelled.is_set() else "timeout")
        except (DryheaveError, OSError, psutil.Error) as error:
            self.errors.append(describe_error(error))
            self.update(stop_reason="cancelled" if self.cancelled.is_set() else "error")
        finally:
            self.stop()
        self.capture()

    def _interact(self, inherited: Mapping[str, str]) -> None:
        if self.driver is None or self.observation is None:
            raise InputError("Interaction needs a started driver.")
        if self.observation.state != "ready":
            self.update(stop_reason=self._stop_reason(self.observation))
            return
        prompt: str = self.content.start.opening_prompt
        policy: SubmissionPolicy = self.bench.initial_input_policy
        while True:
            if self.cancelled.is_set() or time.monotonic() >= self.deadline:
                self.update(stop_reason="cancelled" if self.cancelled.is_set() else "timeout")
                return
            submission = self.driver.prepare(prompt, policy=policy)
            self.update(submission=submission)
            self.journal.evidence(self.state, "submission-intent", submission)
            self.deliveries += 1
            delivered = self.accepted
            self.observation = self.driver.deliver(submission)
            if awaits_screen(self.observation) and self.driver.enter_attempted:
                self.observation = self._dialogs(inherited, prompt, delivered)
            previous = self.accepted
            self.accepted = self.driver.accepted_count
            if self.accepted > previous:
                self.dialogue.append(DialogueMessage(role="user", text=prompt))
            if self.observation.text:
                self.dialogue.append(DialogueMessage(role="assistant", text=self.observation.text))
            self.journal.journal.append(
                "interaction",
                {
                    "prompt": prompt,
                    "observation": self.observation.model_dump(mode="json"),
                    "accepted_turns": self.accepted,
                    "delivery_attempts": self.deliveries,
                },
                trial_id=self.state.trial_id,
                attempt_id=self.state.attempt_id,
            )
            if self.accepted > previous:
                self._accept_pending()
            self._drop_pending()
            if self.observation.state not in {"completed", "question"}:
                self.update(
                    stop_reason=self.state.stop_reason or self._stop_reason(self.observation)
                )
                return
            if self.accepted >= self.options.budget.max_turns:
                self.update(stop_reason="turn_budget")
                return
            following = self._follow(inherited)
            if following is None:
                return
            prompt, policy = following

    def _dialogs(self, inherited: Mapping[str, str], prompt: str, delivered: int) -> Observation:
        observation = self.observation
        if self.driver is None or observation is None:
            raise InputError("Dialog answers need a started driver.")
        self.driver.observe_turn()
        self.accepted = self.driver.accepted_count
        if self.accepted > delivered:
            self.dialogue.append(DialogueMessage(role="user", text=prompt))
            self._accept_pending()
        self.held_menus = ()
        refreshed = False
        while awaits_screen(observation):
            interruption = self._interruption()
            if interruption is not None:
                self.update(stop_reason=interruption)
                return observation
            asked = self.driver.question()
            screen = None if asked is not None else self.driver.screen()
            if asked is not None:
                answered = self._answer_dialog(inherited, asked, prompt, delivered)
            elif screen is not None:
                answered = self._answer_screen(inherited, screen, prompt, delivered)
            elif refreshed:
                return observation
            else:
                refreshed = True
                observation = self.driver.reconcile(wait=True)
                continue
            if answered is None:
                return observation
            observation, refreshed = answered, False
            if self.state.stop_reason is not None:
                return observation
        return observation

    def _ask(
        self, prompt: str, delivered: int, *, dialog: DialogPrompt | None, screen: str | None
    ) -> tuple[DialogAsk, str]:
        source = dialog_source(
            self.steps, self.position + 1 if self.pending is not None else self.position
        )
        return DialogAsk(
            prompt=dialog,
            screen=screen,
            if_asked=source.if_asked if source is not None else None,
            dialogue=tuple(self.dialogue)
            if self.accepted > delivered
            else (*self.dialogue, DialogueMessage(role="user", text=prompt)),
        ), source.follow_up_id if source is not None else "dialog"

    def _answer_dialog(
        self, inherited: Mapping[str, str], asked: QuestionDialog, prompt: str, delivered: int
    ) -> Observation | None:
        if self.driver is None:
            raise InputError("Dialog answers need a started driver.")
        dialog, follow_up_id = self._ask(
            prompt,
            delivered,
            dialog=DialogPrompt(
                question=asked.question,
                options=asked.options,
                multi_select=asked.multi_select,
                allows_text=asked.allows_text,
            ),
            screen=None,
        )
        before = {call.call_id for call in self.state.calls}
        plain_menu = menu_as_turn(self.recipe, dialog.prompt)
        decision = self._simulated_user_turn(inherited, dialog=dialog)
        selection = (
            None
            if decision is None or dialog.prompt is None
            else dialog_selection(dialog.prompt, decision, plain_menu=plain_menu)
        )
        if selection is None:
            return None
        answered = self.driver.answered
        observation = self.driver.answer(asked, selection)
        menu = AnsweredMenu(
            after_user_message=dialog.user_messages,
            question=asked.question,
            choices=selection.choices,
            text=selection.text,
        )
        if self.driver.answered > answered:
            self._answered(follow_up_id, before, menu)
        elif awaits_screen(observation):
            self.held_menus += (menu,)
        return observation

    def _answer_screen(
        self, inherited: Mapping[str, str], screen: Screen, prompt: str, delivered: int
    ) -> Observation:
        driver = self.driver
        if driver is None:
            raise InputError("Screen answers need a started driver.")
        tally = ScreenTally(screen_identity(screen.text), self._call_ids(), screen.text)
        steps = 0
        current = screen
        while True:
            if current.exited is not None:
                return driver.exit_observation(current)
            interruption = self._interruption()
            if interruption is not None:
                return self._screen_stop(current, interruption, "Screen answering was interrupted.")
            if (
                steps >= SCREEN_STEPS
                or tally.acted >= SCREEN_ACTIONS
                or tally.waited >= SCREEN_WAITS
            ):
                return self._screen_stop(
                    current, "needs_input", "The screen stayed open after its bounded answer steps."
                )
            dialog, follow_up_id = self._ask(prompt, delivered, dialog=None, screen=current.text)
            decision = self._simulated_user_turn(inherited, dialog=dialog)
            if decision is None:
                return self._screen_stop(
                    current, None, "The simulated user did not answer the screen."
                )
            if decision.screen_kind == "approval":
                return self._screen_stop(
                    current,
                    "needs_input",
                    "The simulated user judged the screen a permission prompt; it was not answered.",
                    state="approval",
                )
            steps += 1
            sent = driver.screen_actions
            if decision.screen_kind == "busy" or decision.screen_action is None:
                until = tally.wait_until or time.monotonic() + SCREEN_WAIT_SECONDS
                tally = replace(tally, waited=tally.waited + 1, wait_until=until)
                observation = driver.await_change(current.text, until)
            else:
                tally = replace(tally, acted=tally.acted + 1)
                observation = driver.act(
                    decision.screen_action, current.text, decision.screen_target
                )
            if decision.screen_action is not None and driver.screen_actions > sent:
                tally = replace(
                    tally,
                    sent=(*tally.sent, decision.screen_action),
                    target=decision.screen_target,
                )
            self.journal.record(
                self.state,
                "screen-step",
                {
                    "call_id": self.state.calls[-1].call_id,
                    "screen_kind": decision.screen_kind,
                    "action": None
                    if decision.screen_action is None
                    else decision.screen_action.model_dump(mode="json"),
                    "target": decision.screen_target,
                    "state": observation.state,
                    "reason": observation.reason,
                },
            )
            if observation.reason in {SCREEN_ACTION_REFUSED, SCREEN_WAIT_EXPIRED}:
                return self._screen_stop(
                    current, "needs_input", observation.reason, state=observation.state
                )
            following = driver.screen() if awaits_screen(observation) else None
            if following is None or screen_identity(following.text) != tally.identity:
                shown = following or Screen(text=observation.text, exited=None)
                unsent = review_may_follow(current.text) and menu_unsent(shown)
                entered = (
                    tally.pressed
                    and (
                        following is not None or screen_identity(observation.text) != tally.identity
                    )
                    and observation.state not in SCREEN_UNSETTLED
                    and observation.reason != SCREEN_KEY_UNCERTAIN
                )
                menu = AnsweredMenu(
                    after_user_message=dialog.user_messages,
                    screen=tally.screen.strip(),
                    screen_target=tally.target,
                    screen_actions=tally.sent,
                )
                if entered and unsent:
                    self.held_menus += (menu,)
                elif entered:
                    self._answered(follow_up_id, tally.before, menu)
                tally = ScreenTally(
                    () if following is None else screen_identity(following.text),
                    tally.before if unsent else self._call_ids(),
                    shown.text,
                )
            if following is None:
                return (
                    driver.reconcile(wait=True)
                    if observation.state in TURN_PENDING
                    else observation
                )
            current = following

    def _call_ids(self) -> frozenset[str]:
        return frozenset(call.call_id for call in self.state.calls)

    def _screen_stop(
        self, screen: Screen, stop_reason: str | None, reason: str, *, state: str = "unsupported"
    ) -> Observation:
        if stop_reason is not None:
            self.update(stop_reason=stop_reason)
        driver = self.driver
        return Observation.model_validate(
            {
                "state": state,
                "reason": reason,
                "submission_id": driver.submission.submission_id
                if driver is not None and driver.submission is not None
                else None,
                "session_id": driver.root_session_id if driver is not None else None,
                "text": screen.text,
            }
        )

    def _answered(self, follow_up_id: str, before: AbstractSet[str], menu: AnsweredMenu) -> None:
        self.answered_menus += (*self.held_menus, menu)
        self.held_menus = ()
        self._record(
            FeedbackEvent(
                follow_up_id=follow_up_id,
                kind="dialog",
                outcome="answered",
                turn=self.driver.accepted_count if self.driver is not None else self.accepted,
                call_ids=tuple(
                    call.call_id
                    for call in self.state.calls
                    if call.call_id not in before and call.role == "simulated_user"
                ),
            )
        )

    def _follow(self, inherited: Mapping[str, str]) -> tuple[str, SubmissionPolicy] | None:
        if self.driver is not None and self.driver.completed_at_limit:
            if done_checks_enabled(self.options):
                return self._done_point(inherited)
            self.update(stop_reason="timeout")
            return None
        decision = self._simulated_user_turn(inherited)
        if decision is None:
            return None
        if decision.action == "reply":
            return decision.text, "conversation"
        if not done_checks_enabled(self.options) or decision.stop_kind != "done":
            self.update(stop_reason="simulated_user_stop")
            return None
        return self._done_point(inherited)

    def _done_point(self, inherited: Mapping[str, str]) -> tuple[str, SubmissionPolicy] | None:
        if self.done_checks >= self.options.budget.max_done_checks:
            stop = (
                "timeout"
                if self.driver is not None and self.driver.completed_at_limit
                else "done_check_budget"
            )
            self.update(stop_reason=stop)
            return None
        check = self._check(inherited)
        if check is None:
            return None
        verdicts = {item.criterion_id: item.verdict for item in check.judgments}
        action = next_feedback_action(self.content, self.steps, self.position, verdicts)
        if action == "complete":
            self.update(stop_reason="done_check_passed")
            return None
        if self.driver is not None and self.driver.completed_at_limit:
            self.update(stop_reason="timeout")
            return None
        if action == "deliver_prompt":
            step = self.steps[self.position]
            delivered = delivered_prompt(self._agent(), step.prompt)
            self.pending = FeedbackEvent(
                follow_up_id=step.follow_up_id,
                kind="follow_up",
                outcome="sent",
                turn=self.accepted,
                delivered_text=None if delivered == step.prompt else delivered,
            )
            return delivered, ("curated-native-command" if step.slash else "conversation")
        phase = blocking_phase(self.content, verdicts)
        if phase is None:
            raise InputError("A nudge needs a phase with an unmet must criterion.")
        crashed = set(check.crashed)
        nudges = tuple(
            NudgedCriterion(
                criterion_id=item.criterion.id,
                user_knows=item.criterion.user_knows or "",
                outcome="check crashed" if item.criterion.id in crashed else "not met",
            )
            for item in nudged_criteria(self.content, phase, verdicts)
        )
        return self._nudge(phase, nudges, inherited)

    def _agent(self) -> AgentKind:
        if self.state.launch_plan is None:
            raise InputError("Follow-up delivery needs a saved launch plan.")
        return self.state.launch_plan.agent

    def _nudge(
        self, phase: str, nudges: tuple[NudgedCriterion, ...], inherited: Mapping[str, str]
    ) -> tuple[str, SubmissionPolicy] | None:
        before = {call.call_id for call in self.state.calls}
        decision = self._simulated_user_turn(inherited, nudges=nudges)
        if decision is None or decision.action != "reply":
            return None
        made = tuple(
            call.call_id
            for call in self.state.calls
            if call.call_id not in before and call.role == "simulated_user"
        )
        fallback = decision is FALLBACK_DECISION
        handed = tuple(item.criterion_id for item in nudges)
        nudge = NudgeEvent(
            call_id=made[-1],
            phase=phase,
            criterion_ids=handed,
            cited=() if fallback else decision.criterion_ids,
            cause="fallback" if fallback else "simulated_user",
            turn=self.accepted,
            accepted=False,
        )
        self.journal.record(self.state, NUDGE_EVENT, nudge.model_dump(mode="json"))
        self.pending_nudge = (
            nudge,
            FeedbackEvent(
                follow_up_id=phase,
                kind="done_check",
                outcome="nudged",
                turn=self.accepted,
                failed_criteria=handed,
                call_ids=made,
            ),
        )
        return decision.text, "conversation"

    def _accept_pending(self) -> None:
        if self.pending is not None:
            self._advance(self.pending, self.position + 1)
            self.pending = None
        if self.pending_nudge is not None:
            nudge, requested = self.pending_nudge
            accepted = nudge.model_copy(update={"accepted": True})
            self.journal.record(self.state, NUDGE_EVENT, accepted.model_dump(mode="json"))
            self._record(requested)
            self.pending_nudge = None

    def _drop_pending(self) -> None:
        self.pending = self.pending_nudge = None

    def _advance(self, event: FeedbackEvent, position: int) -> None:
        self.journal.record(
            self.state,
            FEEDBACK_EVENT,
            FeedbackRecord(event=event, position=position).model_dump(mode="json"),
        )
        self.position = position
        self.update(follow_up_position=position)

    def _record(self, event: FeedbackEvent) -> None:
        self.journal.record(
            self.state,
            FEEDBACK_EVENT,
            FeedbackRecord(event=event, position=self.position).model_dump(mode="json"),
        )

    def _interruption(self) -> str | None:
        if self.cancelled.is_set():
            return "cancelled"
        return "timeout" if time.monotonic() >= self.deadline else None

    def _check(self, inherited: Mapping[str, str]) -> DoneCheck | None:
        self.done_checks += 1
        done_check_id = "d-" + uuid4().hex
        scratch = self.store.root / SCRATCH_DIRECTORY
        privates = tuple(scratch / f"done-check-{uuid4().hex}" for _ in range(DONE_CHECK_ATTEMPTS))
        self.journal.record(
            self.state,
            DONE_CHECK_INTENT_EVENT,
            {
                "done_check_id": done_check_id,
                "turn": self.accepted,
                "private": [f"{SCRATCH_DIRECTORY}/{path.name}" for path in privates],
            },
        )
        started = time.monotonic()
        provisional = float(
            max(
                DONE_CHECK_SECONDS,
                self.done_check_judge.budget.total_seconds if self.done_check_judge else 0,
            )
        )
        deadline = started + provisional
        if self.driver is not None:
            self.driver.extend_deadline(provisional)
            self.driver.pause_stalls()
        calls: list[RoleCall] = []
        judged = 0
        seconds = 0.0
        result: DoneCheckResult | None = None
        try:
            for index in range(DONE_CHECK_ATTEMPTS):
                observed = self._observed_events()
                attempt, made = self._check_once(
                    done_check_id, inherited, privates[index], judged, deadline
                )
                judged += made
                calls.extend(attempt.calls)
                seconds += attempt.seconds
                if self._observed_events() == observed:
                    result = attempt
                    break
        finally:
            if self.driver is not None:
                self.driver.resume_stalls()
            self._exclude(time.monotonic() - started, provisional=provisional)
        if result is None:
            result = DoneCheckResult(
                check=self._unavailable(done_check_id, "events_arrived"), calls=(), seconds=0
            )
        result = result.model_copy(update={"calls": tuple(calls), "seconds": seconds})
        check = result.check
        self.journal.record(self.state, DONE_CHECK_EVENT, check.model_dump(mode="json"))
        verdicts = {item.criterion_id: item.verdict for item in check.judgments}
        unmet = tuple(
            item.criterion.id
            for item in must_criteria(self.content)
            if verdicts.get(item.criterion.id) == "unmet"
        )
        self._record(
            FeedbackEvent(
                follow_up_id=done_check_id,
                kind="done_check",
                outcome=done_check_verdict(self.content, self.steps, self.position, check),
                turn=self.accepted,
                failed_criteria=unmet,
                call_ids=tuple(call.call_id for call in result.calls),
                seconds=result.seconds,
            )
        )
        if check.status == "unavailable":
            self.update(stop_reason=self._interruption() or "done_check_unavailable")
            return None
        self.checked.append(check)
        return check

    def _unavailable(self, done_check_id: str, error: str) -> DoneCheck:
        return DoneCheck(
            done_check_id=done_check_id,
            turn=self.accepted,
            snapshot_digest=None,
            input_digest=None,
            status="unavailable",
            error=error,
        )

    def _exclude(self, seconds: float, *, provisional: float = 0.0) -> None:
        elapsed = max(0.0, seconds)
        self.done_check_seconds += elapsed
        self.deadline += elapsed
        if self.driver is not None:
            self.driver.extend_deadline(elapsed - provisional)

    def _check_once(
        self,
        done_check_id: str,
        inherited: Mapping[str, str],
        private: Path,
        judged: int,
        deadline: float,
    ) -> tuple[DoneCheckResult, int]:
        intents: list[str] = []

        def context(call_deadline: float, runtime_root: Path) -> CallContext:
            call_id = "j-" + uuid4().hex
            intents.append(call_id)
            self.update(
                calls=(
                    *self.state.calls,
                    RoleCall(call_id=call_id, role="judge", status="intent"),
                )
            )
            return CallContext(
                call_id=call_id,
                index=judged + len(intents) - 1,
                deadline=call_deadline,
                cancelled=self.cancelled,
                inherited=inherited,
                on_identities=self.own,
                runtime_root=runtime_root,
            )

        request = DoneCheckRequest(
            store=self.store,
            case_id=self.trial.case_id,
            case=self.case,
            criteria=phase_criteria(self.content),
            workspace=self.workspace,
            transcript=self._transcript(),
            recipe=self.done_check_judge,
            scratch=self.store.root / SCRATCH_DIRECTORY,
            retained=self.done_check_root,
            call_context=context,
            deadline=deadline,
            cancelled=self.cancelled,
            on_identities=self.own,
            done_check_id=done_check_id,
            turn=self.accepted,
            previous=tuple(self.checked),
            private=private,
        )
        self._publish()
        try:
            result = run_done_check(request)
        except (DryheaveError, OSError) as error:
            result = DoneCheckResult(
                check=self._unavailable(done_check_id, type(error).__name__),
                calls=(),
                seconds=0,
            )
        finally:
            self._publish()
        settled = {call.call_id: call for call in result.calls}
        self.update(
            calls=tuple(
                settled.get(
                    call.call_id,
                    call.model_copy(update={"status": "interrupted"})
                    if call.call_id in intents and call.status == "intent"
                    else call,
                )
                for call in self.state.calls
            )
        )
        return result, len(intents)

    def _transcript(self) -> tuple[TranscriptEntry, ...]:
        workspace = str(self.workspace)
        roots = tuple(dict.fromkeys((workspace, os.path.realpath(workspace))))
        events = tuple(self.driver.events) if self.driver is not None else ()
        return judge_transcript_from_events(events, tuple(self.dialogue), roots)

    def _observed_events(self) -> int:
        if self.driver is None or self.driver.submission is None:
            return 0
        self.driver.reconcile()
        return len(self.driver.events)

    def _publish(self) -> None:
        if self.terminal is not None:
            self.terminal.owner.publish(self.own, force=True)

    @staticmethod
    def _stop_reason(observation: Observation) -> str:
        return (
            "needs_input"
            if observation.state in {"approval", "structured_input", "unsupported", "partial_input"}
            else observation.state
        )

    def _simulated_user_turn(
        self,
        inherited: Mapping[str, str],
        *,
        retry: bool = True,
        nudges: tuple[NudgedCriterion, ...] = (),
        dialog: DialogAsk | None = None,
        correction: str | None = None,
    ) -> SimulatedUserDecision | None:
        made = tuple(call for call in self.state.calls if call.role == "simulated_user")
        spent = sum(call.elapsed_seconds or 0 for call in made)
        if len(made) >= self.options.budget.max_user_replies:
            self.update(stop_reason="simulated_user_budget")
            return None
        if len(made) >= self.recipe.budget.max_calls or spent >= self.recipe.budget.total_seconds:
            self.update(stop_reason="role_budget")
            return None
        request = simulated_user_projection(
            self.content,
            self.voice,
            tuple(self.dialogue) if dialog is None else dialog.dialogue,
            self.trial.seed,
            recipe=self.recipe,
            nudges=nudges,
        )
        plain_menu = dialog is not None and menu_as_turn(self.recipe, dialog.prompt)
        if correction is not None:
            request = request.model_copy(update={"correction": correction})
            if not nudges and (dialog is None or plain_menu):
                request = request.model_copy(
                    update={"instruction": request.instruction + CORRECTION_RULE}
                )
        if dialog is not None and dialog.screen is not None:
            request = screen_projection(
                request, dialog.screen, dialog.if_asked, self.recipe.budget.max_input_bytes
            )
        elif dialog is not None and dialog.prompt is not None:
            request = dialog_projection(
                request,
                dialog.prompt,
                dialog.if_asked,
                self.recipe.budget.max_input_bytes,
                plain_menu=plain_menu,
            )
        request = with_answered_menus(
            request, self.answered_menus, self.recipe.budget.max_input_bytes
        )
        call_id = "c-" + uuid4().hex
        call = RoleCall(call_id=call_id, status="intent")
        index = len(made)
        self.update(calls=(*self.state.calls, call))
        self.journal.evidence(self.state, "role-intent", call)
        artifacts = ArtifactWriter(
            self.root / SIMULATED_USER / call_id,
            8 * self.recipe.budget.max_output_bytes + self.recipe.budget.max_input_bytes,
        )
        deadline = min(
            self.deadline,
            time.monotonic() + self.recipe.budget.total_seconds - spent,
            time.monotonic() + self.recipe.budget.call_seconds,
        )
        context = CallContext(
            call_id=call_id,
            index=index,
            deadline=deadline,
            cancelled=self.cancelled,
            inherited=inherited,
            on_identities=self.own,
            runtime_root=self.root / ROLES / call_id,
        )
        self._publish()
        try:
            call = invoke_role(self.recipe, request, artifacts, context)
        finally:
            self._replace_call(call.model_copy(update={"cleanup": context.cleanup}))
        rejection = (
            self._rejection(call.decision, nudges, dialog, plain_menu=plain_menu)
            if call.status == "completed"
            else INVALID_DIALOG_PREFIX + TEXT_DIALOG_EMPTY
            if plain_menu and call.error == "InputError" and is_empty_reply(self.recipe, artifacts)
            else None
        )
        if rejection is not None:
            call = call.model_copy(update={"status": "failed", "error": rejection})
            self._replace_call(call.model_copy(update={"cleanup": context.cleanup}))
        self.journal.evidence(self.state, "role-result", call)
        if call.status != "completed" or call.decision is None:
            stopped = (
                context.cleanup.known_writers_stopped
                if context.cleanup is not None
                else call.error in RETRIED_REJECTIONS or _unanswered(call.error)
            )
            if retry and stopped and self._interruption() is None:
                return self._simulated_user_turn(
                    inherited,
                    retry=False,
                    nudges=nudges,
                    dialog=dialog,
                    correction=_correction(call.error),
                )
            if call.error == STOP_WITH_FINDINGS and self._interruption() is None:
                self.journal.evidence(self.state, "simulated-user-fallback", FALLBACK_DECISION)
                return FALLBACK_DECISION
            declined = rejection is not None and _declined_dialog(call.decision, dialog)
            self.update(
                stop_reason=self._interruption() or ("needs_input" if declined else "role_error")
            )
            return None
        return call.decision

    @staticmethod
    def _rejection(
        decision: SimulatedUserDecision | None,
        nudges: tuple[NudgedCriterion, ...],
        dialog: DialogAsk | None,
        *,
        plain_menu: bool = False,
    ) -> str | None:
        if decision is None:
            return None
        if nudges and decision.action == "stop":
            return STOP_WITH_FINDINGS
        if dialog is not None and dialog.screen is not None:
            return None if screen_answer(decision) else INVALID_SCREEN_ANSWER
        if dialog is not None and dialog.prompt is not None:
            problem = dialog_problem(dialog.prompt, decision, plain_menu=plain_menu)
            return None if problem is None else INVALID_DIALOG_PREFIX + problem
        if decision.action == "reply" and decision.choices:
            return PLAIN_WITH_CHOICES
        return "empty_reply" if decision.action == "reply" and not decision.text.strip() else None

    def _replace_call(self, call: RoleCall) -> None:
        self.update(
            calls=tuple(call if item.call_id == call.call_id else item for item in self.state.calls)
        )

    def stop(self) -> None:
        if self.started is not None:
            self.agent_seconds = max(0.0, time.monotonic() - self.started - self.done_check_seconds)
        previous = self.cleanup
        try:
            self.update(
                stage=TrialStage.STOPPING,
                calls=tuple(
                    call.model_copy(update={"status": "interrupted"})
                    if call.status == "intent"
                    else call
                    for call in self.state.calls
                ),
            )
        finally:
            self._close_driver()
            self.cleanup = _combine_cleanup(
                previous,
                self.cleanup,
                *(call.cleanup for call in self.state.calls if call.cleanup is not None),
            )
        self.own(self.cleanup.owned)
        self.journal.evidence(self.state, "cleanup", self.cleanup)
        self.update(stop_reason=self.state.stop_reason or "interrupted")

    def _close_driver(self) -> None:
        if self.driver is not None:
            try:
                self.cleanup = self.driver.close()
                self.usage = self.driver.usage_snapshot()
            except (OSError, DryheaveError, psutil.Error) as error:
                self.errors.append(str(error))
                self.cleanup = CleanupReport(
                    terminal_closed=False,
                    known_writers_stopped=False,
                    errors=("driver_cleanup_failed",),
                )
            finally:
                with suppress(OSError, DryheaveError):
                    self.stalled_calls = self.driver.stall_snapshot(
                        at_timeout=self.state.stop_reason == "timeout"
                    )
            self.update(launch=self.driver.launch or self.state.launch)
        elif self.terminal is not None:
            self.cleanup = self.terminal.close()

    def capture(self) -> None:
        blobs: dict[str, bytes] = {}
        quiescent = self.cleanup.terminal_closed and self.cleanup.known_writers_stopped
        try:
            if not quiescent:
                raise InputError("Capture requires reconciled terminal and writer cleanup.")
            workspace, blobs = save_files(
                self.store,
                self.case.frozen.source.repository,
                self.workspace,
                saved_files_limits(self.case),
                self.root / SCRATCH,
            )
        except (OSError, DryheaveError):
            workspace = SavedFiles(
                complete=False,
                git_complete=False,
                omissions=(
                    SavedFileOmission(
                        path=".",
                        reason="capture_unavailable" if quiescent else "cleanup_unresolved",
                    ),
                ),
            )
        evidence, omissions = self._evidence() if quiescent else ({}, ("cleanup_unresolved",))
        blobs.update(evidence)
        captured = CapturedAttempt(
            run_id=self.journal.journal.metadata.run_id,
            bench_id=self.journal.journal.metadata.bench_id,
            trial_id=self.trial.trial_id,
            attempt_id=self.state.attempt_id,
            case_id=self.trial.case_id,
            profile_id=self.trial.profile_id,
            voice_id=self.case.frozen.voice_id,
            simulated_user_id=self.bench.simulated_user_id,
            scoring_id=self.bench.scoring_id,
            mode=self.options.mode,
            created_at=self.state.created_at,
            captured_at=datetime.now(UTC),
            agent_seconds=self.agent_seconds,
            setup_seconds=self.setup_seconds,
            interaction_coverage="partial" if self.recovered else "observed",
            stop_reason=self.state.stop_reason or "interrupted",
            last_observation=self.observation,
            accepted_turns=self.accepted,
            delivery_attempts=self.deliveries,
            dialogue=tuple(self.dialogue),
            launch_plan=self.state.launch_plan,
            launch=self.state.launch,
            cleanup=self.cleanup,
            usage=self.usage,
            role_calls=self.state.calls,
            feedback=feedback_progress(
                self.steps,
                self.journal.journal.events,
                self.state.attempt_id,
                enabled=done_checks_enabled(self.options),
            ),
            workspace=workspace,
            evidence_files={name: digest(content) for name, content in evidence.items()},
            evidence_omissions=omissions,
            errors=tuple(self.errors),
            stalled_calls=self.stalled_calls,
        )
        try:
            identifier = self.store.put(
                ObjectKind.CAPTURE, captured, files=blobs, references=(captured.bench_id,)
            )
        except DryheaveError as error:
            identifier = self.store.put(
                ObjectKind.QUARANTINE,
                QuarantinedCapture(failure=str(error), capture=captured),
                files=blobs,
            )
            self.update(
                stage=TrialStage.CAPTURED, quarantine_id=identifier, capture_error=str(error)
            )
            return
        self.update(stage=TrialStage.CAPTURED, capture_id=identifier)

    def _evidence(self) -> tuple[dict[str, bytes], tuple[str, ...]]:
        builder = SavedFilesBuilder(EVIDENCE_LIMITS)
        sources = [
            (name, self.root / name)
            for name in (SETUP, TERMINAL, SIMULATED_USER, RECOVERY_TERMINAL)
        ]
        if self.state.runtime is not None and self.state.runtime_parent is not None:
            sources.append(("transport", Path(self.state.runtime_parent) / self.state.runtime))
        sources.append((DONE_CHECKS_DIR, self.done_check_root))
        for name, root in sources:
            if not root.exists():
                if name == "transport":
                    builder.omit(name, "evidence_unavailable")
                continue
            try:
                paths = builder.walk(root)
                for path, mode in sorted(paths.items()):
                    builder.take(root, path, mode, prefix=f"evidence/{name}")
            except (OSError, DryheaveError):
                builder.omit(name, "evidence_unavailable")
        return builder.blobs, tuple(f"{item.path}:{item.reason}" for item in builder.omissions)
