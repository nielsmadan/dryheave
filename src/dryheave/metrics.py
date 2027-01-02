from collections import defaultdict
from collections.abc import Iterable

from pydantic import JsonValue

from dryheave.bench_models import PriceRate, PriceTable, TokenRates
from dryheave.drivers.models import NativeEvent, NativeUsage
from dryheave.errors import DryheaveError
from dryheave.models import TokenUsage
from dryheave.result_models import AgentPartKind, AgentPartMetrics, RoleMetrics, UsageCharge
from dryheave.role_models import RoleCall, RoleRecipe
from dryheave.runner_models import CapturedAttempt
from dryheave.serialization import canonical_json, digest, parse_json

TOKEN_FIELDS = ("uncached_input", "cache_read", "cache_write", "output", "reasoning")
BILLABLE_FIELDS = TOKEN_FIELDS[:-1]


def token_sum(usages: Iterable[TokenUsage | None]) -> TokenUsage:
    values: dict[str, list[int]] = defaultdict(list)
    cache_write_1h: list[int] = []
    cache_write_1h_known = True
    for usage in usages:
        if usage is not None:
            for field in TOKEN_FIELDS:
                value = getattr(usage, field)
                if value is not None:
                    values[field].append(value)
            if usage.cache_write is not None:
                if usage.cache_write_1h is None:
                    cache_write_1h_known = False
                else:
                    cache_write_1h.append(usage.cache_write_1h)
    totals = {field: sum(values[field]) if values[field] else None for field in TOKEN_FIELDS}
    output, reasoning = totals["output"], totals["reasoning"]
    if output is not None and reasoning is not None and reasoning > output:
        totals["reasoning"] = None
    totals["cache_write_1h"] = (
        sum(cache_write_1h) if cache_write_1h_known and cache_write_1h else None
    )
    return TokenUsage(
        **totals,
        provenance="Sum of observed non-overlapping categories; null categories remain unobserved.",
    )


def _write_cost(usage: TokenUsage, rate: TokenRates) -> tuple[float, str | None]:
    cache_write = usage.cache_write or 0
    if usage.cache_write_1h is not None and rate.cache_write_1h is not None:
        return (
            (cache_write - usage.cache_write_1h) * rate.cache_write
            + usage.cache_write_1h * rate.cache_write_1h
        ), None
    if cache_write and usage.cache_write_1h is None:
        return cache_write * rate.cache_write, (
            "The 1-hour cache-write split is unknown for this record; "
            "priced entirely at the 5-minute rate."
        )
    if cache_write and rate.cache_write_1h is None:
        return cache_write * rate.cache_write, (
            "The price table has no 1-hour cache-write rate; priced entirely at the 5-minute rate."
        )
    return cache_write * rate.cache_write, None


def cache_write_1h_from_raw(raw: dict[str, JsonValue]) -> int | None:
    creation = raw.get("cache_creation")
    if not isinstance(creation, dict):
        return None
    value = creation.get("ephemeral_1h_input_tokens")
    return value if type(value) is int and value >= 0 else None


def call_usage_with_raw_split(
    usage: TokenUsage | None, raw_stdout: bytes | None
) -> TokenUsage | None:
    if usage is None or usage.cache_write_1h is not None or usage.cache_write is None:
        return usage
    if raw_stdout is None:
        return usage
    try:
        content = parse_json(raw_stdout)
    except DryheaveError:
        return usage
    values = content.get("usage")
    if not isinstance(values, dict):
        return usage
    derived = cache_write_1h_from_raw(values)
    if derived is None or derived > usage.cache_write:
        return usage
    return usage.model_copy(update={"cache_write_1h": derived})


def total_input(usage: TokenUsage) -> int | None:
    if usage.uncached_input is None or usage.cache_read is None or usage.cache_write is None:
        return None
    return usage.uncached_input + usage.cache_read + usage.cache_write


def _tier(
    rate: PriceRate, usage: TokenUsage, *, per_request: bool
) -> tuple[TokenRates | None, str]:
    long_prompt = rate.long_prompt
    if long_prompt is None:
        return rate, ""
    total = total_input(usage)
    if not per_request or total is None:
        return None, (
            " The price depends on each request's total input, and this record is not known "
            "to cover a single request."
        )
    if total > long_prompt.above_total_input_tokens:
        return long_prompt, (
            f" Priced at the long-prompt rates: total input of {total} tokens exceeds "
            f"{long_prompt.above_total_input_tokens}."
        )
    return rate, ""


def _charge(
    record: UsageCharge,
    table: PriceTable | None,
    *,
    per_request: bool,
    provider: str | None = None,
) -> UsageCharge:
    model = record.observed_model or (
        record.requested_model if record.model_basis == "requested-root" else None
    )
    if record.cost is not None or table is None or model is None or record.usage is None:
        return record
    lookup = (
        f"{provider}/{model}"
        if provider is not None and record.observed_model is not None
        else model
    )
    rate = next((rate for rate in table.rates if rate.model == lookup), None)
    if rate is None or any(getattr(record.usage, name) is None for name in BILLABLE_FIELDS):
        return record
    tier, tier_reason = _tier(rate, record.usage, per_request=per_request)
    if tier is None:
        return record.model_copy(update={"reason": record.reason + tier_reason})
    write_cost, write_reason = _write_cost(record.usage, tier)
    cost = (
        sum(
            getattr(record.usage, name) * getattr(tier, name)
            for name in BILLABLE_FIELDS
            if name != "cache_write"
        )
        + write_cost
    ) / 1e6
    return record.model_copy(
        update={
            "cost": cost,
            "cost_kind": "estimated",
            "currency": table.currency,
            "price_version": table.version,
            "price_date": table.effective_date,
            "reason": record.reason + tier_reason + (" " + write_reason if write_reason else ""),
        }
    )


def _summary_totals(
    records: tuple[UsageCharge, ...], *, partial: bool
) -> tuple[TokenUsage, float | None, str | None, str]:
    currencies = {item.currency for item in records if item.cost is not None}
    costs = [item.cost for item in records if item.cost is not None]
    fixture = bool(records) and all(item.model_basis == "scripted" for item in records)
    tokens = token_sum(record.usage for record in records)
    complete = bool(records) and all(
        item.usage is not None
        and all(getattr(item.usage, field) is not None for field in BILLABLE_FIELDS)
        and item.cost is not None
        for item in records
    )
    known_cost = sum(costs) if costs and len(currencies) == 1 else None
    currency = next(iter(currencies)) if len(currencies) == 1 else None
    coverage = (
        "fixture"
        if fixture
        else "complete"
        if complete and not partial
        else "partial"
        if records
        else "unknown"
    )
    return tokens, known_cost, currency, coverage


def summarize_role(
    role: str,
    records: tuple[UsageCharge, ...],
    *,
    partial: bool,
    reason: str,
    parts: tuple[AgentPartMetrics, ...] = (),
) -> RoleMetrics:
    tokens, known_cost, currency, coverage = _summary_totals(records, partial=partial)
    return RoleMetrics.model_validate(
        {
            "role": role,
            "records": records,
            "known_tokens": tokens,
            "known_cost": known_cost,
            "currency": currency,
            "coverage": coverage,
            "reasons": (reason,),
            "parts": parts,
        }
    )


def _known_descendants(root: str | None, session_graph: dict[str, str | None]) -> set[str]:
    if root is None:
        return set()
    known = {root}
    for _ in session_graph:
        added = {child for child, parent in session_graph.items() if parent in known}
        if added <= known:
            break
        known.update(added)
    known.discard(root)
    return known


def _observed_model_and_provider(
    record: NativeUsage, events: tuple[NativeEvent, ...]
) -> tuple[str | None, str | None]:
    observed: str | None = None
    provider: str | None = None
    for event in events:
        if event.kind != "metadata" or event.source != record.source or event.line > record.line:
            continue
        same_thread = (record.thread_id is not None and event.thread_id == record.thread_id) or (
            event.thread_id is None
            and record.session_id is not None
            and event.session_id == record.session_id
            and (record.thread_id is None or record.thread_id == record.session_id)
        )
        if not same_thread:
            continue
        model = event.data.get("model")
        if isinstance(model, str):
            observed = model
        item_provider = event.data.get("provider")
        if isinstance(item_provider, str):
            provider = item_provider
    return observed, provider


def _part_key(
    record: NativeUsage,
    *,
    root: str | None,
    descendants: set[str],
    attributed_ids: set[str],
) -> tuple[AgentPartKind, str | None]:
    if (
        root is not None
        and record.session_id == root
        and record.thread_id == root
        and record.identity in attributed_ids
    ):
        return ("main", root)
    if (
        record.thread_id is not None
        and record.thread_id in descendants
        and record.identity in attributed_ids
    ):
        return ("subagent", record.thread_id)
    return ("unassigned", None)


def _effective_graph(
    session_graph: dict[str, str | None], events: tuple[NativeEvent, ...]
) -> dict[str, str | None]:
    graph = dict(session_graph)
    for event in events:
        if (
            event.kind == "metadata"
            and event.thread_id is not None
            and event.parent_session_id is not None
        ):
            graph[event.thread_id] = event.parent_session_id
    return graph


def _subagent_labels(
    events: tuple[NativeEvent, ...],
) -> dict[str, tuple[str | None, str | None]]:
    labels: dict[str, tuple[str | None, str | None]] = {}
    for event in events:
        if event.kind != "metadata" or event.thread_id is None:
            continue
        raw_name = event.data.get("agent_name")
        raw_type = event.data.get("agent_type")
        name = raw_name if isinstance(raw_name, str) and raw_name else None
        agent_type = raw_type if isinstance(raw_type, str) and raw_type else None
        if name is None and agent_type is None:
            continue
        prev_name, prev_type = labels.get(event.thread_id, (None, None))
        labels[event.thread_id] = (prev_name or name, prev_type or agent_type)
    return labels


def _part_metrics(
    kind: AgentPartKind,
    agent_id: str | None,
    parent_id: str | None,
    label: tuple[str | None, str | None],
    charges: tuple[UsageCharge, ...],
    *,
    partial: bool,
) -> AgentPartMetrics:
    name, agent_type = label
    tokens, known_cost, currency, coverage = _summary_totals(charges, partial=partial)
    models = tuple(
        dict.fromkeys(
            model
            for item in charges
            if (
                model := item.observed_model
                or (item.requested_model if item.model_basis == "requested-root" else None)
            )
            is not None
        )
    )
    return AgentPartMetrics.model_validate(
        {
            "kind": kind,
            "agent_id": agent_id,
            "parent_id": parent_id,
            "name": name,
            "agent_type": agent_type,
            "models": models,
            "known_tokens": tokens,
            "known_cost": known_cost,
            "currency": currency,
            "coverage": coverage,
            "record_count": len(charges),
        }
    )


def _agent_parts(
    grouped: dict[tuple[AgentPartKind, str | None], list[UsageCharge]],
    session_graph: dict[str, str | None],
    labels: dict[str, tuple[str | None, str | None]],
    *,
    partial: bool,
) -> tuple[AgentPartMetrics, ...]:
    if not any(kind == "subagent" for kind, _ in grouped):
        return ()
    order = {"main": 0, "subagent": 1, "unassigned": 2}
    ordered = sorted(grouped.items(), key=lambda item: order[item[0][0]])
    return tuple(
        _part_metrics(
            kind,
            agent_id,
            session_graph.get(agent_id) if kind == "subagent" and agent_id is not None else None,
            labels.get(agent_id, (None, None))
            if kind == "subagent" and agent_id is not None
            else (None, None),
            tuple(charges),
            partial=partial,
        )
        for (kind, agent_id), charges in ordered
    )


def fixture_charge(identity: str, reason: str) -> UsageCharge:
    return UsageCharge(
        identity=identity,
        usage=TokenUsage(
            uncached_input=0,
            cache_read=0,
            cache_write=0,
            output=0,
            reasoning=0,
            provenance="Explicit non-model fixture.",
        ),
        model_basis="scripted",
        cost=0.0,
        cost_kind="fixture",
        raw_evidence_sha256=digest(reason.encode()),
        reason=reason,
    )


def _cumulative(records: list[NativeUsage]) -> tuple[list[NativeUsage], bool]:
    previous: TokenUsage | None = None
    converted = []
    reset = False
    for record in records:
        current = record.usage
        if current is None:
            converted.append(record)
            continue
        values = {}
        decreased = previous is not None and any(
            getattr(current, field) is not None
            and getattr(previous, field) is not None
            and getattr(current, field) < getattr(previous, field)
            for field in BILLABLE_FIELDS
        )
        for field in (*TOKEN_FIELDS, "cache_write_1h"):
            value = getattr(current, field)
            before = getattr(previous, field) if previous else None
            values[field] = (
                value
                if decreased or previous is None
                else (
                    value - before
                    if value is not None and before is not None and value >= before
                    else None
                )
            )
        output, reasoning = values["output"], values["reasoning"]
        if output is not None and reasoning is not None and reasoning > output:
            values["reasoning"] = None
        cache_write, cache_write_1h = values["cache_write"], values["cache_write_1h"]
        if cache_write is not None and cache_write_1h is not None and cache_write_1h > cache_write:
            values["cache_write_1h"] = None
        converted.append(
            record.model_copy(
                update={
                    "usage": TokenUsage(
                        **values,
                        provenance="Observed cumulative delta; resets begin a new partial segment.",
                    )
                }
            )
        )
        previous = current
        reset = reset or decreased
    return converted, reset


def _native_records(capture: CapturedAttempt) -> tuple[list[NativeUsage], bool]:
    groups: dict[tuple[str | None, str | None], list[NativeUsage]] = defaultdict(list)
    for item in {
        record.identity: record for record in (*capture.usage.records, *capture.usage.unattributed)
    }.values():
        groups[(item.session_id, item.thread_id)].append(item)
    output = []
    reset = False
    for records in groups.values():
        responses = [item for item in records if item.accounting == "response"]
        if responses:
            output.extend(responses)
        else:
            cumulative, changed = _cumulative(
                [item for item in records if item.accounting == "cumulative"]
            )
            output.extend(cumulative)
            reset = reset or changed
        output.extend(item for item in records if item.accounting == "unknown")
    return output, reset


def agent_metrics(
    capture: CapturedAttempt | None,
    table: PriceTable | None,
    events: tuple[NativeEvent, ...] = (),
    requested_model: str | None = None,
) -> RoleMetrics:
    if capture is None:
        return summarize_role(
            "agent",
            (),
            partial=True,
            reason="No independently verified agent usage evidence is available.",
        )
    if capture.mode == "offline-fixture":
        return summarize_role(
            "agent",
            (fixture_charge("fixture-agent", "Explicit offline agent executed no model."),),
            partial=False,
            reason="Explicit offline agent fixture.",
        )
    records, reset = _native_records(capture)
    charges = []
    grouped: dict[tuple[AgentPartKind, str | None], list[UsageCharge]] = defaultdict(list)
    root = capture.launch.observed_session_id if capture.launch else None
    attributed_ids = {record.identity for record in capture.usage.records}
    descendants = _known_descendants(root, capture.usage.session_graph)
    requested = requested_model
    for record in records:
        key = _part_key(record, root=root, descendants=descendants, attributed_ids=attributed_ids)
        is_root = key[0] == "main"
        observed, provider = _observed_model_and_provider(record, events)
        if observed is None and is_root and capture.launch:
            observed = capture.launch.observed_model
        usage = (
            record.usage.model_copy(
                update={"provenance": "Native usage record " + digest(canonical_json(record))}
            )
            if record.usage
            else None
        )
        if usage is not None and usage.cache_write_1h is None and usage.cache_write is not None:
            derived = cache_write_1h_from_raw(record.raw)
            if derived is not None and derived <= usage.cache_write:
                usage = usage.model_copy(update={"cache_write_1h": derived})
        charge = _charge(
            UsageCharge(
                identity=digest(record.identity.encode()),
                usage=usage,
                observed_model=observed,
                requested_model=requested if is_root else None,
                model_basis="observed"
                if observed
                else "requested-root"
                if is_root and requested
                else "unknown",
                raw_evidence_sha256=digest(canonical_json(record)),
                reason="Observed native usage; descendant model is unknown unless metadata establishes it.",
            ),
            table,
            per_request=record.accounting == "response",
            provider=provider,
        )
        charges.append(charge)
        grouped[key].append(charge)
    parts = _agent_parts(
        grouped,
        _effective_graph(capture.usage.session_graph, events),
        _subagent_labels(events),
        partial=True,
    )
    return summarize_role(
        "agent",
        tuple(charges),
        partial=True,
        reason=capture.usage.reason
        + (
            " Cumulative reset observed; known segments retained with partial coverage."
            if reset
            else ""
        ),
        parts=parts,
    )


def call_metrics(
    role: str,
    calls: tuple[RoleCall, ...],
    recipe: RoleRecipe | None,
    table: PriceTable | None,
    raw_stdout: dict[str, bytes] | None = None,
) -> RoleMetrics:
    if recipe is None and not calls:
        return summarize_role(
            role,
            (
                fixture_charge(
                    "not-configured", "This role was not configured and made no model call."
                ),
            ),
            partial=False,
            reason="Role not configured.",
        )
    charges = []
    for call in calls:
        if recipe is not None and recipe.kind == "scripted" and call.status == "completed":
            charges.append(
                fixture_charge(call.call_id, "Explicit scripted simulated user made no model call.")
            )
            continue
        usage = call_usage_with_raw_split(call.usage, (raw_stdout or {}).get(call.call_id))
        charges.append(
            _charge(
                UsageCharge(
                    identity=call.call_id,
                    usage=usage,
                    observed_model=call.observed_model,
                    requested_model=recipe.model if recipe else None,
                    model_basis="observed"
                    if call.observed_model
                    else "requested-root"
                    if recipe and recipe.model
                    else "unknown",
                    cost=call.cost,
                    cost_kind="provider" if call.cost is not None else "unknown",
                    raw_evidence_sha256=digest(canonical_json(call)),
                    reason=call.usage_reason,
                ),
                table,
                per_request=False,
            )
        )
    if not calls and recipe is not None:
        charges.append(
            fixture_charge("no-calls", "Durable grading observed no calls for this role.")
        )
    return summarize_role(
        role,
        tuple(charges),
        partial=any(call.status != "completed" for call in calls),
        reason="Every durable call intent is retained, including failed or interrupted calls; unknown usage and costs remain null.",
    )
