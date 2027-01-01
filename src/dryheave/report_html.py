import html as html_lib
from collections.abc import Callable, Mapping, Sequence

from dryheave.drivers.stalls import format_command
from dryheave.report_models import (
    NO_BASELINE,
    AttemptReport,
    AttemptTopline,
    CreditSummary,
    CriterionSummary,
    Distribution,
    GroupMetrics,
    GroupTopline,
    MetricSummary,
    ModelSetup,
    PriceBasis,
    RunReport,
    RunSetup,
)
from dryheave.result_models import CriterionResult, Grading, PhaseNudgeRounds, report_word
from dryheave.runner_models import RunBudget
from dryheave.viewer_models import (
    CaseCriterionView,
    CaseView,
    CriterionReasoning,
    JudgeReasoningView,
)

UNKNOWN = "unknown"
NO_VARIANT = "(no variant)"
RUN_ID_CHARS = 8
ATTEMPT_ID_CHARS = 10
CASE_ID_CHARS = 12
RETAINED = "all retained attempts, retries included"
COUNTED = "counted attempts only"


def _esc(value: object) -> str:
    return html_lib.escape(str(value), quote=True)


def _fmt_count(value: int | None) -> str:
    return str(value) if isinstance(value, int) and not isinstance(value, bool) else UNKNOWN


def _fmt_number(value: float | None, digits: int = 2) -> str:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return UNKNOWN
    return f"{value:.{digits}f}"


def _whole(value: float | None) -> str:
    return _fmt_number(value, 0)


def _money(value: float | None) -> str:
    return _fmt_number(value, 4)


def _fmt_seconds(value: float | None) -> str:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return UNKNOWN
    return f"{value:.2f} s"


def _fmt_rate(value: float | None) -> str:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return UNKNOWN
    return f"{value * 100:.1f}%"


def _fmt_distribution(
    dist: Distribution | None, fmt: Callable[[float | None], str] = _fmt_number
) -> str:
    if dist is None:
        return UNKNOWN
    observed = dist.count
    missing = dist.unknown
    head = "no observed values" if observed == 0 else f"n={observed}"
    tail = "" if missing == 0 else f" · {missing} unknown"
    if observed == 0:
        return f"{head}{tail}"
    body = " · ".join(
        [
            f"min {fmt(dist.minimum)}",
            f"median {fmt(dist.median)}",
            f"max {fmt(dist.maximum)}",
            f"mean {fmt(dist.mean)}",
            f"sd {fmt(dist.stdev)}",
        ]
    )
    return f"{head} · {body}{tail}"


def _fmt_metric_value(value: object) -> str:
    if value is None:
        return UNKNOWN
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _table_html(caption: str, headers: Sequence[str], body: str, class_name: str = "") -> str:
    head_cells = "".join(f"<th>{_esc(item)}</th>" for item in headers)
    table_class = f' class="{class_name}"' if class_name else ""
    return (
        f'<div class="scroller"><table{table_class}><caption>{_esc(caption)}</caption>'
        f"<thead><tr>{head_cells}</tr></thead><tbody>{body}</tbody></table></div>"
    )


def _table(caption: str, headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    body = "".join(
        "<tr>" + "".join(f"<td>{_esc(cell)}</td>" for cell in row) + "</tr>" for row in rows
    )
    return _table_html(caption, headers, body)


def _section(title: str, inner: str) -> str:
    return f"<section><h2>{_esc(title)}</h2>{inner}</section>"


def _note(text: str) -> str:
    return f'<p class="note">{_esc(text)}</p>'


def _definitions(pairs: Sequence[tuple[str, str]]) -> str:
    items = "".join(f"<dt>{_esc(key)}</dt><dd>{_esc(value)}</dd>" for key, value in pairs)
    return f'<dl class="definitions">{items}</dl>'


def _bullets(items: Sequence[str]) -> str:
    return "<ul>" + "".join(f"<li>{_esc(item)}</li>" for item in items) + "</ul>"


def _group_label(group: GroupMetrics) -> str:
    variant = group.variant if group.variant else NO_VARIANT
    return f"{variant} · {group.mode}"


def _describe_price_basis(basis: PriceBasis | None) -> str:
    if basis is None:
        return UNKNOWN

    def listed(values: Sequence[str], empty: str) -> str:
        return ", ".join(values) if values else empty

    kinds = [f"{kind}x{count}" for kind, count in basis.kinds]
    bases = [f"{name}x{count}" for name, count in basis.bases]
    return " · ".join(
        [
            f"cost kinds {listed(kinds, 'none')}",
            f"model basis {listed(bases, 'none')}",
            f"currencies {listed(basis.currencies, 'unrecorded')}",
            f"price tables {listed(basis.versions, 'unrecorded')}",
            f"price dates {listed(basis.dates, 'unrecorded')}",
        ]
    )


def _currency_suffix(group: GroupMetrics, dist: Distribution | None) -> str:
    if dist is None or dist.count == 0 or group.price_basis is None:
        return ""
    currencies = group.price_basis.currencies
    return f" {'/'.join(currencies)}" if currencies else ""


def _union_case_keys(
    groups: Sequence[GroupMetrics], field: str, id_attr: str
) -> list[tuple[str, str]]:
    keys: dict[tuple[str, str], None] = {}
    for group in groups:
        for item in getattr(group, field):
            keys[(item.case_id, getattr(item, id_attr))] = None
    return sorted(keys)


def _find_criterion(
    items: Sequence[CriterionSummary], case_id: str, criterion_id: str
) -> CriterionSummary | None:
    for item in items:
        if item.case_id == case_id and item.criterion_id == criterion_id:
            return item
    return None


def _find_metric(
    items: Sequence[MetricSummary], case_id: str, metric_id: str
) -> MetricSummary | None:
    for item in items:
        if item.case_id == case_id and item.metric_id == metric_id:
            return item
    return None


DASH = "\u2013"
MILLION = 1_000_000
THOUSAND = 1_000
OUTCOME_MARKS = {"pass": "✓", "fail": "✗", "indeterminate": "?"}
OUTCOME_CLASSES = {"pass": "pass", "fail": "fail", "indeterminate": ""}
DONE_CHECK_MARKS = {"passed": "✓", "failed": "✗", "unavailable": "?"}
DONE_CHECK_CLASSES = {"passed": "pass", "failed": "fail", "unavailable": "unavailable"}
TOPLINE_LEGEND = (
    "Outcome comes from final grading: ✓ every must criterion met, ✗ a must criterion not met "
    "at the end, ? no verdict (conflicting, unclear, a phase never reached, or a grading error); "
    "variant rows count passes, unaided score and nudge rounds over counted attempts. "
    "Unaided score is the mean credit over "
    "the must criteria the user did not volunteer: 1 unprompted, 0.75 mentioned by the user "
    "in a reply, 0.25 nudged (met after the user pointed it out, even when the agent's "
    "terminal never accepted that nudge), 0 missed. Turns, time, tokens and cost are the agent's alone, "
    "without the simulated user and the judge, and time excludes done checks; tokens include "
    "cache reads and writes, and cost is an API list-price estimate. Right first time is the "
    f"first done check's result (✓ passed, ✗ failed, ? unavailable, {DASH} no done check); "
    "nudge rounds count rounds in which the user pointed out criteria not met; follow-ups "
    f"shows delivered over declared follow-ups, off when follow-ups are off, or {DASH} without done checks. Variant rows "
    "average the attempts below them; retried attempts are left out. A baseline row is the "
    "baseline run the budget was derived from."
)


def _fmt_duration(value: float | None) -> str:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return UNKNOWN
    minutes, seconds = divmod(round(value), 60)
    return f"{minutes}m {seconds:02d}s" if minutes else f"{seconds}s"


def _fmt_tokens(value: float | None) -> str:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return UNKNOWN
    if value >= MILLION:
        return f"{value / MILLION:.2f}M"
    if value >= THOUSAND:
        return f"{value / THOUSAND:.1f}k"
    return f"{value:.0f}"


def _fmt_cost(value: float | None, currency: str | None) -> str:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return UNKNOWN
    return f"${value:.2f}" if currency == "USD" else f"{value:.2f} {currency or ''}".rstrip()


def _fmt_turns(value: float | None) -> str:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return UNKNOWN
    return f"{value:g}" if float(value).is_integer() else f"{value:.1f}"


def _cell(text: str, class_name: str = "") -> str:
    attribute = f' class="{_esc(class_name)}"' if class_name else ""
    return f"<td{attribute}>{_esc(text)}</td>"


def _turns_cell(turns: float | None) -> str:
    return _cell(_fmt_turns(turns), "number")


def _resource_cells(
    seconds: float | None, tokens: float | None, cost: float | None, currency: str | None
) -> str:
    return "".join(
        _cell(text, "number")
        for text in (_fmt_duration(seconds), _fmt_tokens(tokens), _fmt_cost(cost, currency))
    )


def _right_first_time_cell(value: str | None) -> str:
    if value is None or value == "none":
        return _cell(DASH)
    return _cell(DONE_CHECK_MARKS[value], f"check {DONE_CHECK_CLASSES[value]}")


def _nudge_rounds_cell(value: int | None) -> str:
    return _cell(DASH) if value is None else _cell(str(value), "number")


def _outcome_cell(outcome: str | None, reason: str | None) -> str:
    if outcome is None:
        return _cell(DASH)
    text = OUTCOME_MARKS[outcome] + (
        f" {report_word(reason)}" if reason and outcome != "pass" else ""
    )
    return _cell(text, f"check {OUTCOME_CLASSES[outcome]}".strip())


def _unaided_score_cell(value: float | None) -> str:
    return _cell(DASH) if value is None else _cell(_fmt_number(value), "number")


def _group_outcome_cell(passes: int, graded: int) -> str:
    if graded == 0:
        return _cell(DASH)
    tone = "pass" if passes == graded else "fail" if passes == 0 else ""
    return _cell(f"{passes}/{graded}", f"check {tone}".strip())


def _budget_text(budget: RunBudget) -> str:
    return (
        f"{budget.max_turns} turns, {budget.max_user_replies} simulated user replies, "
        f"{budget.max_done_checks} done checks"
    )


def _follow_ups_cell(value: str | None) -> str:
    return _cell(DASH) if value is None else _cell(value)


def _group_right_first_time_cell(passes: int, attempts: int) -> str:
    if attempts == 0:
        return _cell(DASH)
    tone = "pass" if passes == attempts else "fail" if passes == 0 else ""
    return _cell(f"{passes}/{attempts}", f"check {tone}".strip())


def _group_nudge_rounds_cell(value: float | None) -> str:
    return _cell(DASH) if value is None else _cell(_fmt_number(value), "number")


def _group_follow_ups_cell(delivered: int, declared: int) -> str:
    if declared == 0:
        return _cell(DASH)
    tone = "pass" if delivered == declared else "fail" if delivered == 0 else ""
    return _cell(f"{delivered}/{declared}", f"check {tone}".strip())


def _short(identifier: str, width: int) -> str:
    return identifier[:width]


def _model_text(setup: ModelSetup) -> str:
    if setup.status == "none":
        return DASH
    if setup.status == "unavailable":
        return UNKNOWN
    if setup.model is None:
        return "scripted" if setup.kind == "scripted" else "default model"
    model = setup.model.removeprefix("claude-")
    return f"{model}@{setup.effort}" if setup.effort else model


def _variant_row(label: str, topline: GroupTopline, run_cell: str) -> str:
    return (
        '<tr class="variant">'
        + run_cell
        + _cell(label, "label")
        + _group_outcome_cell(topline.passes, topline.graded)
        + _unaided_score_cell(topline.unaided_score)
        + _turns_cell(topline.turns)
        + _group_right_first_time_cell(
            topline.right_first_time_passes, topline.right_first_time_attempts
        )
        + _group_nudge_rounds_cell(topline.nudge_rounds)
        + _group_follow_ups_cell(topline.follow_ups_delivered, topline.follow_ups_declared)
        + _resource_cells(topline.seconds, topline.tokens, topline.cost, topline.currency)
        + "</tr>"
    )


def _baseline_rows(report: RunReport, run_column: bool) -> list[str]:
    return [
        _variant_row(
            f"{baseline.label} · baseline for case {_short(baseline.case_id, RUN_ID_CHARS)} · "
            f"budget {_budget_text(baseline.budget)}",
            baseline.group.topline,
            "<td></td>" if run_column else "",
        )
        for baseline in report.baselines
        if baseline.group.topline is not None
    ]


def _group_rows(report: RunReport, setup: RunSetup | None, run_column: bool) -> list[str]:
    rows = []
    for group in report.groups:
        topline = group.topline
        if topline is None:
            continue
        members: list[tuple[str, AttemptTopline]] = [
            (attempt.attempt_id, attempt.topline)
            for attempt in report.attempts
            if attempt.topline
            and attempt.topline.latest
            and (attempt.variant or "") == (group.variant or "")
        ]
        variant = setup.variants.get(group.variant) if setup and group.variant else None
        label = " · ".join(
            item
            for item in (
                group.variant or NO_VARIANT,
                _model_text(variant) if variant else None,
                f"mean of {topline.attempts}",
            )
            if item
        )
        run_cell = (
            f'<td class="run" title="{_esc(report.run_id)}">'
            f"{_esc(_short(report.run_id, RUN_ID_CHARS))}</td>"
        )
        rows.append(_variant_row(label, topline, run_cell if run_column else ""))
        rows.extend(
            "<tr>"
            + ("<td></td>" if run_column else "")
            + f'<td class="attempt" title="{_esc(attempt_id)}">'
            + f"{_esc(_short(attempt_id, ATTEMPT_ID_CHARS))}</td>"
            + _outcome_cell(item.outcome, item.outcome_reason)
            + _unaided_score_cell(item.unaided_score)
            + _turns_cell(item.turns)
            + _right_first_time_cell(item.right_first_time)
            + _nudge_rounds_cell(item.nudge_rounds)
            + _follow_ups_cell(item.follow_ups)
            + _resource_cells(item.seconds, item.tokens, item.cost, item.currency)
            + "</tr>"
            for attempt_id, item in members
        )
    return [*rows, *_baseline_rows(report, run_column)]


def _topline_section(entries: Sequence[tuple[RunReport, RunSetup | None]]) -> str:
    groups = [
        group for report, _setup in entries for group in report.groups if group.topline is not None
    ]
    if not groups:
        return _section("Summary", _note("This report has no variant groups to summarize."))
    run_column = len(entries) > 1
    headers = [
        *(["Run"] if run_column else []),
        "Variant / attempt",
        "Outcome",
        "Unaided score",
        "Turns",
        "Right first time",
        "Nudge rounds",
        "Follow-ups",
        "Time",
        "Tokens",
        "Cost",
    ]
    rows = "".join(
        row for report, setup in entries for row in _group_rows(report, setup, run_column)
    )
    caption = (
        "Per run, variant and attempt, agent only."
        if run_column
        else "Per variant and attempt, agent only."
    )
    return _section(
        "Summary", _table_html(caption, headers, rows, "topline") + _note(TOPLINE_LEGEND)
    )


def _role_identity(setup: ModelSetup) -> str | None:
    if setup.status == "unavailable":
        return None
    return setup.identity if setup.status == "configured" else DASH


_SETUP_FIELDS: tuple[
    tuple[str, Callable[[RunSetup], str], Callable[[RunSetup], str | None]], ...
] = (
    (
        "case",
        lambda setup: (
            ", ".join(_short(item, CASE_ID_CHARS) for item in setup.case_ids)
            if setup.case_ids is not None
            else UNKNOWN
        ),
        lambda setup: ",".join(setup.case_ids) if setup.case_ids is not None else None,
    ),
    (
        "simulated user",
        lambda setup: _model_text(setup.simulated_user),
        lambda setup: _role_identity(setup.simulated_user),
    ),
    ("judge", lambda setup: _model_text(setup.judge), lambda setup: _role_identity(setup.judge)),
    (
        "done-check judge",
        lambda setup: _model_text(setup.done_check_judge),
        lambda setup: _role_identity(setup.done_check_judge),
    ),
)


def _listed(names: Sequence[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _setups_section(setups: Sequence[RunSetup]) -> str:
    unknown = [
        name
        for name, _text, identity in _SETUP_FIELDS
        if any(identity(setup) is None for setup in setups)
    ]
    differing = [
        name
        for name, _text, identity in _SETUP_FIELDS
        if name not in unknown and len({identity(setup) for setup in setups}) > 1
    ]
    headers = [
        "Run",
        "Variants",
        *(name.capitalize() for name, _text, _identity in _SETUP_FIELDS),
        "Price table",
    ]
    rows = "".join(
        "<tr>"
        + _cell(setup.run_id)
        + _cell(
            ", ".join(
                f"{name} ({_model_text(variant)})" for name, variant in setup.variants.items()
            )
            or UNKNOWN
        )
        + "".join(
            _cell(text(setup), "differs" if name in differing else "")
            for name, text, _identity in _SETUP_FIELDS
        )
        + _cell(", ".join(setup.price_versions) or UNKNOWN)
        + "</tr>"
        for setup in setups
    )
    notes = []
    if differing:
        notes.append(
            f"Highlighted settings differ between runs ({_listed(differing)}), so rows from "
            "different runs were not measured under identical conditions."
        )
    if unknown:
        notes.append(
            f"Could not compare the {_listed(unknown)}: some runs' frozen settings are unavailable."
        )
    if not differing and not unknown:
        notes.append(
            "Every run used the same "
            + _listed([name for name, _text, _identity in _SETUP_FIELDS])
            + "."
        )
    issues = [f"Run {setup.run_id}: {issue}" for setup in setups for issue in setup.issues]
    body = (
        _table_html("Settings each run froze.", headers, rows)
        + "".join(_note(note) for note in notes)
        + (_bullets(issues) if issues else "")
    )
    return _section("Runs", body)


def _report_header(report: RunReport) -> str:
    rows = [
        ("Run", report.run_id),
        ("Bench", report.bench_id),
        ("Compatibility", report.compatibility_id or "none"),
        ("Durable sequence", _fmt_count(report.durable_sequence)),
        ("Scheduled trials", _fmt_count(report.scheduled_trials)),
        ("Retained attempts", _fmt_count(len(report.attempts))),
        ("Budget", _budget_text(report.budget) if report.budget else UNKNOWN),
        *(
            (f"Budget for case {_short(case_id, RUN_ID_CHARS)}", _budget_text(budget))
            for case_id, budget in sorted(report.budgets.items())
        ),
        *(
            (
                f"Baseline for case {_short(baseline.case_id, RUN_ID_CHARS)}",
                f"{baseline.label} from run {baseline.run_id}, "
                + f"budget {_budget_text(baseline.budget)}",
            )
            for baseline in report.baselines
        ),
        *(
            (f"Baseline for case {_short(case_id, RUN_ID_CHARS)}", NO_BASELINE)
            for case_id in report.skipped_baselines
        ),
        ("Portable report", "yes" if report.portable else "no"),
        (
            "Unstarted trials",
            ", ".join(report.unstarted_trials) if report.unstarted_trials else "none",
        ),
    ]
    children = [_definitions(rows)]
    if report.input_error:
        children.append(_note(f"Input error: {report.input_error}"))
    children.append(
        "<h3>Omissions</h3>" + _bullets(report.omissions)
        if report.omissions
        else _note("No omissions recorded.")
    )
    children.append("<h3>Limitations</h3>" + _bullets(report.limitations))
    return _section("Report", "".join(children))


def _results_section(report: RunReport) -> str:
    groups = report.groups
    if not groups:
        return _section("Results", _note("This report has no variant groups to compare."))
    headers = ["Measure", *[_group_label(group) for group in groups]]

    def money_cell(
        selector: Callable[[GroupMetrics], Distribution | None],
    ) -> Callable[[GroupMetrics], str]:
        def render(group: GroupMetrics) -> str:
            dist = selector(group)
            return f"{_fmt_distribution(dist, _money)}{_currency_suffix(group, dist)}"

        return render

    measures = [
        (f"Cost (API-equivalent estimate) total ({RETAINED})", money_cell(lambda g: g.costs)),
        (
            f"Cost by role: agent (API-equivalent estimate, {RETAINED})",
            money_cell(lambda g: g.cost_by_role.get("agent")),
        ),
        (
            f"Cost by role: simulated user (API-equivalent estimate, {RETAINED})",
            money_cell(lambda g: g.cost_by_role.get("simulated_user")),
        ),
        (
            f"Cost by role: judge (API-equivalent estimate, {RETAINED})",
            money_cell(lambda g: g.cost_by_role.get("judge")),
        ),
        (
            f"Price basis ({RETAINED})",
            lambda g: _describe_price_basis(g.price_basis),
        ),
        (
            f"Total input tokens ({RETAINED})",
            lambda g: _fmt_distribution(g.total_input_tokens, _whole),
        ),
        (
            f"Cache read tokens ({RETAINED})",
            lambda g: _fmt_distribution(g.cache_read_tokens, _whole),
        ),
        (
            f"Cache write tokens ({RETAINED})",
            lambda g: _fmt_distribution(g.cache_write_tokens, _whole),
        ),
        (
            f"Agent output tokens ({COUNTED})",
            lambda g: _fmt_distribution(g.output_tokens, _whole),
        ),
        (f"Accepted turns ({COUNTED})", lambda g: _fmt_distribution(g.accepted_turns, _whole)),
        (
            f"Agent duration ({COUNTED})",
            lambda g: _fmt_distribution(g.durations, _fmt_seconds),
        ),
        (
            f"Ordinary simulated user replies, nudges excluded ({COUNTED})",
            lambda g: _fmt_distribution(g.user_replies, _whole),
        ),
    ]
    rows = [[label, *[render(group) for group in groups]] for label, render in measures]
    caption = (
        "Cost is an API-equivalent estimate from a dated price table, not a provider invoice; "
        "each row's label states whether it covers every retained attempt (retries included) "
        "or counted attempts only."
    )
    return _section("Results", _table(caption, headers, rows))


def _phase_nudge_rounds(rounds: Sequence[PhaseNudgeRounds]) -> str:
    return (
        "; ".join(
            f"{item.phase}: {item.rounds} rounds ({', '.join(item.criterion_ids) or 'none nudged'})"
            for item in rounds
        )
        or "none"
    )


def _credit_text(credit: CreditSummary | None) -> list[str]:
    if credit is None:
        return [UNKNOWN] * 6
    outcomes = ", ".join(
        f"{report_word(key)} {value}" for key, value in sorted(credit.outcomes.items())
    )
    reasons = ", ".join(
        f"{report_word(key)} {value}" for key, value in sorted(credit.outcome_reasons.items())
    )
    return [
        f"{outcomes or 'none'}" + (f" ({reasons})" if reasons else ""),
        UNKNOWN if credit.pass_rate is None else _fmt_rate(credit.pass_rate),
        _fmt_distribution(credit.unaided_score),
        _fmt_distribution(credit.nudge_rounds, _whole),
        _fmt_count(credit.unreached_attempts),
        _fmt_count(credit.other_problems),
    ]


def _credit_cell(credit: CreditSummary | None, case_id: str, criterion_id: str) -> str:
    row = next(
        (
            item
            for item in (credit.criteria if credit else ())
            if item.case_id == case_id and item.criterion_id == criterion_id
        ),
        None,
    )
    if row is None:
        return "not measured"
    nudged = UNKNOWN if row.nudged_rate is None else _fmt_rate(row.nudged_rate)
    first = (
        "no done check"
        if row.right_first_time_met_rate is None
        else _fmt_rate(row.right_first_time_met_rate)
    )
    return " · ".join(
        [
            f"met {row.met}/{row.attempts}",
            (
                f"unprompted {row.unprompted}, mentioned {row.mentioned}, "
                f"nudged {row.nudged}, missed {row.missed}, unreached {row.unreached}"
            ),
            f"nudged in {nudged}",
            f"right first time met {first}",
            f"regressions {row.regressions}",
            f"conflicting {row.disputed}, unclear {row.unclear}",
        ]
    )


def _credit_section(report: RunReport) -> str:
    groups = report.groups
    if not groups:
        return _section("Credit by criterion", _note("This report has no variant groups."))
    measures = [
        "Outcomes",
        "Pass rate",
        "Unaided score",
        "Nudge rounds",
        "Phases unreached",
        "Other problems",
    ]
    columns = [_credit_text(group.credit) for group in groups]
    rows = [[label, *(column[index] for column in columns)] for index, label in enumerate(measures)]
    keys = list(
        dict.fromkeys(
            (item.case_id, item.criterion_id, _must_label(item.must), item.phase or DASH)
            for group in groups
            if group.credit
            for item in group.credit.criteria
        )
    )
    criterion_rows = [
        [
            case_id,
            criterion_id,
            kind,
            phase,
            *(_credit_cell(group.credit, case_id, criterion_id) for group in groups),
        ]
        for case_id, criterion_id, kind, phase in keys
    ]
    headers = [_group_label(group) for group in groups]
    return _section(
        "Credit by criterion",
        _table(
            "Outcomes over the latest attempt per trial; unaided score, nudge rounds and criteria "
            "over counted attempts.",
            ["Measure", *headers],
            rows,
        )
        + (
            _table(
                "Per criterion: final verdicts, how each met criterion was reached, how often the "
                "simulated user nudged it, and whether it was right first time.",
                ["Case", "Criterion", "Kind", "Phase", *headers],
                criterion_rows,
            )
            if criterion_rows
            else _note("No credit results are retained for any variant.")
        ),
    )


def _criteria_summary_section(report: RunReport) -> str:
    keys = _union_case_keys(report.groups, "criteria", "criterion_id")
    if not keys:
        return _section("Criteria", _note("No criterion results are retained for any variant."))
    headers = ["Case", "Criterion", *[_group_label(group) for group in report.groups]]
    rows = []
    for case_id, criterion_id in keys:
        row = [case_id, criterion_id]
        for group in report.groups:
            item = _find_criterion(group.criteria, case_id, criterion_id)
            row.append(
                "not measured"
                if item is None
                else f"{_fmt_count(item.passes)}/{_fmt_count(item.graded)} pass · "
                f"mean score {_fmt_number(item.scores.mean, 2)}"
            )
        rows.append(row)
    caption = "Per-criterion pass rate and mean score by variant, among counted attempts."
    return _section("Criteria", _table(caption, headers, rows))


def _metrics_summary_section(report: RunReport) -> str:
    keys = _union_case_keys(report.groups, "metrics", "metric_id")
    if not keys:
        return _section("Metrics", _note("No case metrics are retained for any variant."))
    headers = ["Case", "Metric", "Unit", *[_group_label(group) for group in report.groups]]
    rows = []
    for case_id, metric_id in keys:
        sample = None
        for group in report.groups:
            sample = _find_metric(group.metrics, case_id, metric_id)
            if sample is not None:
                break
        row = [
            case_id,
            sample.label if sample is not None else metric_id,
            sample.unit if sample is not None and sample.unit else UNKNOWN,
        ]
        for group in report.groups:
            item = _find_metric(group.metrics, case_id, metric_id)
            row.append("not measured" if item is None else _fmt_distribution(item.values))
        rows.append(row)
    caption = "Per-metric value distribution by variant, among counted attempts."
    return _section("Metrics", _table(caption, headers, rows))


def _attempts_table(attempts: Sequence[AttemptReport]) -> str:
    if not attempts:
        return _note("No attempt matches the current filter.")
    rows = []
    for attempt in attempts:
        exclusions = [
            *attempt.current_exclusions,
            *(attempt.result.not_counted_reasons if attempt.result else ()),
        ]
        rows.append(
            [
                attempt.attempt_id,
                attempt.trial_id,
                attempt.variant or NO_VARIANT,
                attempt.stage,
                attempt.mode or UNKNOWN,
                _attempt_outcome(attempt.result),
                attempt.counting or UNKNOWN,
                "none" if not exclusions else ", ".join(exclusions),
                attempt.raw_evidence,
            ]
        )
    caption = "Attempts, including superseded retries of the same trial."
    headers = [
        "Attempt",
        "Trial",
        "Variant",
        "Stage",
        "Mode",
        "Outcome",
        "Counting",
        "Exclusions",
        "Raw evidence",
    ]
    return _table(caption, headers, rows)


def _attempt_outcome(result: Grading | None) -> str:
    if result is None:
        return "no grading"
    if result.outcome_reason is None or result.outcome == "pass":
        return report_word(result.outcome)
    return f"{report_word(result.outcome)} ({report_word(result.outcome_reason)})"


def _criteria_rationale(items: Sequence[CriterionReasoning]) -> dict[str, str]:
    return {item.criterion_id: item.rationale for item in items if item.rationale}


def _criterion_role(criterion: CriterionResult) -> str:
    if criterion.source == "rubric":
        return "rubric"
    return _must_label(criterion.must)


def _criterion_rationale(criterion: CriterionResult, rationale: Mapping[str, str]) -> str:
    text = rationale.get(criterion.criterion_id)
    if text is not None:
        return text
    if criterion.source == "verifier":
        return "not judged (deterministic)"
    if criterion.source == "judge" and criterion.observation:
        return criterion.observation
    return "reasoning not included"


def _criteria_card(result: Grading | None, reasoning_view: JudgeReasoningView | None) -> str:
    if result is None or not result.criteria:
        return _section("Criteria", _note("No criterion results are retained."))
    rationale = _criteria_rationale(reasoning_view.criteria if reasoning_view else ())
    rows = []
    for criterion in result.criteria:
        rows.append(
            [
                criterion.criterion_id,
                criterion.source,
                _criterion_role(criterion),
                criterion.outcome,
                report_word(criterion.verdict) if criterion.verdict else DASH,
                UNKNOWN if criterion.score is None else _fmt_number(criterion.score, 3),
                criterion.error or "none",
                _criterion_rationale(criterion, rationale),
            ]
        )
    caption = "Criterion outcomes and verdicts with the judge's reasoning."
    headers = ["Criterion", "Source", "Role", "Outcome", "Verdict", "Score", "Error", "Rationale"]
    return _section("Criteria", _table(caption, headers, rows))


def _metrics_card(result: Grading | None) -> str:
    metrics = result.metrics if result else ()
    if not metrics:
        return _section("Metrics", _note("No case metrics are retained for this attempt."))
    parts = []
    for item in metrics:
        parts.append(f"<h3>{_esc(item.metrics_id)}</h3>")
        note_text = f"outcome {item.outcome}" + (f" · {item.error}" if item.error else "")
        parts.append(_note(note_text))
        if not item.values:
            parts.append(_note("No metric values recorded."))
        else:
            rows = [
                [
                    value.metric_id,
                    value.label,
                    _fmt_metric_value(value.value),
                    value.unit or UNKNOWN,
                    value.better or UNKNOWN,
                ]
                for value in item.values
            ]
            parts.append(
                _table(
                    f"Metric values for {item.metrics_id}.",
                    ["Metric", "Label", "Value", "Unit", "Better"],
                    rows,
                )
            )
    return _section("Metrics", "".join(parts))


def _credit_card(result: Grading | None) -> str:
    graded = {
        item.criterion_id: item for item in (result.criteria if result else ()) if item.verdict
    }
    if result is None or (not graded and result.criterion_account is None):
        return _section("Credit", _note("No criterion results are retained for this attempt."))
    account = result.criterion_account
    progress = {item.criterion_id: item for item in account.criteria} if account else {}
    rows = [
        [
            criterion_id,
            report_word(graded[criterion_id].verdict or "not graded")
            if criterion_id in graded
            else "not graded",
            progress[criterion_id].credit if criterion_id in progress else UNKNOWN,
            _fmt_count(progress[criterion_id].nudges) if criterion_id in progress else UNKNOWN,
            report_word(progress[criterion_id].right_first_time or DASH)
            if criterion_id in progress
            else UNKNOWN,
            graded[criterion_id].observation if criterion_id in graded else "",
            graded[criterion_id].evidence if criterion_id in graded else "",
        ]
        for criterion_id in dict.fromkeys((*graded, *progress))
    ]
    summary = [
        ("Outcome", _attempt_outcome(result)),
        (
            "Unaided score",
            UNKNOWN
            if account is None or account.unaided_score is None
            else _fmt_number(account.unaided_score),
        ),
        ("Nudge rounds", _fmt_count(account.nudge_rounds) if account else UNKNOWN),
        (
            "Nudge rounds by phase",
            _phase_nudge_rounds(account.nudge_rounds_by_phase) if account else UNKNOWN,
        ),
        (
            "Ordinary simulated user replies",
            _fmt_count(account.user_replies) if account else UNKNOWN,
        ),
        (
            "Phases reached",
            ", ".join(account.reached_phases) if account and account.reached_phases else "none",
        ),
        (
            "Phases unreached",
            ", ".join(account.unreached_phases) if account and account.unreached_phases else "none",
        ),
    ]
    other_problems = (
        "<h3>Other problems</h3>" + _bullets(result.other_problems) if result.other_problems else ""
    )
    return _section(
        "Credit",
        _definitions(summary)
        + _table(
            "Final verdict, credit, times nudged and right first time per criterion.",
            [
                "Criterion",
                "Verdict",
                "Credit",
                "Nudges",
                "Right first time",
                "Observation",
                "Evidence",
            ],
            rows,
        )
        + other_problems,
    )


def _feedback_card(result: Grading | None) -> str:
    feedback = result.feedback if result else None
    if feedback is None:
        return _section("Done checks", _note("No done checks are retained for this attempt."))
    rows = [
        (
            "Declared follow-ups",
            "off" if feedback.follow_ups == 0 else _fmt_count(feedback.follow_ups),
        ),
        (
            "Delivered follow-ups",
            "off" if feedback.follow_ups == 0 else _fmt_count(feedback.delivered_follow_ups),
        ),
        ("Done checks", _fmt_count(feedback.done_checks)),
        ("Nudges", _fmt_count(feedback.nudges)),
        ("Fallback replies", _fmt_count(feedback.fallbacks)),
        ("Dialogs answered", _fmt_count(feedback.dialogs_answered)),
        ("Right first time", feedback.right_first_time),
        ("Final done check", feedback.final_done_check),
        ("Completed", "yes" if feedback.completed else "no"),
        ("Done-check time", _fmt_seconds(feedback.done_check_seconds)),
    ]
    events = (
        _note("No done-check events are retained for this attempt.")
        if not feedback.events
        else _table(
            "Follow-up, done-check, nudge and dialog events in order.",
            ["ID", "Kind", "Outcome", "Turn", "Criteria not met"],
            [
                [
                    event.follow_up_id,
                    event.kind,
                    event.outcome,
                    str(event.turn),
                    ", ".join(event.failed_criteria) if event.failed_criteria else "none",
                ]
                for event in feedback.events
            ],
        )
    )
    return _section("Done checks", _definitions(rows) + events)


def _agent_parts_card(attempt: AttemptReport) -> str:
    roles = attempt.roles or (attempt.result.roles if attempt.result else ())
    agent = next((role for role in roles if role.role == "agent"), None)
    if agent is None or not any(part.kind == "subagent" for part in agent.parts):
        return ""
    rows = [
        [
            part.kind,
            part.agent_id or DASH,
            part.agent_type or DASH,
            part.name or DASH,
            ", ".join(part.models) if part.models else UNKNOWN,
            _fmt_count(part.known_tokens.uncached_input),
            _fmt_count(part.known_tokens.cache_write),
            _fmt_count(part.known_tokens.cache_read),
            _fmt_count(part.known_tokens.output),
            UNKNOWN
            if part.known_cost is None
            else f"{_money(part.known_cost)}{f' {part.currency}' if part.currency else ''}",
        ]
        for part in agent.parts
    ]
    return _section(
        "Agent usage",
        _table(
            "Observed agent usage split by main agent, subagent and unassigned records; "
            "cost is an API-equivalent estimate.",
            [
                "Part",
                "ID",
                "Type",
                "Name",
                "Model",
                "Uncached input",
                "Cache write",
                "Cache read",
                "Output",
                "Cost (est.)",
            ],
            rows,
        ),
    )


def _stalled_calls_card(attempt: AttemptReport) -> str:
    calls = attempt.stalled_calls or (attempt.result.stalled_calls if attempt.result else ())
    if not calls:
        return ""
    rows = [
        [
            call.agent_kind,
            call.thread_id,
            call.agent_type or DASH,
            call.agent_name or DASH,
            call.status,
            format_command(call),
            DASH
            if call.reported_after_seconds is None
            else _fmt_duration(call.reported_after_seconds),
            _fmt_duration(call.duration_seconds),
            "yes" if call.at_timeout else "no",
        ]
        for call in calls
    ]
    return _section(
        "Stalled or timed-out commands",
        _table(
            "Tool calls that stood still for 10 minutes without new events in their thread, "
            "or were still open when the attempt reached its time limit. Report only; grading "
            "and limits are unchanged.",
            [
                "Part",
                "ID",
                "Type",
                "Name",
                "Status",
                "Command",
                "Reported after",
                "Duration",
                "At timeout",
            ],
            rows,
        ),
    )


def _attempts_section(report: RunReport, reasoning: Mapping[str, JudgeReasoningView]) -> str:
    children = [_attempts_table(report.attempts)]
    for attempt in report.attempts:
        reasoning_view = reasoning.get(attempt.attempt_id)
        summary_text = (
            f"Attempt {attempt.attempt_id} "
            f"(trial {attempt.trial_id}, variant {attempt.variant or NO_VARIANT})"
        )
        detail = "".join(
            [
                _credit_card(attempt.result),
                _criteria_card(attempt.result, reasoning_view),
                _metrics_card(attempt.result),
                _feedback_card(attempt.result),
                _agent_parts_card(attempt),
                _stalled_calls_card(attempt),
            ]
        )
        children.append(
            f'<details class="attempt"><summary>{_esc(summary_text)}</summary>{detail}</details>'
        )
    return _section("Attempts", "".join(children))


CRITERIA_CAPTION = (
    "Must criteria gate pass and fail; nice-to-haves are graded but never gate. The simulated user "
    "sees user_knows; only the done-check judge and the final judge see pass_if, and a verifier's hidden "
    "script is never shown."
)


def _must_label(must: bool) -> str:
    return "must" if must else "nice-to-have"


def _criterion_check(item: CaseCriterionView) -> str:
    if item.verifier is not None:
        return "verifier: " + " ".join(item.verifier.argv)
    return item.pass_if or DASH


def _case_criteria(view: CaseView) -> str:
    if not view.criteria:
        return _section("Criteria", _note("No criteria are recorded for this case."))
    rows = [
        [
            item.criterion_id,
            _must_label(item.must),
            item.phase or "after the run",
            "volunteers" if item.user_volunteers else "when asked",
            item.user_knows or DASH,
            _criterion_check(item),
        ]
        for item in view.criteria
    ]
    headers = ["Criterion", "Kind", "Phase", "User shares", "User knows", "Pass if"]
    background = (
        _note("Background the simulated user may mention: " + " / ".join(view.background))
        if view.background
        else ""
    )
    return _section("Criteria", _table(CRITERIA_CAPTION, headers, rows) + background)


def _case_follow_ups(view: CaseView) -> str:
    if not view.follow_ups:
        return _section("Follow-ups", _note("No follow-ups are declared for this case."))
    rows = [
        [item.follow_up_id, item.phase, "slash command" if item.slash else "chat", item.prompt]
        for item in view.follow_ups
    ]
    caption = (
        "Prompts the simulated user sends once no phase up to the follow-up's phase has a "
        "must criterion not met."
    )
    headers = ["Follow-up", "Phase", "Sent as", "Prompt"]
    return _section("Follow-ups", _table(caption, headers, rows))


def _case_section(case_id: str, view: CaseView | None) -> str:
    if view is None:
        return _section(f"Case {case_id}", _note("case not available in this store"))
    rows = [
        ("Case ID", case_id),
        ("Repository", view.repository_id),
        ("Voice", view.voice_id),
        ("Starting commit", view.starting_commit or UNKNOWN),
        ("Solution patch", "present" if view.solution_patch else "none"),
        ("Phases", " \u2192 ".join(view.phases) if view.phases else "none"),
        ("Agent seconds", _fmt_seconds(view.limits.agent_seconds)),
        ("Setup seconds", _fmt_seconds(view.limits.setup_seconds)),
        (
            "Required tools",
            ", ".join(view.required_tools) if view.required_tools else "none",
        ),
    ]
    children = [
        _definitions(rows),
        "<h3>Opening prompt</h3>",
        f"<pre>{_esc(view.opening_prompt)}</pre>",
        _case_criteria(view),
        _case_follow_ups(view),
    ]
    rubric_children = [
        _note("No default rubrics are skipped for this case.")
        if not view.skip_defaults
        else _note(f"Skipped default rubrics: {', '.join(view.skip_defaults)}.")
    ]
    if not view.rubrics:
        rubric_children.append(_note("No rubric criteria are retained for this case."))
    else:
        rubric_rows = [[item.criterion_id, item.origin, item.rubric] for item in view.rubrics]
        rubric_children.append(
            _table(
                "Quality rubrics scored by the judge; they never gate the outcome.",
                ["Criterion", "Origin", "Rubric"],
                rubric_rows,
            )
        )
    children.append(_section("Rubrics", "".join(rubric_children)))
    if not view.metrics:
        children.append(
            _section("Metrics commands", _note("No case metrics commands are retained."))
        )
    else:
        metric_rows = [
            [item.metrics_id, item.description, " ".join(item.command.argv)]
            for item in view.metrics
        ]
        caption = "Case-supplied metrics commands run against the final workspace."
        children.append(
            _section(
                "Metrics commands",
                _table(caption, ["Metrics", "Description", "Command"], metric_rows),
            )
        )
    return _section(f"Case {view.title}", "".join(children))


def _cases_section(cases: Mapping[str, CaseView | None]) -> str:
    if not cases:
        return _section("Cases", _note("No case summaries are included in this report."))
    inner = "".join(_case_section(case_id, cases[case_id]) for case_id in sorted(cases))
    return f"<section><h2>Cases</h2>{inner}</section>"


_STYLE = """
:root {
  color-scheme: light dark;
  --bg: #ffffff;
  --fg: #1a1a1a;
  --muted: #5a5a5a;
  --border: #d7d7d7;
  --stripe: #f4f6f9;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #14171c;
    --fg: #e8e8e8;
    --muted: #a0a6b0;
    --border: #3a3f47;
    --stripe: #1b1f26;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--fg);
  font: 15px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
}
main { max-width: 1440px; margin: 0 auto; padding: 24px 16px 64px; }
section { margin: 24px 0; padding: 16px; border: 1px solid var(--border); border-radius: 8px; }
h2 { margin-top: 0; }
.scroller { overflow-x: auto; }
.scroller::-webkit-scrollbar { height: 10px; }
.scroller::-webkit-scrollbar-thumb { background: var(--muted); border-radius: 5px; }
table { width: 100%; border-collapse: collapse; margin: 12px 0; font-size: 14px; }
caption { text-align: left; color: var(--muted); font-size: 13px; margin-bottom: 6px; }
th, td { border: 1px solid var(--border); padding: 6px 8px; text-align: left; vertical-align: top; }
thead th { background: var(--stripe); }
tbody tr:nth-child(even) { background: var(--stripe); }
.note { color: var(--muted); font-size: 13px; }
dl.definitions { display: grid; grid-template-columns: max-content 1fr; gap: 4px 12px; margin: 8px 0; }
dl.definitions dt { font-weight: 600; color: var(--muted); }
dl.definitions dd { margin: 0; }
pre { white-space: pre-wrap; word-break: break-word; background: var(--stripe); padding: 8px; border-radius: 6px; }
details.attempt { border: 1px solid var(--border); border-radius: 6px; margin: 8px 0; padding: 8px; }
details.attempt summary { cursor: pointer; font-weight: 600; }
table.topline td.number { text-align: right; white-space: nowrap; }
table.topline td.check { text-align: center; font-weight: 600; }
table.topline td.pass { color: #1a7f37; }
table.topline td.fail { color: #cf222e; }
table.topline tr.variant td { font-weight: 600; border-top: 2px solid var(--border); }
td.differs { background: rgba(207, 34, 46, 0.14); font-weight: 600; }
h2.run { margin: 40px 0 0; }
table.topline td.attempt { padding-left: 24px; font-family: ui-monospace, monospace; white-space: nowrap; }
table.topline td.label { white-space: nowrap; }
table.topline td.run { font-family: ui-monospace, monospace; white-space: nowrap; }
@media (prefers-color-scheme: dark) {
  table.topline td.pass { color: #3fb950; }
  table.topline td.fail { color: #f85149; }
}
"""


def _run_sections(report: RunReport, reasoning: Mapping[str, JudgeReasoningView]) -> str:
    return "".join(
        [
            _report_header(report),
            _results_section(report),
            _credit_section(report),
            _criteria_summary_section(report),
            _metrics_summary_section(report),
            _attempts_section(report, reasoning),
        ]
    )


def _page(title: str, body: str) -> str:
    return (
        "<!doctype html>"
        f'<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{_esc(title)}</title>"
        f"<style>{_STYLE}</style>"
        f"</head><body><main>{body}</main></body></html>"
    )


def render_report_html(
    entries: Sequence[tuple[RunReport, RunSetup | None]],
    cases: Mapping[str, CaseView | None],
    *,
    reasoning: Mapping[str, Mapping[str, JudgeReasoningView]] | None = None,
) -> str:
    combined = len(entries) > 1
    sections = "".join(
        (f'<h2 class="run">Run {_esc(report.run_id)}</h2>' if combined else "")
        + _run_sections(report, (reasoning or {}).get(report.run_id, {}))
        for report, _setup in entries
    )
    setups = [setup for _report, setup in entries if setup is not None]
    body = (
        _topline_section(entries)
        + (_setups_section(setups) if combined else "")
        + sections
        + _cases_section(cases)
    )
    title = "dryheave report " + ", ".join(
        _short(report.run_id, RUN_ID_CHARS) if combined else report.run_id
        for report, _setup in entries
    )
    return _page(title, body)
