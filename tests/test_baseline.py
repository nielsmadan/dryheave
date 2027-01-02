import json
from datetime import UTC, datetime, timedelta
from functools import partial

import pytest

from conftest import (
    FIRST_SHOT,
    HOST,
    SOLUTION_PATCH,
    baseline_run,
    done_check_benchmark,
    put_case,
    put_changed,
)
from dryheave.baseline import (
    Signal,
    _minutes_unknown_reason,
    baseline_budget,
    case_complexity,
    check_baseline,
    choose_tier,
    missing_credentials,
    newest_baselines,
    patch_lines,
    session_minutes,
    session_turns,
    signal,
    suggested_model,
)
from dryheave.baseline_tiers import tier_table
from dryheave.benches import create_bench, load_bench
from dryheave.cases import load_frozen_case
from dryheave.errors import InputError
from dryheave.grading import grade_run
from dryheave.journals import RunStore
from dryheave.logs.base import LogEvent
from dryheave.models import AgentKind
from dryheave.reports import report_run
from dryheave.runner import load_capture, run_bench
from dryheave.runner_models import RunBudget, RunOptions

TABLE = tier_table()
SIGNALS = ("turns", "minutes", "patch_lines", "must_criteria", "phases")
START = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def _event(index, kind="user", text="Please fix it.", timestamp=None):
    return LogEvent(
        event_id=f"e{index}", source_line=index, kind=kind, text=text, timestamp=timestamp
    )


def _stamped(*minutes):
    return [
        _event(index, timestamp=(START + timedelta(minutes=offset)).isoformat())
        for index, offset in enumerate(minutes, 1)
    ]


@pytest.mark.parametrize("name", SIGNALS)
def test_each_signal_reaches_a_tier_at_its_threshold(name):
    medium, large = getattr(TABLE.medium, name), getattr(TABLE.large, name)
    assert [signal(name, value, TABLE).tier for value in (0, medium - 1)] == ["small", "small"]
    assert [signal(name, value, TABLE).tier for value in (medium, large - 1)] == [
        "medium",
        "medium",
    ]
    assert signal(name, large, TABLE).tier == "large"


def test_the_highest_main_signal_sets_the_tier_and_secondary_signals_are_ignored():
    signals = (
        signal("turns", 2, TABLE),
        signal("minutes", TABLE.large.minutes, TABLE),
        signal("patch_lines", 1, TABLE),
        signal("must_criteria", 1, TABLE),
        signal("phases", 1, TABLE),
    )
    assert choose_tier(signals) == ("large", "the highest tier a main signal reaches (minutes)")
    one_known = (signal("turns", TABLE.medium.turns, TABLE), signal("minutes", None, TABLE))
    assert choose_tier(one_known)[0] == "medium"


def test_a_low_main_signal_beats_large_secondary_signals():
    signals = (
        signal("turns", 3, TABLE),
        signal("minutes", 10, TABLE),
        signal("patch_lines", TABLE.large.patch_lines, TABLE),
        signal("must_criteria", TABLE.large.must_criteria, TABLE),
        signal("phases", TABLE.large.phases, TABLE),
    )
    assert choose_tier(signals)[0] == "small"


@pytest.mark.parametrize(
    ("patch", "musts", "phases", "tier"),
    [
        (TABLE.large.patch_lines, TABLE.medium.must_criteria, 1, "medium"),
        (TABLE.large.patch_lines, TABLE.large.must_criteria, 1, "large"),
        (TABLE.large.patch_lines, 1, 1, "small"),
        (None, TABLE.medium.must_criteria, TABLE.medium.phases, "medium"),
    ],
)
def test_unknown_main_signals_fall_back_to_two_secondary_signals(patch, musts, phases, tier):
    signals = (
        signal("turns", None, TABLE, "no session"),
        signal("minutes", None, TABLE, "no session"),
        signal("patch_lines", patch, TABLE, "no patch"),
        signal("must_criteria", musts, TABLE),
        signal("phases", phases, TABLE),
    )
    assert choose_tier(signals) == (
        tier,
        "turns and minutes unknown; the highest tier two secondary signals reach",
    )


def test_session_minutes_cap_each_gap_at_ten_minutes():
    assert session_minutes(_stamped(0, 5, 25, 26)) == 5 + 10 + 1
    assert session_minutes(_stamped(0, 90)) == 10


def test_session_minutes_skip_unstamped_events_and_are_unknown_without_two_parseable_stamps():
    assert session_minutes([*_stamped(0), _event(9)]) is None
    assert session_minutes([_event(1, timestamp="yesterday"), *_stamped(0, 4)]) is None
    events = [_stamped(0)[0], _event(5), _event(6, timestamp="2026-12-01T09:07:00Z")]
    assert session_minutes(events) == 7


def test_minutes_reason_tells_one_unparseable_stamp_from_too_few_stamps():
    garbled = [*_stamped(0, 4), _event(9, timestamp="yesterday")]
    assert _minutes_unknown_reason(garbled) == "1 of 3 event timestamps could not be parsed"
    assert _minutes_unknown_reason(_stamped(0)) == "fewer than two event timestamps"


def test_session_turns_count_only_genuine_user_messages():
    events = [
        _event(1),
        _event(2, text="<system-reminder>injected</system-reminder>"),
        _event(3, kind="assistant", text="Done."),
        _event(4, text="Also add a test."),
    ]
    assert session_turns(events) == 2


def test_patch_lines_count_changed_lines_inside_hunks_only():
    assert patch_lines(SOLUTION_PATCH.decode()) == 2
    renamed = "diff --git a/a b/b\nsimilarity index 100%\n--- a/a\n+++ b/b\n"
    assert patch_lines(renamed) == 0


def test_patch_lines_skip_file_headers_of_plain_multi_file_patches():
    patch = (
        "--- a/one\n+++ b/one\n@@ -1,2 +1,2 @@\n keep\n-old one\n+new one\n"
        "--- a/two\n+++ b/two\n@@ -1 +1 @@\n-old two\n+new two\n"
    )
    assert patch_lines(patch) == 4


@pytest.mark.parametrize("separator", ["\x0c", "\x0b", "\x1c", "\x85", "\u2028"])
def test_patch_lines_split_only_on_newlines(separator):
    patch = f"@@ -1 +1,4 @@\r\n keep\r\n+page{separator}break\n+two\n+three\n"
    assert patch_lines(patch) == 3


def test_signal_reasons_name_the_value_and_the_threshold():
    assert Signal("turns", None, None, "no session").reason(TABLE) == "turns: unknown (no session)"
    assert signal("phases", TABLE.large.phases, TABLE).reason(TABLE) == (
        f"phases: {TABLE.large.phases} phases; large (reaches large at {TABLE.large.phases})"
    )
    assert signal("phases", 1, TABLE).reason(TABLE) == (
        f"phases: 1 phases; small (below the medium threshold {TABLE.medium.phases})"
    )


def test_case_complexity_reads_the_source_session_and_solution_patch(store, graded_benchmark):
    case_id = store.resolve(graded_benchmark.cases[0])
    measured = case_complexity(store, case_id, load_frozen_case(store, case_id), TABLE)
    values = {item.name: item.value for item in measured.signals}
    assert (values["patch_lines"], values["must_criteria"], values["phases"]) == (2, 1, 1)
    assert values["turns"] is not None
    assert measured.reasons(TABLE)[-1].startswith(f"tier {measured.tier}: ")


def test_case_complexity_without_session_or_patch_uses_secondary_signals(store, benchmark):
    case_id = store.resolve(benchmark.cases[0])
    frozen = load_frozen_case(store, case_id)
    moved = frozen.model_copy(
        update={"source": frozen.source.model_copy(update={"session": "f" * 64})}
    )
    changed = put_case(store, moved, store.read_blobs(case_id))
    measured = case_complexity(store, changed, load_frozen_case(store, changed), TABLE)
    reasons = measured.reasons(TABLE)
    assert reasons[0] == f"turns: unknown (source session {'f' * 64} is not in the store)"
    assert reasons[2] == "patch_lines: unknown (the case has no solution.patch)"
    assert measured.tier == "small"


@pytest.mark.parametrize("agent", [AgentKind.CLAUDE, AgentKind.CODEX])
@pytest.mark.parametrize("tier", ["small", "medium", "large"])
def test_the_tier_suggests_a_model_per_agent(agent, tier):
    table = TABLE.model_copy(
        update={
            "models": {
                name: {size: f"{name}-{size}" for size in ("small", "medium", "large")}
                for name in ("claude", "codex")
            }
        }
    )
    assert suggested_model(table, agent, tier) == f"{agent.value}-{tier}"


def test_agents_without_baseline_models_are_refused():
    with pytest.raises(ValueError, match="No baseline models for pi"):
        suggested_model(TABLE, AgentKind.PI, "small")


def test_missing_credentials_name_every_role_that_needs_them(tmp_path):
    empty = {"CODEX_HOME": str(tmp_path)}
    claude_only = (
        "Claude for the agent under test, the simulated user and judges: "
        "CLAUDE_CODE_OAUTH_TOKEN is not set (credential not visible to this process); launch "
        "dryheave from a shell where your Claude credential is injected"
    )
    assert missing_credentials(AgentKind.CLAUDE, {}) == (claude_only,)
    claude, codex = missing_credentials(AgentKind.CODEX, empty)
    assert claude.startswith("Claude for the simulated user and judges: ")
    assert codex == (
        "Codex for the agent under test: credential not visible to this process: Codex auth "
        f"file {tmp_path / 'auth.json'} does not exist; log in with Codex or set "
        "CODEX_AUTH_FILE to the auth.json path Codex variants should use"
    )
    (tmp_path / "auth.json").write_text("")
    visible = {"CLAUDE_CODE_OAUTH_TOKEN": "reference-only", "CODEX_HOME": str(tmp_path)}
    assert missing_credentials(AgentKind.CODEX, visible) == ()
    assert (
        missing_credentials(
            AgentKind.PI,
            {
                "CLAUDE_CODE_OAUTH_TOKEN": "reference-only",
                "PI_CODING_AGENT_DIR": str(tmp_path / "empty"),
            },
        )
        == ()
    )


def test_the_scan_finds_the_newest_passed_baseline_run_per_case(store, graded_benchmark):
    case_id = store.resolve(graded_benchmark.cases[0])
    assert newest_baselines(store, (case_id,)) == {}
    older = baseline_run(store, graded_benchmark, case_id)
    assert newest_baselines(store, (case_id,)) == {case_id: older}
    newer = baseline_run(store, graded_benchmark, case_id)
    baseline_run(store, graded_benchmark, case_id, variant="base")
    assert newest_baselines(store, (case_id, "e" * 64)) == {case_id: newer}


def test_the_scan_reads_journals_only_of_runs_whose_bench_is_a_baseline_bench(
    store, graded_benchmark
):
    case_id = store.resolve(graded_benchmark.cases[0])
    baseline = baseline_run(store, graded_benchmark, case_id)
    other = baseline_run(store, graded_benchmark, case_id, variant="base")
    (store.root / "runs" / other / "events.jsonl").write_text("not a journal\n")
    assert newest_baselines(store, (case_id,)) == {case_id: baseline}


@pytest.mark.integration
def test_a_damaged_unrelated_bench_does_not_hide_a_case_baseline(store, graded_benchmark):
    case_id = store.resolve(graded_benchmark.cases[0])
    baseline = baseline_run(store, graded_benchmark, case_id)
    other = run_bench(
        store, create_bench(store, graded_benchmark), options=FIRST_SHOT, host=HOST
    ).run_id
    bench_id = RunStore(store.root).read_metadata(other).bench_id
    (store.object_path(bench_id) / "manifest.json").write_bytes(b"{}")
    assert newest_baselines(store, (case_id,)) == {case_id: baseline}


@pytest.mark.integration
def test_budget_from_a_passed_baseline_adds_half_and_five_to_what_it_used(store, graded_run):
    capture = load_capture(store, graded_run.attempts[0].capture_id)
    derived = baseline_budget(store, graded_run.run_id, case_name="task", bench_name="models")
    replies = sum(call.role == "simulated_user" for call in capture.role_calls)
    assert (derived.turns, derived.user_replies, derived.done_checks) == (
        capture.accepted_turns,
        replies,
        0,
    )
    assert derived.budget == RunBudget(
        max_turns=-(-capture.accepted_turns * 3 // 2) + 5,
        max_user_replies=-(-replies * 3 // 2) + 5,
        max_done_checks=5,
    )


@pytest.mark.integration
def test_budget_from_refuses_a_passed_but_excluded_baseline_until_a_new_baseline_is_recorded(
    store, graded_benchmark, graded_run, monkeypatch
):
    def excluded(store, run_id, **kwargs):
        report = report_run(store, run_id, **kwargs)
        if run_id != graded_run.run_id:
            return report
        attempt = report.attempts[0].model_copy(
            update={"current_exclusions": ("contamination_suspected",)}
        )
        return report.model_copy(update={"attempts": (attempt,)})

    assert report_run(store, graded_run.run_id).attempts[0].result.outcome == "pass"
    monkeypatch.setattr("dryheave.baseline.report_run", excluded)
    names = {"case_name": "task", "bench_name": "models"}
    with pytest.raises(
        InputError,
        match=r"passed but is excluded \(contamination_suspected\).*"
        r"run `dryheave baseline task --agent AGENT` again, then recreate the bench",
    ):
        baseline_budget(store, graded_run.run_id, **names)
    case_id = store.resolve(graded_benchmark.cases[0])
    rerun = baseline_run(store, graded_benchmark, case_id)
    recorded = newest_baselines(store, (case_id,))[case_id]
    assert recorded == rerun
    assert baseline_budget(store, recorded, **names).run_id == rerun


@pytest.mark.integration
def test_budget_from_refuses_a_failed_baseline_and_names_a_stronger_baseline(
    store, graded_benchmark, tmp_path
):
    draft, _ = done_check_benchmark(store, graded_benchmark, tmp_path)
    (tmp_path / "criterion-verdicts.json").write_text(json.dumps([{"interface": "unmet"}]))
    summary = run_bench(
        store,
        create_bench(store, draft),
        options=FIRST_SHOT,
        host=HOST,
    )
    grade_run(store, summary.run_id)
    names = {"case_name": "task", "bench_name": "models"}
    with pytest.raises(
        InputError,
        match=r"did not pass \(outcome fail \(not met\)\).*stronger model: run "
        r"`dryheave baseline task --agent AGENT --model MODEL` again, then recreate the bench",
    ):
        baseline_budget(store, summary.run_id, **names)
    (tmp_path / "criterion-verdicts.json").write_text(json.dumps([{"interface": "met"}]))
    case_id = store.resolve(draft.cases[0])
    rerun = baseline_run(store, draft, case_id)
    assert newest_baselines(store, (case_id,)) == {case_id: rerun}
    assert baseline_budget(store, rerun, **names).run_id == rerun


@pytest.mark.integration
def test_budget_from_an_ungraded_baseline_says_to_grade_it_first(store, graded_benchmark):
    summary = run_bench(
        store,
        create_bench(store, graded_benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    names = {"case_name": "task", "bench_name": "models"}
    with pytest.raises(InputError, match=r"no finished grading; run `dryheave grade "):
        baseline_budget(store, summary.run_id, **names)
    grade_run(store, summary.run_id)
    assert baseline_budget(store, summary.run_id, **names).run_id == summary.run_id


def _recorded(store, case_id):
    return newest_baselines(store, (case_id,))[case_id]


@pytest.mark.integration
def test_a_bench_baseline_must_be_a_passed_baseline_of_the_current_case_matching_the_bench(
    store, graded_benchmark
):
    case_id = store.resolve(graded_benchmark.cases[0])
    run_id = baseline_run(store, graded_benchmark, case_id)
    bench_id = create_bench(store, graded_benchmark)
    bench = load_bench(store, bench_id)
    check = partial(check_baseline, store, case_name="task", bench_name="models")
    check(run_id, bench, case_id, follow_ups=False)
    with pytest.raises(InputError, match="different follow-up setting than this bench"):
        check(run_id, bench, case_id, follow_ups=True)
    newer = put_changed(
        store, case_id, lambda case: case.model_copy(update={"title": "Greeting, again"})
    )
    with pytest.raises(
        InputError,
        match=r"^the baseline is for an older version of task; run "
        r"`dryheave baseline task --agent AGENT` again, then recreate the bench with "
        r"`dryheave bench create models \.\.\. --replace` "
        r"\(same cases and variants\) so benches/models\.json records the new baseline run$",
    ):
        check(run_id, bench, newer, follow_ups=False)
    plain = run_bench(store, bench_id, options=FIRST_SHOT, host=HOST).run_id
    with pytest.raises(
        InputError,
        match=r"is not a baseline run; run `dryheave baseline task --agent AGENT` again, then "
        r"recreate the bench",
    ):
        check(plain, bench, case_id, follow_ups=False)
    with pytest.raises(
        InputError,
        match=r"is not in the store; run `dryheave baseline task --agent AGENT` again, then "
        r"recreate the bench .*, or set its baseline to \"skipped\" in benches/models\.json\.$",
    ):
        check("e" * 32, bench, case_id, follow_ups=False)


@pytest.mark.integration
@pytest.mark.parametrize("refused", ["older_case", "plain_run", "missing_run"])
def test_rerunning_the_baseline_and_recreating_the_bench_clears_a_refused_baseline(
    store, graded_benchmark, refused
):
    case_id = store.resolve(graded_benchmark.cases[0])
    bench_id = create_bench(store, graded_benchmark)
    bench = load_bench(store, bench_id)
    check = partial(check_baseline, store, case_name="task", bench_name="models")
    if refused == "older_case":
        old = baseline_run(store, graded_benchmark, case_id)
        case_id = put_changed(
            store, case_id, lambda case: case.model_copy(update={"title": "Greeting, again"})
        )
        refused_run = old
    elif refused == "plain_run":
        refused_run = run_bench(store, bench_id, options=FIRST_SHOT, host=HOST).run_id
    else:
        refused_run = "e" * 32
    with pytest.raises(InputError, match="then recreate the bench"):
        check(refused_run, bench, case_id, follow_ups=False)
    rerun = baseline_run(store, graded_benchmark.model_copy(update={"cases": (case_id,)}), case_id)
    assert _recorded(store, case_id) == rerun
    check(rerun, bench, case_id, follow_ups=False)


@pytest.mark.integration
def test_grading_an_ungraded_baseline_clears_its_refusal(store, graded_benchmark):
    from dryheave.bench_models import VariantSpec

    case_id = store.resolve(graded_benchmark.cases[0])
    bench = load_bench(store, create_bench(store, graded_benchmark))
    shaped = graded_benchmark.model_copy(
        update={
            "variants": (
                VariantSpec(name="baseline", profile=graded_benchmark.variants[0].profile),
            )
        }
    )
    ungraded = run_bench(
        store,
        create_bench(store, shaped),
        options=FIRST_SHOT.model_copy(update={"baseline_of": case_id}),
        host=HOST,
    ).run_id
    check = partial(check_baseline, store, case_name="task", bench_name="models")
    with pytest.raises(
        InputError,
        match=r"did not pass or is not graded; grade it with `dryheave grade \w+`, or run "
        r"`dryheave baseline task --agent AGENT` again, then recreate the bench with",
    ):
        check(ungraded, bench, case_id, follow_ups=False)
    grade_run(store, ungraded)
    check(ungraded, bench, case_id, follow_ups=False)


@pytest.mark.integration
def test_a_baseline_with_the_benchs_simulated_user_and_follow_ups_clears_a_difference(
    store, graded_benchmark
):
    case_id = store.resolve(graded_benchmark.cases[0])
    run_id = baseline_run(store, graded_benchmark, case_id)
    other_user = graded_benchmark.simulated_user.model_copy(
        update={"script": graded_benchmark.simulated_user.script[:1]}
    )
    other_spec = graded_benchmark.model_copy(update={"simulated_user": other_user})
    other = load_bench(store, create_bench(store, other_spec))
    check = partial(check_baseline, store, case_name="task", bench_name="models")
    with pytest.raises(
        InputError,
        match=r"different simulated user than this bench, so it cannot serve as its baseline\. "
        r"Give the baseline the bench's simulated user and done-check judge: run "
        r"`dryheave baseline task --agent AGENT --simulated-user MODEL --judge MODEL` again, "
        r"then recreate the bench",
    ):
        check(run_id, other, case_id, follow_ups=False)
    rerun = baseline_run(store, other_spec, case_id)
    assert _recorded(store, case_id) == rerun
    check(rerun, other, case_id, follow_ups=False)
    with pytest.raises(InputError, match="different follow-up setting than this bench"):
        check(rerun, other, case_id, follow_ups=True)
    followed = baseline_run(
        store, other_spec, case_id, options=RunOptions(mode="offline-fixture", follow_ups=True)
    )
    assert _recorded(store, case_id) == followed
    check(followed, other, case_id, follow_ups=True)


@pytest.mark.integration
def test_budget_from_refuses_a_baseline_with_more_than_one_attempt(store, graded_benchmark):
    summary = run_bench(
        store,
        create_bench(store, graded_benchmark.model_copy(update={"repetitions": 2})),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    names = {"case_name": "task", "bench_name": "models"}
    with pytest.raises(
        InputError,
        match=r"exactly one attempt; run .* has 2; run `dryheave baseline task --agent AGENT` "
        r"again, then recreate the bench",
    ):
        baseline_budget(store, summary.run_id, **names)
    case_id = store.resolve(graded_benchmark.cases[0])
    rerun = baseline_run(store, graded_benchmark, case_id)
    assert newest_baselines(store, (case_id,)) == {case_id: rerun}
    assert baseline_budget(store, rerun, **names).run_id == rerun
