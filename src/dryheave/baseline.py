import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import pairwise
from typing import Literal

from dryheave.baseline_tiers import Tier, TierTable
from dryheave.bench_models import FrozenBench
from dryheave.benches import load_bench
from dryheave.case_file import PATCH_FILE_LIMIT, SOLUTION_PATCH, CaseFile
from dryheave.cases import FrozenCase, must_criteria
from dryheave.criterion_metrics import derived_budget
from dryheave.doctor import credential_problem
from dryheave.errors import DryheaveError, InputError, NotFoundError
from dryheave.feedback_loop import done_check_records
from dryheave.integrity import load_grading
from dryheave.journals import RunStore
from dryheave.logs.base import LogEvent, Session
from dryheave.logs.user_events import classify_user_event
from dryheave.models import AgentKind, ObjectKind
from dryheave.report_models import AttemptReport
from dryheave.reports import attempt_counting, baseline_differences, report_run
from dryheave.result_models import report_word
from dryheave.runner import load_capture
from dryheave.runner_models import RunBudget
from dryheave.runner_state import ExecutionJournal
from dryheave.storage import ObjectStore

SignalName = Literal["turns", "minutes", "patch_lines", "must_criteria", "phases"]
TIERS: tuple[Tier, ...] = ("small", "medium", "large")
MAIN_SIGNALS: tuple[SignalName, ...] = ("turns", "minutes")
BASELINE_VARIANT = "baseline"
GAP_CAP_SECONDS = 600
SECONDARY_AGREEMENT = 2
MIN_TIMESTAMPS = 2
UNITS: dict[SignalName, str] = {
    "turns": "genuine user messages in the source session range",
    "minutes": "active minutes in the source session range (gaps capped at 10 minutes)",
    "patch_lines": "changed lines in solution.patch",
    "must_criteria": "must criteria",
    "phases": "phases",
}


@dataclass(frozen=True)
class Signal:
    name: SignalName
    value: int | None
    tier: Tier | None
    unknown_because: str | None = None

    def reason(self, table: TierTable) -> str:
        if self.value is None or self.tier is None:
            return f"{self.name}: unknown ({self.unknown_because})"
        medium, large = (getattr(item, self.name) for item in (table.medium, table.large))
        reach = {
            "small": f"below the medium threshold {medium}",
            "medium": f"reaches medium at {medium}, below large at {large}",
            "large": f"reaches large at {large}",
        }[self.tier]
        return f"{self.name}: {self.value} {UNITS[self.name]}; {self.tier} ({reach})"


@dataclass(frozen=True)
class Complexity:
    signals: tuple[Signal, ...]
    tier: Tier
    basis: str

    def reasons(self, table: TierTable) -> tuple[str, ...]:
        return (
            *(signal.reason(table) for signal in self.signals),
            f"tier {self.tier}: {self.basis}",
        )


HUNK_HEADER = re.compile(r"^@@ -\d+(?:,(?P<old>\d+))? \+\d+(?:,(?P<new>\d+))? @@")


def _rank(tier: Tier) -> int:
    return TIERS.index(tier)


def signal(name: SignalName, value: int | None, table: TierTable, unknown: str = "") -> Signal:
    if value is None:
        return Signal(name, None, None, unknown)
    tier: Tier = (
        "large"
        if value >= getattr(table.large, name)
        else "medium"
        if value >= getattr(table.medium, name)
        else "small"
    )
    return Signal(name, value, tier)


def choose_tier(signals: Sequence[Signal]) -> tuple[Tier, str]:
    known = [(item.name, item.tier) for item in signals if item.tier is not None]
    main = [(_rank(tier), name) for name, tier in known if name in MAIN_SIGNALS]
    if main:
        rank, name = max(main)
        return TIERS[rank], f"the highest tier a main signal reaches ({name})"
    secondary = [_rank(tier) for name, tier in known if name not in MAIN_SIGNALS]
    reached = max(
        (
            rank
            for rank in range(len(TIERS))
            if sum(item >= rank for item in secondary) >= SECONDARY_AGREEMENT
        ),
        default=0,
    )
    return TIERS[reached], "turns and minutes unknown; the highest tier two secondary signals reach"


def _range(session: Session, first: str, last: str) -> tuple[LogEvent, ...] | None:
    ids = [event.event_id for event in session.events]
    if first not in ids or last not in ids or ids.index(first) > ids.index(last):
        return None
    return session.events[ids.index(first) : ids.index(last) + 1]


def session_turns(events: Iterable[LogEvent]) -> int:
    return sum(
        event.kind == "user" and classify_user_event(event.text)[0] == "genuine" for event in events
    )


def _instant(text: str) -> datetime | None:
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def session_minutes(events: Iterable[LogEvent]) -> int | None:
    stamps = [event.timestamp for event in events if event.timestamp is not None]
    instants = [_instant(text) for text in stamps]
    known = [moment for moment in instants if moment is not None]
    if len(known) != len(instants) or len(known) < MIN_TIMESTAMPS:
        return None
    seconds = sum(
        min(max((later - earlier).total_seconds(), 0), GAP_CAP_SECONDS)
        for earlier, later in pairwise(known)
    )
    return int(seconds // 60)


def patch_lines(patch: str) -> int:
    changed = 0
    old_left = new_left = 0
    for line in (raw.removesuffix("\r") for raw in patch.split("\n")):
        if old_left <= 0 and new_left <= 0:
            header = HUNK_HEADER.match(line)
            if header:
                old_left, new_left = int(header["old"] or 1), int(header["new"] or 1)
            continue
        marker = line[:1]
        if marker == "+":
            changed += 1
            new_left -= 1
        elif marker == "-":
            changed += 1
            old_left -= 1
        elif marker != "\\":
            old_left -= 1
            new_left -= 1
    return changed


def _minutes_unknown_reason(events: Sequence[LogEvent]) -> str:
    stamps = [event.timestamp for event in events if event.timestamp is not None]
    unparseable = sum(_instant(text) is None for text in stamps)
    if unparseable:
        return f"{unparseable} of {len(stamps)} event timestamps could not be parsed"
    return "fewer than two event timestamps"


def case_signals(
    case: CaseFile,
    events: Sequence[LogEvent] | None,
    patch: str | None,
    table: TierTable,
    *,
    session_unknown: str,
) -> tuple[Signal, ...]:
    minutes = session_minutes(events) if events is not None else None
    return (
        signal(
            "turns", session_turns(events) if events is not None else None, table, session_unknown
        ),
        signal(
            "minutes",
            minutes,
            table,
            session_unknown if events is None else _minutes_unknown_reason(events),
        ),
        signal(
            "patch_lines",
            patch_lines(patch) if patch is not None else None,
            table,
            "the case has no solution.patch",
        ),
        signal("must_criteria", len(must_criteria(case)), table),
        signal("phases", len(case.phase), table),
    )


def complexity(signals: tuple[Signal, ...]) -> Complexity:
    tier, basis = choose_tier(signals)
    return Complexity(signals, tier, basis)


def _source_events(
    store: ObjectStore, frozen: FrozenCase
) -> tuple[tuple[LogEvent, ...] | None, str]:
    source = frozen.source
    try:
        session = store.load(source.session, Session, kind=ObjectKind.SESSION)
    except NotFoundError:
        return None, f"source session {source.session} is not in the store"
    events = _range(session, source.from_event, source.to_event)
    if events is None:
        return None, f"events {source.from_event}..{source.to_event} are not in the session"
    return events, ""


def case_complexity(
    store: ObjectStore, case_id: str, frozen: FrozenCase, table: TierTable
) -> Complexity:
    events, unknown = _source_events(store, frozen)
    patch = (
        store.read_blob_bounded(case_id, SOLUTION_PATCH, limit=PATCH_FILE_LIMIT).decode(
            "utf-8", errors="replace"
        )
        if SOLUTION_PATCH in frozen.files
        else None
    )
    return complexity(case_signals(frozen.case, events, patch, table, session_unknown=unknown))


def suggested_model(table: TierTable, agent: AgentKind, tier: Tier) -> str:
    if agent not in (AgentKind.CLAUDE, AgentKind.CODEX):
        raise ValueError(f"No baseline models for {agent.value}.")
    return table.models["claude" if agent == AgentKind.CLAUDE else "codex"][tier]


def missing_credentials(agent: AgentKind, environment: Mapping[str, str]) -> tuple[str, ...]:
    return missing_role_credentials((agent,), environment)


def missing_role_credentials(
    agents: Collection[AgentKind], environment: Mapping[str, str]
) -> tuple[str, ...]:
    claude_roles = "the simulated user and judges"
    if AgentKind.CLAUDE in agents:
        claude_roles = "the agent under test, " + claude_roles
    claude = credential_problem(AgentKind.CLAUDE, environment)
    codex = credential_problem(AgentKind.CODEX, environment) if AgentKind.CODEX in agents else None
    return (
        *(() if claude is None else (f"Claude for {claude_roles}: {claude}",)),
        *(() if codex is None else (f"Codex for the agent under test: {codex}",)),
    )


def _baseline_of(journal: ExecutionJournal) -> str | None:
    return journal.options.baseline_of if journal.options else None


def is_baseline(store: ObjectStore, journal: ExecutionJournal, case_id: str) -> bool:
    bench = load_bench(store, journal.journal.metadata.bench_id)
    if (
        bench.case_ids != (case_id,)
        or bench.repetitions != 1
        or [variant.name for variant in bench.variants] != [BASELINE_VARIANT]
    ):
        return False
    gradings = [
        load_grading(store, state.grading_id)
        for state in journal.attempts.values()
        if state.grading_id is not None
    ]
    return len(gradings) == 1 and all(
        grading.phase == "finished" and grading.outcome == "pass" for grading in gradings
    )


def _baseline_case(store: ObjectStore, bench_id: str) -> str | None:
    try:
        bench = store.read_payload(bench_id, FrozenBench, kind=ObjectKind.BENCH)
    except DryheaveError:
        return None
    shaped = (
        len(bench.case_ids) == 1
        and bench.repetitions == 1
        and [variant.name for variant in bench.variants] == [BASELINE_VARIANT]
    )
    return bench.case_ids[0] if shaped else None


def newest_baselines(store: ObjectStore, case_ids: Iterable[str]) -> dict[str, str]:
    wanted = set(case_ids)
    runs = RunStore(store.root)
    found: dict[str, str] = {}
    newest_first = sorted(
        map(runs.read_metadata, runs.list_runs()),
        key=lambda metadata: metadata.created_at,
        reverse=True,
    )
    shapes: dict[str, str | None] = {}
    with store.verified_once():
        for metadata in newest_first:
            if wanted <= set(found):
                break
            if metadata.bench_id not in shapes:
                shapes[metadata.bench_id] = _baseline_case(store, metadata.bench_id)
            if shapes[metadata.bench_id] not in wanted - set(found):
                continue
            journal = ExecutionJournal(runs.inspect(metadata.run_id))
            case_id = _baseline_of(journal)
            if (
                case_id is not None
                and case_id in wanted - set(found)
                and is_baseline(store, journal, case_id)
            ):
                found[case_id] = metadata.run_id
    return found


@dataclass(frozen=True)
class BaselineBudget:
    run_id: str
    turns: int
    user_replies: int
    done_checks: int
    budget: RunBudget

    def describe(self) -> str:
        budget = self.budget
        return (
            f"budget from baseline {self.run_id}: it used {self.turns} turns, "
            f"{self.user_replies} simulated user replies and {self.done_checks} done checks; "
            f"this run allows {budget.max_turns} turns, {budget.max_user_replies} simulated user "
            f"replies and {budget.max_done_checks} done checks"
        )


def _used(store: ObjectStore, run_id: str, attempt: AttemptReport) -> tuple[int, int, int]:
    result = attempt.result
    if result is None or attempt.capture_id is None:
        raise InputError(f"Baseline run {run_id} has no graded capture to derive a budget from.")
    capture = load_capture(store, attempt.capture_id)
    events = RunStore(store.root).inspect(run_id).events
    return (
        capture.accepted_turns,
        sum(call.role == "simulated_user" for call in capture.role_calls),
        len(done_check_records(events, attempt.attempt_id)),
    )


def baseline_budget(
    store: ObjectStore, run_id: str, *, case_name: str, bench_name: str
) -> BaselineBudget:
    report = report_run(store, run_id, baseline=False)
    if len(report.attempts) != 1:
        raise InputError(
            f"--budget-from-baseline needs a baseline run with exactly one attempt; run {run_id} has "
            f"{len(report.attempts)}; {_rerun(case_name, bench_name)}."
        )
    attempt = report.attempts[0]
    result = attempt.result
    if result is None or result.phase != "finished":
        raise InputError(
            f"Baseline run {run_id} has no finished grading; run `dryheave grade {run_id}` "
            f"first, or {_rerun(case_name, bench_name)}."
        )
    if result.outcome != "pass":
        raise InputError(
            f"Baseline run {run_id} did not pass (outcome {report_word(result.outcome)} "
            f"({report_word(result.outcome_reason or 'unknown')})), so its usage cannot size a budget. "
            "Iterate on the case, or use a stronger model: "
            f"{_rerun(case_name, bench_name, ' --model MODEL')}."
        )
    if attempt_counting(attempt) != "counted":
        reasons = tuple(dict.fromkeys((*attempt.current_exclusions, *result.not_counted_reasons)))
        named = ", ".join(reasons) or "an unresolved cheat-check finding"
        raise InputError(
            f"Baseline run {run_id} passed but is excluded ({named}), so its usage cannot size a "
            f"budget. Read it with `dryheave report {run_id}` and resolve a finding with "
            f"`dryheave cheat-review`, or {_rerun(case_name, bench_name)}."
        )
    turns, replies, checks = _used(store, run_id, attempt)
    return BaselineBudget(
        run_id=run_id,
        turns=turns,
        user_replies=replies,
        done_checks=checks,
        budget=derived_budget(turns=turns, user_replies=replies, done_checks=checks),
    )


def _recreate(bench_name: str) -> str:
    return (
        f"then recreate the bench with `dryheave bench create {bench_name} ... --replace` "
        f"(same cases and variants) so benches/{bench_name}.json records the new baseline run"
    )


def _rerun(case_name: str, bench_name: str, flags: str = "") -> str:
    return (
        f"run `dryheave baseline {case_name} --agent AGENT{flags}` again, {_recreate(bench_name)}"
    )


def check_baseline(  # noqa: PLR0913
    store: ObjectStore,
    run_id: str,
    bench: FrozenBench,
    case_id: str,
    *,
    case_name: str,
    bench_name: str,
    follow_ups: bool | None,
) -> None:
    try:
        baseline = ExecutionJournal(RunStore(store.root).inspect(run_id))
    except NotFoundError as error:
        raise InputError(
            f"Baseline run {run_id} for case {case_name} is not in the store; "
            f'{_rerun(case_name, bench_name)}, or set its baseline to "skipped" in '
            f"benches/{bench_name}.json."
        ) from error
    options = baseline.options
    if options is None or options.baseline_of is None:
        raise InputError(f"Run {run_id} is not a baseline run; {_rerun(case_name, bench_name)}.")
    if options.baseline_of != case_id:
        raise InputError(
            f"the baseline is for an older version of {case_name}; {_rerun(case_name, bench_name)}"
        )
    if not is_baseline(store, baseline, case_id):
        raise InputError(
            f"Baseline run {run_id} for case {case_name} did not pass or is not graded; grade "
            f"it with `dryheave grade {run_id}`, or {_rerun(case_name, bench_name)}."
        )
    differences = baseline_differences(store, baseline, bench, case_id, follow_ups=follow_ups)
    if differences:
        raise InputError(
            f"Baseline run {run_id} for case {case_name} used a different "
            f"{', '.join(differences)} than this bench, so it cannot serve as its baseline. "
            f"Give the baseline the bench's simulated user and done-check judge: "
            f"{_rerun(case_name, bench_name, ' --simulated-user MODEL --judge MODEL')}."
        )
