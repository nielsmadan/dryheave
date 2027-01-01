import pytest

from conftest import HOST
from dryheave.bench_models import LongPromptRates, PriceRate, PriceTable
from dryheave.benches import create_bench
from dryheave.drivers.models import NativeEvent, NativeUsage, UsageObservation
from dryheave.metrics import agent_metrics, call_metrics
from dryheave.models import CommandSpec, TokenUsage
from dryheave.role_models import RoleCall, RoleRecipe
from dryheave.runner import load_capture, run_bench
from dryheave.runner_models import RunOptions


def tokens(number):
    return TokenUsage(
        uncached_input=number,
        cache_read=0,
        cache_write=0,
        output=number,
        reasoning=0,
        provenance="fixture measurement",
    )


def table():
    return PriceTable(
        version="fixture-2026-v1",
        effective_date="2026-01-01",
        currency="EUR",
        rates=(
            PriceRate(
                model="root-model", uncached_input=1.0, cache_read=0.5, cache_write=1.0, output=2.0
            ),
        ),
    )


def native(identity, number, *, accounting="cumulative", session="root", line=1):
    return NativeUsage(
        identity=identity,
        session_id=session,
        thread_id=session,
        turn_id=None,
        root_turn_id=None,
        response_id=identity if accounting == "response" else None,
        source="native",
        line=line,
        accounting=accounting,
        usage=tokens(number),
        raw={"input_tokens": number, "output_tokens": number},
    )


@pytest.mark.integration
def test_cumulative_deltas_resets_and_descendant_model_attribution(store, benchmark):
    summary = run_bench(
        store,
        create_bench(store, benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    capture = load_capture(store, summary.pending_grading[0])
    launch = capture.launch.model_copy(
        update={"observed_session_id": "root", "observed_model": "root-model"}
    )
    capture = capture.model_copy(
        update={
            "mode": "native",
            "launch": launch,
            "usage": UsageObservation(
                records=(
                    native("one", 10),
                    native("two", 20),
                    native("reset", 3),
                    native("child", 7, session="child", accounting="response"),
                ),
                unattributed=(),
                session_graph={"root": None, "child": "root"},
                missing_session_usage=(),
            ),
        }
    )
    metrics = agent_metrics(capture, table(), requested_model="root-model")
    assert metrics.known_tokens.uncached_input == 30
    assert metrics.known_cost == 69 / 1e6
    assert metrics.coverage == "partial"
    assert metrics.records[-1].cost is None
    assert metrics.records[-1].requested_model is None
    assert "reset" in metrics.reasons[0]
    event = NativeEvent(
        kind="metadata", session_id="child", source="native", line=0, data={"model": "root-model"}
    )
    priced = agent_metrics(capture, table(), (event,), "root-model")
    assert priced.known_cost == 90 / 1e6
    assert priced.records[-1].model_basis == "observed"
    assert priced.records[0].price_version == "fixture-2026-v1"


@pytest.mark.integration
def test_response_dedupe_supersedes_cumulative_and_does_not_invent_unknown_cost(store, benchmark):
    summary = run_bench(
        store,
        create_bench(store, benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    capture = load_capture(store, summary.pending_grading[0])
    record = native("response", 10, accounting="response")
    capture = capture.model_copy(
        update={
            "mode": "native",
            "usage": UsageObservation(
                records=(native("cumulative", 40), record, record),
                unattributed=(),
                session_graph={"root": None},
                missing_session_usage=(),
            ),
        }
    )
    metrics = agent_metrics(capture, None)
    assert len(metrics.records) == 1
    assert metrics.known_tokens.output == 10
    assert metrics.known_cost is None


def test_failed_role_calls_retain_known_spend_and_unknown_calls_are_not_zero():
    recipe = RoleRecipe(
        kind="json-command",
        isolation="trusted-native",
        model="root-model",
        command=CommandSpec(argv=("fixture",)),
    )
    calls = (
        RoleCall(call_id="known", status="failed", usage=tokens(100)),
        RoleCall(call_id="unknown", status="interrupted"),
    )
    metrics = call_metrics("judge", calls, recipe, table())
    assert metrics.known_cost == 300 / 1e6
    assert metrics.records[1].cost is None
    assert metrics.coverage == "partial"
    assert metrics.records[0].price_date == "2026-01-01"


def test_partial_reasoning_observations_preserve_valid_aggregate_subset():
    from dryheave.metrics import token_sum

    result = token_sum(
        (
            TokenUsage(output=2, reasoning=1, provenance="complete output"),
            TokenUsage(reasoning=10, provenance="output absent"),
        )
    )
    assert result.output == 2
    assert result.reasoning is None


def test_token_sum_requires_every_cache_write_record_to_carry_the_1h_split():
    from dryheave.metrics import token_sum

    known = token_sum(
        (
            TokenUsage(cache_write=10, cache_write_1h=4, provenance="a"),
            TokenUsage(cache_write=20, cache_write_1h=6, provenance="b"),
        )
    )
    assert known.cache_write == 30
    assert known.cache_write_1h == 10
    unknown = token_sum(
        (
            TokenUsage(cache_write=10, cache_write_1h=4, provenance="a"),
            TokenUsage(cache_write=20, provenance="b"),
        )
    )
    assert unknown.cache_write == 30
    assert unknown.cache_write_1h is None


def test_cumulative_clips_a_1h_delta_that_would_exceed_the_cache_write_delta():
    from dryheave.metrics import _cumulative

    def usage(cache_write, cache_write_1h):
        return TokenUsage(
            cache_write=cache_write, cache_write_1h=cache_write_1h, provenance="native"
        )

    first = NativeUsage(
        identity="r1",
        session_id="s",
        thread_id="s",
        turn_id=None,
        root_turn_id=None,
        response_id=None,
        source="native",
        line=1,
        accounting="cumulative",
        usage=usage(10, 2),
        raw={},
    )
    second = NativeUsage(
        identity="r2",
        session_id="s",
        thread_id="s",
        turn_id=None,
        root_turn_id=None,
        response_id=None,
        source="native",
        line=2,
        accounting="cumulative",
        usage=usage(12, 10),
        raw={},
    )
    converted, reset = _cumulative([first, second])
    assert not reset
    assert converted[1].usage.cache_write == 2
    assert converted[1].usage.cache_write_1h is None


def _mixed_usage(cache_write, cache_write_1h):
    return TokenUsage(
        uncached_input=0,
        cache_read=0,
        cache_write=cache_write,
        cache_write_1h=cache_write_1h,
        output=0,
        reasoning=0,
        provenance="fixture",
    )


def _usage_charge(usage):
    from dryheave.result_models import UsageCharge

    return UsageCharge(
        identity="x",
        usage=usage,
        observed_model="root-model",
        requested_model=None,
        model_basis="observed",
        raw_evidence_sha256="0" * 64,
        reason="fixture usage",
    )


def test_charge_prices_a_mixed_5m_and_1h_cache_write_record_exactly():
    from dryheave.metrics import _charge

    rate_table = PriceTable(
        version="fixture-2026-v2",
        effective_date="2026-01-01",
        currency="EUR",
        rates=(
            PriceRate(
                model="root-model",
                uncached_input=1.0,
                cache_read=0.5,
                cache_write=1.0,
                cache_write_1h=2.0,
                output=2.0,
            ),
        ),
    )
    charge = _usage_charge(_mixed_usage(100, 40))
    priced = _charge(charge, rate_table, per_request=True)
    assert priced.cost == (60 * 1.0 + 40 * 2.0) / 1e6


def test_charge_without_a_1h_rate_prices_all_writes_at_the_5m_rate():
    from dryheave.metrics import _charge

    rate_table = PriceTable(
        version="fixture-2026-v2",
        effective_date="2026-01-01",
        currency="EUR",
        rates=(
            PriceRate(
                model="root-model", uncached_input=1.0, cache_read=0.5, cache_write=1.0, output=2.0
            ),
        ),
    )
    charge = _usage_charge(_mixed_usage(100, 40))
    priced = _charge(charge, rate_table, per_request=True)
    assert priced.cost == 100 * 1.0 / 1e6
    assert "5-minute rate" in priced.reason


def _tiered_table():
    return PriceTable(
        version="fixture-2026-v3",
        effective_date="2026-01-01",
        currency="EUR",
        rates=(
            PriceRate(
                model="root-model",
                uncached_input=1.0,
                cache_read=0.1,
                cache_write=1.0,
                cache_write_1h=2.0,
                output=2.0,
                long_prompt=LongPromptRates(
                    above_total_input_tokens=1000,
                    uncached_input=5.0,
                    cache_read=0.5,
                    cache_write=5.0,
                    cache_write_1h=10.0,
                    output=10.0,
                ),
            ),
        ),
    )


def _prompt_usage(uncached, cache_read, cache_write=0, cache_write_1h=0):
    return TokenUsage(
        uncached_input=uncached,
        cache_read=cache_read,
        cache_write=cache_write,
        cache_write_1h=cache_write_1h,
        output=10,
        reasoning=0,
        provenance="fixture",
    )


@pytest.mark.parametrize(
    "usage,expected",
    [
        (_prompt_usage(100, 900), (100 * 1.0 + 900 * 0.1 + 10 * 2.0) / 1e6),
        (_prompt_usage(100, 901), (100 * 5.0 + 901 * 0.5 + 10 * 10.0) / 1e6),
        (
            _prompt_usage(100, 0, cache_write=901, cache_write_1h=300),
            (100 * 5.0 + 601 * 5.0 + 300 * 10.0 + 10 * 10.0) / 1e6,
        ),
    ],
)
def test_charge_prices_a_request_by_its_total_input_including_cache_reads_and_writes(
    usage, expected
):
    from dryheave.metrics import _charge

    priced = _charge(_usage_charge(usage), _tiered_table(), per_request=True)
    assert priced.cost == pytest.approx(expected)


def test_charge_says_when_it_applied_the_long_prompt_rates():
    from dryheave.metrics import _charge

    priced = _charge(_usage_charge(_prompt_usage(100, 901)), _tiered_table(), per_request=True)
    assert "long-prompt rates: total input of 1001 tokens exceeds 1000" in priced.reason


def test_charge_leaves_a_record_not_known_to_be_one_request_of_a_tiered_model_unpriced():
    from dryheave.metrics import _charge

    priced = _charge(_usage_charge(_prompt_usage(100, 0)), _tiered_table(), per_request=False)
    assert priced.cost is None
    assert "not known to cover a single request" in priced.reason


def test_role_calls_of_a_tiered_model_stay_unpriced():
    recipe = RoleRecipe(
        kind="json-command",
        isolation="trusted-native",
        model="root-model",
        command=CommandSpec(argv=("fixture",)),
    )
    calls = (RoleCall(call_id="judge", status="completed", usage=tokens(100)),)
    metrics = call_metrics("judge", calls, recipe, _tiered_table())
    assert metrics.records[0].cost is None
    assert "not known to cover a single request" in metrics.records[0].reason


@pytest.mark.integration
@pytest.mark.parametrize(
    "accounting,expected",
    [("response", (1001 * 5.0 + 1001 * 10.0) / 1e6), ("cumulative", None)],
)
def test_agent_metrics_tiers_only_single_response_records(store, benchmark, accounting, expected):
    summary = run_bench(
        store,
        create_bench(store, benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    capture = load_capture(store, summary.pending_grading[0])
    capture = capture.model_copy(
        update={
            "mode": "native",
            "launch": capture.launch.model_copy(
                update={"observed_session_id": "root", "observed_model": "root-model"}
            ),
            "usage": UsageObservation(
                records=(native("record", 1001, accounting=accounting),),
                unattributed=(),
                session_graph={"root": None},
                missing_session_usage=(),
            ),
        }
    )
    metrics = agent_metrics(capture, _tiered_table(), requested_model="root-model")
    assert metrics.records[0].cost == (pytest.approx(expected) if expected else None)


@pytest.mark.integration
def test_agent_metrics_derives_the_1h_split_from_raw_usage_evidence_when_missing(store, benchmark):
    summary = run_bench(
        store,
        create_bench(store, benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    capture = load_capture(store, summary.pending_grading[0])
    launch = capture.launch.model_copy(
        update={"observed_session_id": "root", "observed_model": "root-model"}
    )
    record = NativeUsage(
        identity="response",
        session_id="root",
        thread_id="root",
        turn_id=None,
        root_turn_id=None,
        response_id="response",
        source="native",
        line=1,
        accounting="response",
        usage=TokenUsage(
            uncached_input=0,
            cache_read=0,
            cache_write=100,
            output=0,
            reasoning=0,
            provenance="native usage",
        ),
        raw={"cache_creation": {"ephemeral_1h_input_tokens": 40}},
    )
    capture = capture.model_copy(
        update={
            "mode": "native",
            "launch": launch,
            "usage": UsageObservation(
                records=(record,),
                unattributed=(),
                session_graph={"root": None},
                missing_session_usage=(),
            ),
        }
    )
    rate_table = PriceTable(
        version="fixture-2026-v2",
        effective_date="2026-01-01",
        currency="EUR",
        rates=(
            PriceRate(
                model="root-model",
                uncached_input=1.0,
                cache_read=0.5,
                cache_write=1.0,
                cache_write_1h=2.0,
                output=2.0,
            ),
        ),
    )
    metrics = agent_metrics(capture, rate_table, requested_model="root-model")
    assert metrics.records[0].usage.cache_write_1h == 40
    assert metrics.known_cost == (60 * 1.0 + 40 * 2.0) / 1e6


def _launch(session_id="root", model="root-model"):
    from dryheave.drivers.models import LaunchObservation

    return LaunchObservation(
        transport="fixture",
        transport_version="0",
        session="s",
        runtime="r",
        requested_profile_id="0" * 64,
        requested_argv=("fixture",),
        requested_cwd="/fixture",
        observed_session_id=session_id,
        observed_model=model,
    )


def _capture(usage, *, launch=None):
    from dryheave.runner_models import CapturedAttempt

    return CapturedAttempt.model_construct(
        mode="native",
        launch=_launch() if launch is None else launch,
        usage=usage,
    )


def _multi_model_table():
    return PriceTable(
        version="fixture-multi-v1",
        effective_date="2026-01-01",
        currency="USD",
        rates=(
            PriceRate(
                model="root-model",
                uncached_input=10.0,
                cache_read=1.0,
                cache_write=5.0,
                output=20.0,
            ),
            PriceRate(
                model="sub-model",
                uncached_input=2.0,
                cache_read=0.2,
                cache_write=1.0,
                output=4.0,
            ),
        ),
    )


def _assert_parts_sum_to_total(metrics):
    for field in ("uncached_input", "cache_write", "cache_read", "output"):
        values = [
            getattr(part.known_tokens, field)
            for part in metrics.parts
            if getattr(part.known_tokens, field) is not None
        ]
        expected = sum(values) if values else None
        assert getattr(metrics.known_tokens, field) == expected
    assert sum(part.record_count for part in metrics.parts) == len(metrics.records)
    costs = [part.known_cost for part in metrics.parts if part.known_cost is not None]
    assert metrics.known_cost == (pytest.approx(sum(costs)) if costs else None)


def _feed_claude_files(files):
    from dryheave.drivers.claude import ClaudeAdapter
    from dryheave.drivers.usage import UsageLedger
    from dryheave.models import AgentKind

    events = []
    ledger = UsageLedger(AgentKind.CLAUDE)
    graph = {}
    for source, records in files.items():
        adapter = ClaudeAdapter()
        for line, record in enumerate(records, 1):
            for raw_event in adapter.feed(record):
                event = raw_event.model_copy(update={"source": source, "line": line})
                events.append(event)
                if event.kind == "metadata" and event.session_id is not None:
                    thread = event.thread_id or event.session_id
                    if event.parent_session_id is not None:
                        graph[thread] = event.parent_session_id
                    else:
                        graph.setdefault(
                            thread, event.session_id if thread != event.session_id else None
                        )
                elif event.kind == "usage":
                    ledger.add(event)
    return tuple(events), ledger.snapshot(), graph


def _feed_codex_files(files):
    from dryheave.drivers.codex import CodexAdapter
    from dryheave.drivers.usage import UsageLedger
    from dryheave.models import AgentKind

    events = []
    ledger = UsageLedger(AgentKind.CODEX)
    graph = {}
    for source, records in files.items():
        adapter = CodexAdapter()
        for line, record in enumerate(records, 1):
            if adapter.skips_next():
                adapter.skip()
                continue
            for raw_event in adapter.feed(record):
                event = raw_event.model_copy(update={"source": source, "line": line})
                events.append(event)
                if event.kind == "metadata" and event.session_id is not None:
                    thread = event.thread_id or event.session_id
                    if event.parent_session_id is not None:
                        graph[thread] = event.parent_session_id
                    else:
                        graph.setdefault(
                            thread, event.session_id if thread != event.session_id else None
                        )
                elif event.kind == "usage":
                    ledger.add(event)
    return tuple(events), ledger.snapshot(), graph


def test_claude_subagent_sharing_session_id_is_not_priced_as_root_model():
    sub = NativeUsage(
        identity="root:sub-1:r-sub",
        session_id="root",
        thread_id="sub-1",
        turn_id=None,
        root_turn_id=None,
        response_id="r-sub",
        source="shared.jsonl",
        line=2,
        accounting="response",
        usage=TokenUsage(
            uncached_input=100,
            cache_read=20,
            cache_write=10,
            output=5,
            reasoning=0,
            provenance="fixture",
        ),
        raw={},
    )
    root_metadata = NativeEvent(
        kind="metadata",
        session_id="root",
        thread_id="root",
        source="shared.jsonl",
        line=1,
        data={"model": "root-model"},
    )
    capture = _capture(
        UsageObservation(
            records=(sub,),
            unattributed=(),
            session_graph={"root": None, "sub-1": "root"},
            missing_session_usage=(),
        )
    )
    metrics = agent_metrics(
        capture, _multi_model_table(), (root_metadata,), requested_model="root-model"
    )
    assert metrics.records[0].observed_model is None
    assert metrics.records[0].requested_model is None
    assert metrics.records[0].model_basis == "unknown"
    assert metrics.records[0].cost is None
    assert metrics.known_cost is None
    assert (
        metrics.known_tokens.uncached_input,
        metrics.known_tokens.cache_write,
        metrics.known_tokens.cache_read,
        metrics.known_tokens.output,
    ) == (100, 10, 20, 5)
    assert len(metrics.parts) == 1
    assert metrics.parts[0].kind == "subagent"
    assert metrics.parts[0].agent_id == "sub-1"
    assert metrics.parts[0].models == ()
    assert metrics.parts[0].known_cost is None
    _assert_parts_sum_to_total(metrics)


def test_claude_main_and_two_subagents_split_usage_and_cost():
    files = {
        "root.jsonl": [
            {
                "type": "user",
                "uuid": "u1",
                "sessionId": "root",
                "cwd": "/fixture",
                "message": {"role": "user", "content": "Review"},
            },
            {
                "type": "assistant",
                "uuid": "a1",
                "parentUuid": "u1",
                "sessionId": "root",
                "isSidechain": False,
                "message": {
                    "id": "r-main",
                    "role": "assistant",
                    "model": "root-model",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "call-a",
                            "name": "Agent",
                            "input": {
                                "name": "reviewer",
                                "description": "Review diff",
                                "subagent_type": "code-reviewer",
                            },
                        },
                        {
                            "type": "tool_use",
                            "id": "call-b",
                            "name": "Agent",
                            "input": {"description": "Check edge cases"},
                        },
                    ],
                    "usage": {
                        "input_tokens": 100,
                        "cache_creation_input_tokens": 50,
                        "cache_read_input_tokens": 200,
                        "output_tokens": 25,
                    },
                },
            },
            {
                "type": "user",
                "uuid": "tr-a",
                "parentUuid": "a1",
                "sessionId": "root",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "call-a", "content": "ok"}],
                },
                "toolUseResult": {"status": "async_launched", "isAsync": True, "agentId": "sub-a"},
            },
            {
                "type": "user",
                "uuid": "tr-b",
                "parentUuid": "a1",
                "sessionId": "root",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "call-b", "content": "ok"}],
                },
                "toolUseResult": {
                    "status": "completed",
                    "agentId": "sub-b",
                    "agentType": "Explore",
                },
            },
        ],
        "subagents/sub-a.jsonl": [
            {
                "type": "assistant",
                "uuid": "sa1",
                "sessionId": "root",
                "agentId": "sub-a",
                "isSidechain": True,
                "cwd": "/fixture",
                "message": {
                    "id": "r-sub-a",
                    "role": "assistant",
                    "model": "sub-model",
                    "content": [{"type": "text", "text": "Checking"}],
                    "usage": {
                        "input_tokens": 40,
                        "cache_creation_input_tokens": 10,
                        "cache_read_input_tokens": 80,
                        "output_tokens": 15,
                    },
                },
            }
        ],
        "subagents/sub-b.jsonl": [
            {
                "type": "assistant",
                "uuid": "sb1",
                "sessionId": "root",
                "agentId": "sub-b",
                "isSidechain": True,
                "cwd": "/fixture",
                "message": {
                    "id": "r-sub-b",
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Checking"}],
                    "usage": {
                        "input_tokens": 30,
                        "cache_creation_input_tokens": 5,
                        "cache_read_input_tokens": 60,
                        "output_tokens": 10,
                    },
                },
            }
        ],
    }
    events, records, graph = _feed_claude_files(files)
    capture = _capture(
        UsageObservation(
            records=records,
            unattributed=(),
            session_graph=graph,
            missing_session_usage=(),
        )
    )
    metrics = agent_metrics(capture, _multi_model_table(), events, requested_model="root-model")
    assert [
        (part.kind, part.agent_id, part.parent_id, part.name, part.agent_type)
        for part in metrics.parts
    ] == [
        ("main", "root", None, None, None),
        ("subagent", "sub-a", "root", "reviewer", "code-reviewer"),
        ("subagent", "sub-b", "root", "Check edge cases", "Explore"),
    ]
    main, sub_a, sub_b = metrics.parts
    assert main.models == ("root-model",)
    assert main.known_cost == pytest.approx((100 * 10 + 50 * 5 + 200 * 1 + 25 * 20) / 1e6)
    assert sub_a.models == ("sub-model",)
    assert sub_a.known_cost == pytest.approx((40 * 2 + 10 * 1 + 80 * 0.2 + 15 * 4) / 1e6)
    assert sub_b.models == ()
    assert sub_b.known_cost is None
    assert (
        sub_b.known_tokens.uncached_input,
        sub_b.known_tokens.cache_write,
        sub_b.known_tokens.cache_read,
        sub_b.known_tokens.output,
    ) == (30, 5, 60, 10)
    _assert_parts_sum_to_total(metrics)


def test_codex_main_and_two_subagents_split_usage_and_cost():
    files = {
        "root.jsonl": [
            {"type": "session_meta", "payload": {"id": "root", "cwd": "/fixture"}},
            {"type": "turn_context", "payload": {"model": "root-model", "effort": "low"}},
            {
                "type": "token_usage_record",
                "payload": {
                    "thread_id": "root",
                    "session_id": "root",
                    "response_id": "r-main",
                    "usage": {
                        "input_tokens": 300,
                        "cached_input_tokens": 100,
                        "cache_write_input_tokens": 20,
                        "output_tokens": 40,
                        "reasoning_output_tokens": 0,
                    },
                },
            },
        ],
        "sub-1.jsonl": [
            {
                "type": "session_meta",
                "payload": {
                    "id": "sub-1",
                    "parent_thread_id": "root",
                    "subagent_history_start_ordinal": 2,
                    "source": {
                        "subagent": {
                            "thread_spawn": {
                                "parent_thread_id": "root",
                                "agent_nickname": "atlas",
                                "agent_role": "reviewer",
                            }
                        }
                    },
                    "cwd": "/fixture",
                },
            },
            {"type": "turn_context", "payload": {"model": "copied-ignored"}},
            {"type": "turn_context", "payload": {"model": "sub-model", "effort": "low"}},
            {
                "type": "token_usage_record",
                "payload": {
                    "thread_id": "sub-1",
                    "session_id": "root",
                    "response_id": "r-sub-1",
                    "usage": {
                        "input_tokens": 120,
                        "cached_input_tokens": 50,
                        "cache_write_input_tokens": 10,
                        "output_tokens": 15,
                        "reasoning_output_tokens": 0,
                    },
                },
            },
        ],
        "sub-2.jsonl": [
            {
                "type": "session_meta",
                "payload": {
                    "id": "sub-2",
                    "source": {
                        "subagent": {
                            "thread_spawn": {
                                "parent_thread_id": "root",
                                "agent_nickname": "scout",
                                "agent_type": "explorer",
                            }
                        }
                    },
                    "cwd": "/fixture",
                },
            },
            {
                "type": "token_usage_record",
                "payload": {
                    "thread_id": "sub-2",
                    "session_id": "sub-2",
                    "response_id": "r-sub-2",
                    "usage": {
                        "input_tokens": 90,
                        "cached_input_tokens": 40,
                        "cache_write_input_tokens": 0,
                        "output_tokens": 10,
                        "reasoning_output_tokens": 0,
                    },
                },
            },
        ],
    }
    events, records, graph = _feed_codex_files(files)
    capture = _capture(
        UsageObservation(
            records=records,
            unattributed=(),
            session_graph=graph,
            missing_session_usage=(),
        )
    )
    metrics = agent_metrics(capture, _multi_model_table(), events, requested_model="root-model")
    assert [
        (part.kind, part.agent_id, part.parent_id, part.name, part.agent_type)
        for part in metrics.parts
    ] == [
        ("main", "root", None, None, None),
        ("subagent", "sub-1", "root", "atlas", "reviewer"),
        ("subagent", "sub-2", "root", "scout", "explorer"),
    ]
    main, sub_1, sub_2 = metrics.parts
    assert main.models == ("root-model",)
    assert main.known_cost == pytest.approx((180 * 10 + 20 * 5 + 100 * 1 + 40 * 20) / 1e6)
    assert sub_1.models == ("sub-model",)
    assert sub_1.known_cost == pytest.approx((60 * 2 + 10 * 1 + 50 * 0.2 + 15 * 4) / 1e6)
    assert sub_2.models == ()
    assert sub_2.known_cost is None
    assert (
        sub_2.known_tokens.uncached_input,
        sub_2.known_tokens.cache_write,
        sub_2.known_tokens.cache_read,
        sub_2.known_tokens.output,
    ) == (50, 0, 40, 10)
    _assert_parts_sum_to_total(metrics)


def test_unassigned_and_unknown_tokens_are_kept_separate_from_main():
    main = native("main", 10, accounting="response", session="root")
    sub = native("sub-a", 4, accounting="response", session="sub-a")
    orphan = NativeUsage(
        identity="orphan:orphan:r-orphan",
        session_id="orphan",
        thread_id="orphan",
        turn_id=None,
        root_turn_id=None,
        response_id="r-orphan",
        source="other.jsonl",
        line=1,
        accounting="response",
        usage=TokenUsage(uncached_input=7, provenance="fixture"),
        raw={},
    )
    missing_thread = NativeUsage(
        identity="root:None:r-missing",
        session_id="root",
        thread_id=None,
        turn_id=None,
        root_turn_id=None,
        response_id="r-missing",
        source="root.jsonl",
        line=2,
        accounting="response",
        usage=TokenUsage(output=3, provenance="fixture"),
        raw={},
    )
    capture = _capture(
        UsageObservation(
            records=(main, sub, missing_thread),
            unattributed=(orphan,),
            session_graph={"root": None, "sub-a": "root"},
            missing_session_usage=(),
        )
    )
    metrics = agent_metrics(capture, _multi_model_table(), requested_model="root-model")
    assert [part.kind for part in metrics.parts] == ["main", "subagent", "unassigned"]
    main_part, sub_part, unassigned = metrics.parts
    assert main_part.known_tokens.uncached_input == 10
    assert main_part.known_tokens.output == 10
    assert sub_part.agent_id == "sub-a"
    assert unassigned.known_tokens.uncached_input == 7
    assert unassigned.known_tokens.cache_write is None
    assert unassigned.known_tokens.cache_read is None
    assert unassigned.known_tokens.output == 3
    assert unassigned.known_cost is None
    assert unassigned.record_count == 2
    _assert_parts_sum_to_total(metrics)


def test_single_agent_run_without_subagents_omits_parts_even_with_missing_thread_id():
    missing_thread = NativeUsage(
        identity="root:None:r-missing",
        session_id="root",
        thread_id=None,
        turn_id=None,
        root_turn_id=None,
        response_id="r-missing",
        source="root.jsonl",
        line=2,
        accounting="response",
        usage=TokenUsage(output=3, provenance="fixture"),
        raw={},
    )
    capture = _capture(
        UsageObservation(
            records=(native("main", 10, accounting="response", session="root"), missing_thread),
            unattributed=(),
            session_graph={"root": None},
            missing_session_usage=(),
        )
    )
    metrics = agent_metrics(capture, _multi_model_table(), requested_model="root-model")
    assert metrics.parts == ()
    assert "parts" not in metrics.model_dump(mode="json")


def test_two_subagents_with_same_name_and_type_stay_separate():
    sub_one = native("r-one", 5, accounting="response", session="sub-1")
    sub_two = native("r-two", 9, accounting="response", session="sub-2")
    events = (
        NativeEvent(
            kind="metadata",
            session_id="sub-1",
            thread_id="sub-1",
            source="native",
            line=0,
            data={"model": "sub-model", "agent_name": "reviewer", "agent_type": "code-reviewer"},
        ),
        NativeEvent(
            kind="metadata",
            session_id="sub-2",
            thread_id="sub-2",
            source="native",
            line=0,
            data={"model": "sub-model", "agent_name": "reviewer", "agent_type": "code-reviewer"},
        ),
    )
    capture = _capture(
        UsageObservation(
            records=(sub_one, sub_two),
            unattributed=(),
            session_graph={"root": None, "sub-1": "root", "sub-2": "root"},
            missing_session_usage=(),
        )
    )
    metrics = agent_metrics(capture, _multi_model_table(), events, requested_model="root-model")
    assert [
        (part.agent_id, part.name, part.agent_type, part.known_tokens.uncached_input)
        for part in metrics.parts
    ] == [
        ("sub-1", "reviewer", "code-reviewer", 5),
        ("sub-2", "reviewer", "code-reviewer", 9),
    ]
    _assert_parts_sum_to_total(metrics)


def test_tiny_output_subagent_is_retained_and_sums_match_total():
    def usage_record(thread_id, response_id, counts):
        uncached, write, read, output = counts
        return NativeUsage(
            identity=f"root:{thread_id}:{response_id}",
            session_id="root",
            thread_id=thread_id,
            turn_id=None,
            root_turn_id=None,
            response_id=response_id,
            source=f"{thread_id}.jsonl",
            line=1,
            accounting="response",
            usage=TokenUsage(
                uncached_input=uncached,
                cache_write=write,
                cache_read=read,
                output=output,
                reasoning=0,
                provenance="fixture",
            ),
            raw={},
        )

    records = (
        usage_record("root", "r-main", (16, 18133, 218461, 2829)),
        usage_record("sub-c", "r-c", (4, 4417, 7511, 1898)),
        usage_record("sub-i", "r-i", (4, 4636, 7546, 2056)),
        usage_record("sub-g", "r-g", (2, 17763, 0, 4)),
    )
    events = (
        NativeEvent(
            kind="metadata",
            session_id="root",
            parent_session_id="root",
            thread_id="sub-c",
            source="root.jsonl",
            line=1,
            data={"agent_type": "correctness", "agent_name": "Check correctness"},
        ),
        NativeEvent(
            kind="metadata",
            session_id="root",
            parent_session_id="root",
            thread_id="sub-i",
            source="root.jsonl",
            line=2,
            data={"agent_type": "interface", "agent_name": "Check interface"},
        ),
        NativeEvent(
            kind="metadata",
            session_id="root",
            parent_session_id="root",
            thread_id="sub-g",
            source="root.jsonl",
            line=3,
            data={"agent_type": "general-purpose", "agent_name": "Wait for interface review"},
        ),
    )
    capture = _capture(
        UsageObservation(
            records=records,
            unattributed=(),
            session_graph={"root": None, "sub-c": "root", "sub-i": "root", "sub-g": "root"},
            missing_session_usage=(),
        )
    )
    metrics = agent_metrics(capture, _multi_model_table(), events, requested_model="root-model")
    assert [
        (
            part.agent_type,
            part.known_tokens.uncached_input,
            part.known_tokens.cache_write,
            part.known_tokens.cache_read,
            part.known_tokens.output,
        )
        for part in metrics.parts
    ] == [
        (None, 16, 18133, 218461, 2829),
        ("correctness", 4, 4417, 7511, 1898),
        ("interface", 4, 4636, 7546, 2056),
        ("general-purpose", 2, 17763, 0, 4),
    ]
    assert (
        metrics.known_tokens.uncached_input,
        metrics.known_tokens.cache_write,
        metrics.known_tokens.cache_read,
        metrics.known_tokens.output,
    ) == (26, 44949, 233518, 6787)
    _assert_parts_sum_to_total(metrics)


def test_nested_claude_subagent_keeps_its_parent_subagent_id():
    files = {
        "root.jsonl": [
            {
                "type": "user",
                "uuid": "u1",
                "sessionId": "root",
                "cwd": "/fixture",
                "message": {"role": "user", "content": "Go"},
            },
            {
                "type": "assistant",
                "uuid": "a1",
                "parentUuid": "u1",
                "sessionId": "root",
                "message": {
                    "id": "r-main",
                    "role": "assistant",
                    "model": "root-model",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "call-1",
                            "name": "Agent",
                            "input": {"description": "Outer"},
                        }
                    ],
                    "usage": {
                        "input_tokens": 10,
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 0,
                        "output_tokens": 5,
                    },
                },
            },
            {
                "type": "user",
                "uuid": "tr-1",
                "parentUuid": "a1",
                "sessionId": "root",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "call-1", "content": "ok"}],
                },
                "toolUseResult": {"status": "async_launched", "isAsync": True, "agentId": "sub-1"},
            },
        ],
        "subagents/sub-1.jsonl": [
            {
                "type": "assistant",
                "uuid": "sa1",
                "sessionId": "root",
                "agentId": "sub-1",
                "isSidechain": True,
                "cwd": "/fixture",
                "message": {
                    "id": "r-sub-1",
                    "role": "assistant",
                    "model": "sub-model",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "call-2",
                            "name": "Agent",
                            "input": {},
                        }
                    ],
                    "usage": {
                        "input_tokens": 8,
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 0,
                        "output_tokens": 4,
                    },
                },
            },
            {
                "type": "user",
                "uuid": "tr-2",
                "parentUuid": "sa1",
                "sessionId": "root",
                "agentId": "sub-1",
                "isSidechain": True,
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "call-2", "content": "ok"}],
                },
                "toolUseResult": {"status": "async_launched", "isAsync": True, "agentId": "sub-2"},
            },
        ],
        "subagents/sub-2.jsonl": [
            {
                "type": "assistant",
                "uuid": "sb1",
                "sessionId": "root",
                "agentId": "sub-2",
                "isSidechain": True,
                "cwd": "/fixture",
                "message": {
                    "id": "r-sub-2",
                    "role": "assistant",
                    "model": "sub-model",
                    "content": [{"type": "text", "text": "Inner"}],
                    "usage": {
                        "input_tokens": 6,
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 0,
                        "output_tokens": 3,
                    },
                },
            }
        ],
    }
    events, records, graph = _feed_claude_files(files)
    assert graph == {"root": None, "sub-1": "root", "sub-2": "sub-1"}
    stale_capture = _capture(
        UsageObservation(
            records=records,
            unattributed=(),
            session_graph={"root": None, "sub-1": "root", "sub-2": "root"},
            missing_session_usage=(),
        )
    )
    metrics = agent_metrics(
        stale_capture, _multi_model_table(), events, requested_model="root-model"
    )
    assert [(part.kind, part.agent_id, part.parent_id) for part in metrics.parts] == [
        ("main", "root", None),
        ("subagent", "sub-1", "root"),
        ("subagent", "sub-2", "sub-1"),
    ]
    _assert_parts_sum_to_total(metrics)
