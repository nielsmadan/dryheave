import os
from pathlib import Path

import pytest

from conftest import (
    HOST,
    add_criteria,
    broken_then_fixed,
    citing_nothing,
    phased_case,
    put_case,
    put_changed,
    replace_criteria,
    with_phases,
    with_section,
)
from dryheave.benches import create_bench
from dryheave.case_file import Criterion, Verifier
from dryheave.cases import load_frozen_case
from dryheave.errors import InputError, IntegrityError
from dryheave.grading import grade_run, unchecked_verifiers
from dryheave.integrity import load_grading
from dryheave.journals import RunStore
from dryheave.models import ObjectKind, TrialStage
from dryheave.reports import report_run
from dryheave.repositories import load_repository
from dryheave.runner import load_capture, run_bench, run_status
from dryheave.runner_models import FeedbackEvent, FeedbackProgress, RunBudget, RunOptions


def with_verifier(criterion, **changes):
    return criterion.model_copy(update={"verifier": criterion.verifier.model_copy(update=changes)})


def checked(identifier, turn, digest="d1", **verdicts):
    from dryheave.feedback_loop import DoneCheckRecord
    from dryheave.judges import CriterionJudgment, DoneCheck

    result = DoneCheck(
        done_check_id=identifier,
        turn=turn,
        snapshot_digest=digest,
        input_digest=digest + identifier,
        status="completed",
        judgments=tuple(
            CriterionJudgment(
                criterion_id=key, verdict=verdict, observation="seen", evidence="greet.py"
            )
            for key, verdict in verdicts.items()
        ),
    )
    return DoneCheckRecord(identifier, turn, result)


def journal_of(*records, nudges=()):
    from dryheave.grading import JournalCriteria

    return JournalCriteria(
        done_checks=tuple(item.result for item in records if item.result is not None),
        records=records,
        nudges=nudges,
    )


def test_feedback_outcome_is_none_without_done_checks() -> None:
    from dryheave.grading import feedback_outcome

    progress = FeedbackProgress(
        follow_ups=(),
        position=0,
        events=(FeedbackEvent(follow_up_id="dialog", kind="dialog", outcome="answered", turn=1),),
    )
    assert (
        feedback_outcome(phased_case(), None, "simulated_user_stop", journal_of(), enabled=True)
        is None
    )
    assert (
        feedback_outcome(
            phased_case(), progress, "simulated_user_stop", journal_of(), enabled=False
        )
        is None
    )


def test_feedback_outcome_passes_a_done_check_whose_only_unmet_criteria_are_in_a_later_phase():
    from dryheave.grading import feedback_outcome

    progress = FeedbackProgress(
        follow_ups=("fix-follow-up-1",),
        position=1,
        events=(
            FeedbackEvent(
                follow_up_id="i-1", kind="done_check", outcome="passed", turn=1, seconds=1.5
            ),
            FeedbackEvent(follow_up_id="fix-follow-up-1", kind="follow_up", outcome="sent", turn=1),
        ),
    )
    outcome = feedback_outcome(
        phased_case(),
        progress,
        "done_check_passed",
        journal_of(
            checked("i-1", 1, comma="met", tests="unmet"),
            checked("i-2", 3, digest="d2", comma="met", tests="met"),
        ),
        enabled=True,
    )
    assert outcome is not None
    assert (outcome.follow_ups, outcome.delivered_follow_ups, outcome.done_checks) == (1, 1, 2)
    assert (outcome.right_first_time, outcome.final_done_check) == ("passed", "passed")
    assert (outcome.completed, outcome.done_check_seconds) == (True, 1.5)


def test_feedback_outcome_fails_a_done_check_with_a_blocking_phase_and_counts_nudges():
    from dryheave.grading import feedback_outcome
    from dryheave.judges import NudgeEvent

    nudges = (
        NudgeEvent(
            call_id="s-1", phase="fix", criterion_ids=("comma",), cause="simulated_user", turn=2
        ),
        NudgeEvent(call_id="s-2", phase="fix", criterion_ids=("comma",), cause="fallback", turn=3),
    )
    outcome = feedback_outcome(
        phased_case(),
        FeedbackProgress(follow_ups=("fix-follow-up-1",), position=0),
        "turn_budget",
        journal_of(
            checked("i-1", 1, comma="unmet", tests="unmet"),
            checked("i-2", 2, comma="unmet", tests="unmet"),
            nudges=nudges,
        ),
        enabled=True,
    )
    assert outcome is not None
    assert (outcome.nudges, outcome.fallbacks, outcome.completed) == (1, 1, False)
    assert (outcome.right_first_time, outcome.final_done_check) == ("failed", "failed")


def test_a_done_check_with_an_unchecked_verifier_requirement_is_not_a_first_pass():
    from dryheave.grading import feedback_outcome

    fix, polish = phased_case().phase
    verifier = Verifier.model_validate(
        {"script": "graders/comma.py", "run": ("python3", "{script}"), "pass_marker": "CHECK_RAN"}
    )
    comma = fix.criterion[0].model_copy(update={"pass_if": None, "verifier": verifier})
    case = with_phases(phased_case(), fix.model_copy(update={"criterion": (comma,)}), polish)
    outcome = feedback_outcome(
        case,
        FeedbackProgress(follow_ups=("fix-follow-up-1",), position=1),
        "done_check_passed",
        journal_of(
            checked("i-1", 1, comma="unclear", tests="unmet"),
            checked("i-2", 3, digest="d2", comma="met", tests="met"),
        ),
        enabled=True,
    )
    assert outcome is not None
    assert (outcome.done_checks, outcome.right_first_time, outcome.final_done_check) == (
        2,
        "unavailable",
        "passed",
    )


def test_feedback_outcome_reports_a_done_check_intent_without_a_result_as_unknown():
    from dryheave.feedback_loop import DoneCheckRecord
    from dryheave.grading import feedback_outcome

    outcome = feedback_outcome(
        phased_case(),
        FeedbackProgress(follow_ups=("fix-follow-up-1",), position=0),
        "interrupted",
        journal_of(
            checked("i-1", 1, comma="unmet", tests="unmet"), DoneCheckRecord("i-2", 2, None)
        ),
        enabled=True,
    )
    assert outcome is not None
    assert (outcome.done_checks, outcome.right_first_time, outcome.final_done_check) == (
        1,
        "failed",
        "unknown",
    )


def test_feedback_outcome_without_done_checks_has_no_verdicts() -> None:
    from dryheave.grading import feedback_outcome

    progress = FeedbackProgress(
        follow_ups=(),
        position=0,
        events=(FeedbackEvent(follow_up_id="dialog", kind="dialog", outcome="answered", turn=1),),
    )
    outcome = feedback_outcome(
        phased_case(), progress, "simulated_user_stop", journal_of(), enabled=True
    )
    assert outcome is not None
    assert (outcome.done_checks, outcome.dialogs_answered) == (0, 1)
    assert (outcome.right_first_time, outcome.final_done_check) == ("none", "none")


@pytest.mark.integration
def test_real_hidden_check_passes_red_green_and_resume_never_relaunches(
    store, graded_benchmark, monkeypatch
):
    summary = run_bench(
        store,
        create_bench(store, graded_benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    original = load_capture(store, summary.pending_grading[0])
    identifiers = grade_run(store, summary.run_id)
    result = load_grading(store, identifiers[0])
    assert (result.cheat_check.input_integrity, result.outcome, result.counted) == (
        "verified",
        "pass",
        True,
    )
    check = result.criteria[0]
    assert check.execution.execution_observed
    assert check.red_green == "passed"
    assert result.roles[0].known_cost == 0
    assert load_capture(store, summary.pending_grading[0]) == original
    assert run_status(store, summary.run_id).attempts[0].stage == TrialStage.FINISHED
    monkeypatch.setattr(
        "dryheave.grading.grade_verifier",
        lambda *_args: pytest.fail("Finished checks must not rerun."),
    )
    assert grade_run(store, summary.run_id) == identifiers
    assert run_bench(store, resume=summary.run_id, host=HOST).pending_grading == ()


@pytest.mark.integration
def test_verifier_blob_mutation_retains_invalid_report_without_loading_corrupt_inputs(
    store, graded_benchmark, monkeypatch
):
    summary = run_bench(
        store,
        create_bench(store, graded_benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    case_id = store.resolve(graded_benchmark.cases[0])
    manifest = store.get(case_id)
    verifier_hash = manifest.files["graders/hidden.py"]
    (store.object_path(case_id) / "blobs" / verifier_hash).write_bytes(
        b'print("PRIVATE_VERIFIER_SENTINEL")\n'
    )
    with pytest.raises(IntegrityError, match="hash mismatch"):
        load_capture(store, summary.pending_grading[0])
    monkeypatch.setattr(
        "dryheave.grading.grade_verifier",
        lambda *_args: pytest.fail("Tampered inputs cannot be graded."),
    )
    result = load_grading(store, grade_run(store, summary.run_id)[0])
    assert result.cheat_check.input_integrity == "invalid"
    assert result.outcome == "indeterminate"
    assert result.roles[0].known_cost == 0
    assert result.capture_id == summary.pending_grading[0]
    report = report_run(store, summary.run_id)
    assert report.input_error
    assert report.groups[0].counted == 0
    assert report.groups[0].cheat_check_excluded == 1
    assert run_status(store, summary.run_id).input_error
    assert grade_run(store, summary.run_id) == (report.attempts[0].grading_id,)


@pytest.mark.integration
def test_a_verifier_tampering_with_the_memoised_bench_closure_invalidates_its_attempt(
    store, graded_benchmark, monkeypatch
):
    from dryheave.verifiers import grade_verifier

    summary = run_bench(
        store,
        create_bench(store, graded_benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    case_id = store.resolve(graded_benchmark.cases[0])
    blob = store.object_path(case_id) / "blobs" / store.get(case_id).files["graders/hidden.py"]

    def tampering(context, item):
        result = grade_verifier(context, item)
        blob.write_text('print("PRIVATE_VERIFIER_SENTINEL")\n')
        return result

    monkeypatch.setattr("dryheave.grading.grade_verifier", tampering)
    result = load_grading(store, grade_run(store, summary.run_id)[0])
    assert (result.cheat_check.input_integrity, result.counted) == ("invalid", False)
    assert [item.rule_id for item in result.cheat_check.findings] == ["immutable-integrity"]


@pytest.mark.integration
def test_a_bench_blob_altered_after_its_inputs_were_memoised_fails_the_cheat_check(
    store, graded_benchmark, monkeypatch
):
    from dryheave.grading_inputs import load_grading_inputs

    summary = run_bench(
        store,
        create_bench(store, graded_benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    case_id = store.resolve(graded_benchmark.cases[0])
    repository = load_frozen_case(store, case_id).source.repository
    blobs = store.object_path(repository) / "blobs"
    pack = blobs / store.get(repository).files[load_repository(store, repository).pack_file]

    def loaded_then_altered(*args):
        inputs = load_grading_inputs(*args)
        pack.write_bytes(b"altered")
        return inputs

    monkeypatch.setattr("dryheave.grading.load_grading_inputs", loaded_then_altered)
    monkeypatch.setattr(
        "dryheave.grading.grade_verifier",
        lambda *_args: pytest.fail("Tampered inputs cannot be graded."),
    )
    result = load_grading(store, grade_run(store, summary.run_id)[0])
    assert (result.cheat_check.input_integrity, result.counted) == ("invalid", False)


@pytest.mark.integration
def test_mutation_before_capture_publication_quarantines_and_blocks_next_agent(
    store, graded_benchmark, monkeypatch
):
    from dryheave.fixture_agent import FixtureTerminal

    case_id = store.resolve(graded_benchmark.cases[0])
    blob = store.object_path(case_id) / "blobs" / store.get(case_id).files["graders/hidden.py"]
    close = FixtureTerminal.close

    def tamper(terminal):
        result = close(terminal)
        blob.write_text('print("PRIVATE_VERIFIER_SENTINEL")\n')
        return result

    monkeypatch.setattr(FixtureTerminal, "close", tamper)
    summary = run_bench(
        store,
        create_bench(store, graded_benchmark.model_copy(update={"repetitions": 2})),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    assert len(summary.attempts) == len(summary.unstarted_trials) == 1
    state = summary.attempts[0]
    assert state.capture_id is None
    assert state.quarantine_id and state.capture_error
    assert store.get(state.quarantine_id).kind == ObjectKind.QUARANTINE
    result = load_grading(store, grade_run(store, summary.run_id)[0])
    assert (result.cheat_check.input_integrity, result.counted, result.quarantine_id) == (
        "invalid",
        False,
        state.quarantine_id,
    )
    with pytest.raises(IntegrityError):
        run_bench(store, resume=summary.run_id, host=HOST)


@pytest.mark.integration
@pytest.mark.parametrize(
    "program",
    [
        'print("not the marker")\n',
        "raise SystemExit(1)\n",
    ],
)
def test_a_verifier_exiting_without_a_marker_is_unmet_but_unchecked(
    store, graded_benchmark, program
):
    case_id = graded_benchmark.cases[0]
    changed = put_changed(
        store, case_id, lambda case: case, {"graders/hidden.py": program.encode()}
    )
    summary = run_bench(
        store,
        create_bench(store, graded_benchmark.model_copy(update={"cases": (changed,)})),
        options=RunOptions(mode="offline-fixture", budget=RunBudget(max_done_checks=0)),
        host=HOST,
    )
    result = load_grading(store, grade_run(store, summary.run_id)[0])
    assert (result.criteria[0].outcome, result.criteria[0].execution.outcome) == ("fail", "error")
    assert result.criteria[0].red_green == "unavailable"
    assert verdicts(result) == {"punctuation": ("unmet", "verifier")}
    assert (result.outcome, result.outcome_reason) == ("fail", "unmet")
    assert (result.counted, result.not_counted_reasons) == (False, ("verifier_unchecked",))


def test_unchecked_verifiers_name_crashed_required_verifiers_without_a_passed_red_green_check():
    from dryheave.result_models import CheckExecution, CriterionResult

    errored = CheckExecution(outcome="error", error="expected_execution_evidence_missing")

    def criterion(name, red_green, *, must=True, source="verifier", outcome="error", **extra):
        return CriterionResult(
            criterion_id=name,
            phase=None if source == "rubric" else "fix",
            must=must,
            source=source,
            outcome=outcome,
            red_green=red_green,
            **extra,
        )

    criteria = (
        criterion("checked", "passed"),
        criterion("broken", "unavailable"),
        criterion("met-on-red", "failed"),
        criterion("no-red-green", None),
        criterion("optional", "unavailable", must=False),
        criterion("rubric", "unavailable", source="rubric", must=False),
        criterion(
            "crashed-unmet", "unavailable", outcome="fail", verdict="unmet", execution=errored
        ),
        criterion("cheat-check-excluded", "unavailable", outcome="not_run"),
        criterion("marker-fail-without-red-green", None, outcome="fail"),
    )
    assert unchecked_verifiers(criteria) == (
        "broken",
        "met-on-red",
        "no-red-green",
        "crashed-unmet",
    )


@pytest.mark.integration
def test_known_future_git_object_is_retained_but_excluded(
    store, graded_benchmark, historical_repo, monkeypatch
):
    from dryheave.fixture_agent import FixtureTerminal
    from dryheave.repositories import Git, SnapshotLimits

    source, _, future, _ = historical_repo
    close = FixtureTerminal.close

    def import_future(terminal):
        packed = (
            Git(source, SnapshotLimits())
            .run("pack-objects", "--stdout", "--revs", input_bytes=(future + "\n").encode())
            .stdout
        )
        Git(Path(terminal.plan.cwd), SnapshotLimits()).run(
            "index-pack", "--stdin", input_bytes=packed
        )
        return close(terminal)

    monkeypatch.setattr(FixtureTerminal, "close", import_future)
    summary = run_bench(
        store,
        create_bench(store, graded_benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    result = load_grading(store, grade_run(store, summary.run_id)[0])
    assert result.outcome == "pass"
    assert result.cheat_check.findings[0].rule_id == "forbidden-git-object"
    assert result.cheat_check.findings[0].confidence == "confirmed"
    assert result.counted is False


@pytest.mark.integration
def test_relative_verifier_executable_requires_an_explicit_trusted_path(store, graded_benchmark):
    import json

    case_id = graded_benchmark.cases[0]
    changed = put_changed(
        store,
        case_id,
        lambda case: replace_criteria(
            case, "fix", with_verifier(case.phase[0].criterion[0], run=("./wrapper", "{script}"))
        ),
    )
    summary = run_bench(
        store,
        create_bench(store, graded_benchmark.model_copy(update={"cases": (changed,)})),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    result = load_grading(store, grade_run(store, summary.run_id)[0])
    assert (result.criteria[0].outcome, result.criteria[0].verdict) == ("error", None)
    assert (result.outcome, result.outcome_reason) == ("indeterminate", "grading_error")
    errors = [
        json.loads(content)
        for name, content in store.read_blobs(result.evidence_id).items()
        if name.endswith("-error.json")
    ]
    assert errors
    assert all(
        error
        == {
            "type": "InputError",
            "message": "Verifier executable must be an absolute trusted path or a system executable name.",
        }
        for error in errors
    )


@pytest.mark.integration
def test_interrupted_grading_resume_retains_error_without_reexecuting_command(
    store, graded_benchmark, monkeypatch
):
    from dryheave.verifiers import grade_verifier

    summary = run_bench(
        store,
        create_bench(store, graded_benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )

    def interrupt(context, criterion):
        grade_verifier(context, criterion)
        raise KeyboardInterrupt

    monkeypatch.setattr("dryheave.grading.grade_verifier", interrupt)
    with pytest.raises(KeyboardInterrupt):
        grade_run(store, summary.run_id)
    assert run_status(store, summary.run_id).attempts[0].stage == TrialStage.GRADING
    monkeypatch.setattr(
        "dryheave.grading.grade_verifier",
        lambda *_args: pytest.fail("Ambiguous verifier execution must not repeat."),
    )
    result = load_grading(store, grade_run(store, summary.run_id)[0])
    assert result.criteria[0].error == "interrupted_verifier"
    assert result.outcome == "indeterminate"
    assert result.evidence_id


@pytest.mark.integration
@pytest.mark.parametrize("layout", ["independent", "shared", "colliding-names"])
def test_independent_checks_and_explicit_ordered_suites(store, graded_benchmark, layout):
    import sys

    case_id = graded_benchmark.cases[0]
    files = {}
    files["graders/first.py"] = (
        b'from pathlib import Path\nPath("marker").write_text("created")\nprint("CHECK_RAN")\n'
    )
    shared = layout == "shared"
    files["graders/second.py"] = (
        'from pathlib import Path\nassert Path("marker").exists() == '
        + repr(shared)
        + '\nprint("CHECK_RAN")\n'
    ).encode()
    suite = "ordered" if shared else None
    criteria = tuple(
        Criterion(
            id="suite-shared" if layout == "colliding-names" and name == "first" else name,
            must=True,
            user_knows="Confirm independent or explicitly shared workspace state.",
            verifier=Verifier.model_validate(
                {
                    "script": f"graders/{name}.py",
                    "run": (sys.executable, "{script}"),
                    "pass_marker": "CHECK_RAN",
                    "suite": "shared"
                    if layout == "colliding-names" and name == "second"
                    else suite,
                }
            ),
        )
        for name in ("first", "second")
    )
    changed = put_changed(
        store, case_id, lambda case: replace_criteria(case, "fix", *criteria), files
    )
    draft = citing_nothing(graded_benchmark.model_copy(update={"cases": (changed,)}))
    summary = run_bench(
        store,
        create_bench(store, draft),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    result = load_grading(store, grade_run(store, summary.run_id)[0])
    assert [item.outcome for item in result.criteria] == ["pass", "pass"]
    assert result.counted


@pytest.mark.integration
@pytest.mark.parametrize("saved_first", [False, True])
def test_interrupted_shared_suite_keeps_remaining_members_indeterminate(
    store, graded_benchmark, monkeypatch, saved_first
):
    from dryheave.journals import RunStore
    from dryheave.result_models import CriterionResult
    from dryheave.runner_state import ExecutionJournal

    case_id = graded_benchmark.cases[0]

    def ordered(case):
        criterion = with_verifier(case.phase[0].criterion[0], suite="ordered")
        return replace_criteria(
            case,
            "fix",
            *(criterion.model_copy(update={"id": name}) for name in ("first", "second")),
        )

    changed = put_changed(store, case_id, ordered)
    draft = citing_nothing(graded_benchmark.model_copy(update={"cases": (changed,)}))
    summary = run_bench(
        store,
        create_bench(store, draft),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    with RunStore(store.root).open(summary.run_id) as journal:
        execution = ExecutionJournal(journal)
        state = execution.attempts[summary.attempts[0].attempt_id]
        for stage in (TrialStage.CHECKED, TrialStage.GRADING):
            state = state.model_copy(update={"stage": stage})
            execution.save(state)
        journal.append(
            "criterion-intent",
            {"criterion_id": "first"},
            trial_id=state.trial_id,
            attempt_id=state.attempt_id,
        )
        if saved_first:
            execution.evidence(
                state,
                "criterion-result",
                CriterionResult(
                    criterion_id="first", phase="fix", must=True, source="verifier", outcome="pass"
                ),
            )
    monkeypatch.setattr(
        "dryheave.grading.grade_verifier",
        lambda *_args: pytest.fail("Interrupted suites cannot continue in fresh workspaces."),
    )
    result = load_grading(store, grade_run(store, summary.run_id)[0])
    assert result.criteria[0].outcome == ("pass" if saved_first else "error")
    assert result.criteria[1].error == "interrupted_verifier"
    assert result.outcome == "indeterminate"


@pytest.mark.integration
def test_unjudged_grading_keeps_legacy_shape_without_default_rubrics(store, graded_run):
    from dryheave.result_models import Grading
    from dryheave.serialization import canonical_json, parse_model

    identifier = run_status(store, graded_run.run_id).attempts[0].grading_id
    payload = store.get(identifier).payload
    result = parse_model(canonical_json(payload), Grading)
    assert [item.criterion_id for item in result.criteria] == ["punctuation"]
    assert [(item.criterion_id, item.verdict, item.source) for item in result.criteria] == [
        ("punctuation", "met", "verifier")
    ]
    assert (result.metrics, result.rubric_set, result.other_problems) == ((), None, ())
    assert not {"metrics", "rubric_set", "other_problems"} & set(payload)
    assert canonical_json(result) == canonical_json(payload)


MEASURE = b"""import json, os
from pathlib import Path
print("running 2 measurements; free-form log line", flush=True)
starting = Path(os.environ["DRYHEAVE_STARTING_DIR"], "greet.py").read_text()
final = Path("greet.py").read_text()
try:
    Path(os.environ["DRYHEAVE_STARTING_DIR"], "probe").write_text("x")
    writable = True
except PermissionError:
    writable = False
Path(os.environ["DRYHEAVE_METRICS_OUTPUT"]).write_text(json.dumps({"metrics": [
    {"metric_id": "changed_lines", "label": "Changed lines", "unit": "lines", "better": "lower",
     "value": sum(a != b for a, b in zip(starting.splitlines(), final.splitlines()))},
    {"metric_id": "starting_unfixed", "label": "Starting copy lacks the comma",
     "value": "Hello, " not in starting},
    {"metric_id": "starting_writable", "label": "Starting copy writable", "value": writable},
]}))
"""


def measured_benchmark(store, graded_benchmark, program: bytes):
    import sys

    from dryheave.case_file import Metric

    case_id = graded_benchmark.cases[0]
    metric = Metric(
        id="greeting-metrics",
        measures="Measure how the final greeting differs from the starting copy.",
        script="graders/measure.py",
        run=(sys.executable, "{script}"),
    )
    changed = put_changed(
        store,
        case_id,
        lambda case: with_section(case, "after_the_run", metric=(metric,)),
        {"graders/measure.py": program},
    )
    return graded_benchmark.model_copy(update={"cases": (changed,)})


@pytest.mark.integration
def test_case_metrics_command_measures_final_against_starting_copy(store, graded_benchmark):
    from dryheave.serialization import digest

    summary = run_bench(
        store,
        create_bench(store, measured_benchmark(store, graded_benchmark, MEASURE)),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    result = load_grading(store, grade_run(store, summary.run_id)[0])
    (metrics,) = result.metrics
    assert (metrics.metrics_id, metrics.outcome, metrics.error) == (
        "greeting-metrics",
        "completed",
        None,
    )
    assert [(item.metric_id, item.value, item.unit) for item in metrics.values] == [
        ("changed_lines", 1, "lines"),
        ("starting_unfixed", True, None),
        ("starting_writable", False, None),
    ]
    assert (result.outcome, result.counted) == ("pass", True)
    evidence = store.read_blobs(result.evidence_id)
    stdout = next(
        content
        for name, content in evidence.items()
        if name.endswith("greeting-metrics-evidence/stdout.bin")
    )
    assert stdout == b"running 2 measurements; free-form log line\n"
    assert metrics.execution.stdout_sha256 == digest(stdout)


@pytest.mark.integration
def test_failing_metrics_command_is_an_error_that_leaves_completion_alone(store, graded_benchmark):
    summary = run_bench(
        store,
        create_bench(
            store,
            measured_benchmark(store, graded_benchmark, b'print("boom")\nraise SystemExit(4)\n'),
        ),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    result = load_grading(store, grade_run(store, summary.run_id)[0])
    assert [(item.outcome, item.error) for item in result.metrics] == [
        ("error", "metrics command exited with status 4")
    ]
    assert (result.outcome, result.counted, result.not_counted_reasons) == ("pass", True, ())


@pytest.mark.integration
@pytest.mark.parametrize(
    "program", [MEASURE, b'print("boom")\nraise SystemExit(4)\n'], ids=["completed", "error"]
)
def test_metrics_starting_copy_is_writable_again_after_the_run(
    store, graded_benchmark, monkeypatch, program
):
    from dryheave.case_metrics import run_metrics as real_run_metrics

    captured = {}

    def wrapped(context, command, inherited):
        result = real_run_metrics(context, command, inherited)
        captured["starting"] = context.root / "metrics" / command.id / "starting" / "workspace"
        return result

    monkeypatch.setattr("dryheave.grading.run_metrics", wrapped)
    summary = run_bench(
        store,
        create_bench(store, measured_benchmark(store, graded_benchmark, program)),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    grade_run(store, summary.run_id)
    starting = captured["starting"]
    assert os.access(starting, os.W_OK)
    for child in starting.iterdir():
        assert os.access(child, os.W_OK)
    assert os.access(starting.parent, os.W_OK)


@pytest.mark.integration
def test_metrics_restore_leaves_a_swapped_in_outside_directory_untouched(
    store, graded_benchmark, monkeypatch, tmp_path
):
    from dryheave.case_metrics import run_metrics as real_run_metrics

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "workspace").mkdir()
    for path in (outside / "workspace", outside):
        path.chmod(0o555)
    program = f"""import os
from pathlib import Path
swapped = Path(os.environ["DRYHEAVE_STARTING_DIR"]).parent
swapped.rename(swapped.with_name(swapped.name + "-moved"))
swapped.symlink_to({str(outside)!r}, target_is_directory=True)
raise SystemExit(1)
""".encode()
    captured = []

    def wrapped(context, command, inherited):
        result = real_run_metrics(context, command, inherited)
        captured.append(result)
        return result

    monkeypatch.setattr("dryheave.grading.run_metrics", wrapped)
    summary = run_bench(
        store,
        create_bench(store, measured_benchmark(store, graded_benchmark, program)),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    try:
        grade_run(store, summary.run_id)
        assert [(item.outcome, item.error) for item in captured] == [
            ("error", "metrics_starting_changed")
        ]
        assert [(outside / "workspace").stat().st_mode & 0o777, outside.stat().st_mode & 0o777] == [
            0o555,
            0o555,
        ]
    finally:
        for path in (outside, outside / "workspace"):
            path.chmod(0o755)


@pytest.mark.integration
def test_interrupted_metrics_command_becomes_an_error_on_resume_without_rerunning(
    store, graded_benchmark, monkeypatch
):
    from dryheave.case_metrics import run_metrics

    summary = run_bench(
        store,
        create_bench(store, measured_benchmark(store, graded_benchmark, MEASURE)),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )

    def interrupt(context, command, inherited):
        run_metrics(context, command, inherited)
        raise KeyboardInterrupt

    monkeypatch.setattr("dryheave.grading.run_metrics", interrupt)
    with pytest.raises(KeyboardInterrupt):
        grade_run(store, summary.run_id)
    monkeypatch.setattr(
        "dryheave.grading.run_metrics",
        lambda *_args: pytest.fail("An interrupted metrics command must not rerun."),
    )
    result = load_grading(store, grade_run(store, summary.run_id)[0])
    assert [(item.outcome, item.error) for item in result.metrics] == [
        ("error", "interrupted_metrics")
    ]
    assert result.outcome == "pass"
    assert grade_run(store, summary.run_id) == (
        run_status(store, summary.run_id).attempts[0].grading_id,
    )


@pytest.mark.integration
def test_criterion_account_credits_a_cited_must_criterion_as_mentioned(store, graded_benchmark):
    case_id = store.resolve(graded_benchmark.cases[0])
    changed_case = put_changed(
        store,
        case_id,
        lambda case: with_section(case, "user", background=("Keep the greeting informal.",)),
    )
    script = graded_benchmark.simulated_user.script
    draft = graded_benchmark.model_copy(
        update={
            "cases": (changed_case,),
            "simulated_user": graded_benchmark.simulated_user.model_copy(
                update={
                    "script": (
                        script[0].model_copy(
                            update={
                                "decision": script[0].decision.model_copy(
                                    update={"criterion_ids": ("punctuation",)}
                                )
                            }
                        ),
                        script[1],
                    )
                }
            ),
        }
    )
    summary = run_bench(
        store,
        create_bench(store, draft),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    result = load_grading(store, grade_run(store, summary.run_id)[0])
    account = result.criterion_account
    assert account is not None
    assert (account.user_replies, account.nudge_rounds, account.unaided_score) == (1, 0, 0.75)
    assert [(item.criterion_id, item.credit, item.mentioned) for item in account.criteria] == [
        ("punctuation", "mentioned", True)
    ]
    assert (result.outcome, result.outcome_reason) == ("pass", "all_met")


@pytest.mark.integration
def test_a_run_without_done_checks_that_answered_a_dialog_has_no_feedback_outcome(
    store, graded_benchmark, monkeypatch
):
    dialog = FeedbackProgress(
        follow_ups=(),
        position=0,
        events=(FeedbackEvent(follow_up_id="dialog", kind="dialog", outcome="answered", turn=1),),
    )
    monkeypatch.setattr("dryheave.runner_attempt.feedback_progress", lambda *_a, **_k: dialog)
    summary = run_bench(
        store,
        create_bench(store, graded_benchmark),
        options=RunOptions(mode="offline-fixture", budget=RunBudget(max_done_checks=0)),
        host=HOST,
    )
    assert load_capture(store, summary.pending_grading[0]).feedback == dialog
    result = load_grading(store, grade_run(store, summary.run_id)[0])
    case = load_frozen_case(store, store.resolve(graded_benchmark.cases[0])).case
    assert result.feedback is None
    assert result.criterion_account is not None
    assert result.criterion_account.reached_phases == tuple(phase.name for phase in case.phase)


@pytest.mark.integration
def test_mentioned_criteria_follow_the_captures_own_case_id_not_a_substitute_case(
    store, graded_benchmark
):
    from dryheave.criterion_metrics import mentioned_criteria
    from dryheave.grading import _capture_case, simulated_user_exchanges
    from dryheave.grading_inputs import GradingInputs

    def mentioned(capture):
        case = _capture_case(store, GradingInputs(capture=capture))
        return mentioned_criteria(case.frozen.case, simulated_user_exchanges(capture, ()))

    case_id = store.resolve(graded_benchmark.cases[0])
    volunteered_variant = put_changed(
        store,
        case_id,
        lambda case: replace_criteria(
            case,
            "fix",
            *(
                item.model_copy(update={"user_volunteers": True})
                for item in case.phase[0].criterion
            ),
        ),
    )
    summary = run_bench(
        store,
        create_bench(store, graded_benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    capture = load_capture(store, summary.pending_grading[0])
    assert capture.case_id == case_id
    assert mentioned(capture) == {"punctuation"}
    assert mentioned(capture.model_copy(update={"case_id": volunteered_variant})) == frozenset()


@pytest.mark.integration
def test_simulated_user_exchanges_mark_fix_its_nudged_and_count_dialog_answers(
    store, graded_benchmark
):
    from dryheave.criterion_metrics import Exchange
    from dryheave.grading import simulated_user_exchanges
    from dryheave.judges import NudgeEvent
    from dryheave.role_models import RoleCall, SimulatedUserDecision
    from dryheave.runner_models import FeedbackEvent, FeedbackProgress

    summary = run_bench(
        store,
        create_bench(store, graded_benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    capture = load_capture(store, summary.pending_grading[0])
    baseline = simulated_user_exchanges(capture, ())

    ordinary = RoleCall(
        call_id="ordinary-reply",
        role="simulated_user",
        status="completed",
        decision=SimulatedUserDecision(
            action="reply", text="Use mutual TLS", criterion_ids=("punctuation",), reason="asked"
        ),
    )
    fix_it = RoleCall(
        call_id="fix-it-reply",
        role="simulated_user",
        status="completed",
        decision=SimulatedUserDecision(action="reply", text="Still broken", reason="fix"),
    )
    rejected = RoleCall(
        call_id="rejected-reply",
        role="simulated_user",
        status="failed",
        error="invalid_dialog_answer",
        decision=SimulatedUserDecision(
            action="reply", text="Maybe", criterion_ids=("punctuation",), reason="x"
        ),
    )
    dialog_answer = RoleCall(
        call_id="dialog-reply",
        role="simulated_user",
        status="completed",
        decision=SimulatedUserDecision(
            action="reply", choices=("Option A",), criterion_ids=("punctuation",), reason="answered"
        ),
    )
    feedback = FeedbackProgress(
        follow_ups=("check",),
        position=0,
        events=(
            FeedbackEvent(
                follow_up_id="check",
                kind="done_check",
                outcome="nudged",
                turn=1,
                call_ids=("fix-it-reply",),
            ),
            FeedbackEvent(
                follow_up_id="dialog",
                kind="dialog",
                outcome="answered",
                turn=1,
                call_ids=("dialog-reply",),
            ),
        ),
    )
    modified = capture.model_copy(
        update={
            "role_calls": (
                *capture.role_calls,
                ordinary,
                fix_it,
                rejected,
                dialog_answer,
            ),
            "feedback": feedback,
        }
    )
    nudge = NudgeEvent(
        call_id="fix-it-reply",
        phase="fix",
        criterion_ids=("punctuation",),
        cause="simulated_user",
        turn=1,
    )
    assert simulated_user_exchanges(modified, (nudge,)) == (
        *baseline,
        Exchange(nudged=False, criterion_ids=("punctuation",)),
        Exchange(nudged=True, criterion_ids=("punctuation",)),
        Exchange(nudged=False, criterion_ids=("punctuation",)),
    )


@pytest.mark.integration
def test_simulated_user_exchanges_exclude_screen_steps_of_an_unanswered_screen(
    store, graded_benchmark
):
    from dryheave.drivers.models import ScreenAction
    from dryheave.grading import simulated_user_exchanges
    from dryheave.role_models import RoleCall, SimulatedUserDecision

    summary = run_bench(
        store,
        create_bench(store, graded_benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    capture = load_capture(store, summary.pending_grading[0])
    baseline = simulated_user_exchanges(capture, ())
    screen_step = RoleCall(
        call_id="screen-step",
        role="simulated_user",
        status="completed",
        decision=SimulatedUserDecision(
            action="reply",
            reason="Moving to the option.",
            screen_kind="question",
            screen_action=ScreenAction(key="Down"),
        ),
    )
    modified = capture.model_copy(update={"role_calls": (*capture.role_calls, screen_step)})
    assert (len(simulated_user_exchanges(modified, ())), len(baseline)) == (1, 1)


def test_capture_case_reuses_the_trial_case_and_loads_only_a_different_one(store, monkeypatch):
    from dryheave import grading
    from dryheave.bench_models import TrialSpec
    from dryheave.grading_inputs import GradingInputs
    from dryheave.runner_models import CapturedAttempt

    loaded = []
    other = object()
    monkeypatch.setattr(
        grading, "load_case", lambda store, case_id: loaded.append(case_id) or other
    )
    trial_case = object()
    capture = CapturedAttempt.model_construct(case_id="c" * 64)
    inputs = GradingInputs(
        capture=capture, case=trial_case, trial=TrialSpec.model_construct(case_id="c" * 64)
    )
    assert (grading._capture_case(store, inputs), loaded) == (trial_case, [])
    inputs.trial = TrialSpec.model_construct(case_id="d" * 64)
    assert (grading._capture_case(store, inputs), loaded) == (other, ["c" * 64])


def test_grading_payload_without_new_fields_loads_defaulted_and_schema_one_is_refused(
    store,
):
    from dryheave.models import Manifest

    legacy_payload = {
        "run_id": "a" * 32,
        "bench_id": "a" * 64,
        "trial_id": "trial-1",
        "attempt_id": "attempt-1",
        "capture_id": None,
        "case_id": "a" * 64,
        "profile_id": None,
        "simulated_user_id": None,
        "scoring_id": None,
        "criteria_id": None,
        "variant": "base",
        "mode": "offline-fixture",
        "created_at": "2026-01-01T00:00:00+00:00",
        "phase": "finished",
        "cheat_check": {
            "input_integrity": "verified",
            "capture_integrity": "verified",
            "cleanup": "stopped",
            "capture_complete": True,
            "coverage": [],
        },
        "not_counted_reasons": [],
        "stop_reason": "completed",
        "agent_observation": "completed",
        "roles": [
            {
                "role": role,
                "records": [],
                "known_tokens": {"provenance": "fixture"},
                "coverage": "unknown",
                "reasons": ["fixture"],
            }
            for role in ("agent", "simulated_user", "judge")
        ],
    }
    manifest = Manifest(kind=ObjectKind.RESULT, payload=legacy_payload)
    identifier = store.put_manifest(manifest, files={})
    result = load_grading(store, identifier)
    assert (
        result.schema_version,
        result.criteria,
        result.other_problems,
        result.metrics,
        result.rubric_set,
        result.criterion_account,
        result.outcome,
        result.outcome_reason,
        result.roles[0].parts,
    ) == (2, (), (), (), None, None, "indeterminate", None, ())
    assert "parts" not in result.roles[0].model_dump(mode="json")
    old = store.put_manifest(
        Manifest(kind=ObjectKind.RESULT, payload={**legacy_payload, "schema_version": 1}),
        files={},
    )
    with pytest.raises(InputError, match="schema_version"):
        load_grading(store, old)


def test_grading_serializer_drops_empty_optional_grading_fields() -> None:
    import json
    from datetime import UTC, datetime

    from dryheave.models import TokenUsage
    from dryheave.result_models import CheatCheck, Grading, RoleMetrics
    from dryheave.serialization import canonical_json

    cheat_check = CheatCheck(
        input_integrity="verified",
        capture_integrity="verified",
        cleanup="stopped",
        capture_complete=True,
        coverage=(),
    )
    role = RoleMetrics(
        role="agent",
        records=(),
        known_tokens=TokenUsage(provenance="fixture"),
        coverage="unknown",
        reasons=("fixture",),
    )
    grading = Grading(
        run_id="a" * 32,
        bench_id="a" * 64,
        trial_id="trial-1",
        attempt_id="attempt-1",
        capture_id=None,
        case_id=None,
        profile_id=None,
        simulated_user_id=None,
        scoring_id=None,
        criteria_id=None,
        variant="base",
        mode="offline-fixture",
        created_at=datetime.now(UTC),
        phase="finished",
        cheat_check=cheat_check,
        not_counted_reasons=(),
        stop_reason="completed",
        agent_observation="completed",
        roles=(
            role,
            role.model_copy(update={"role": "simulated_user"}),
            role.model_copy(update={"role": "judge"}),
        ),
        metrics=(),
        other_problems=(),
        rubric_set=None,
        criterion_account=None,
        feedback=None,
        graded_case_id=None,
        regrade_id=None,
    )
    parsed = json.loads(canonical_json(grading))
    assert not {
        "metrics",
        "other_problems",
        "outcome_reason",
        "rubric_set",
        "criterion_account",
        "feedback",
        "graded_case_id",
        "regrade_id",
    } & set(parsed)


def judged_regrade_benchmark(store, graded_benchmark, root: Path):
    import sys

    from dryheave.bench_models import ScoringConfig
    from dryheave.case_file import AfterRunCriterion
    from dryheave.models import CommandSpec
    from dryheave.role_models import RoleRecipe

    case_id = graded_benchmark.cases[0]
    changed = put_changed(
        store,
        case_id,
        lambda case: with_section(
            case,
            "after_the_run",
            criterion=(AfterRunCriterion(id="quality", rubric_file="graders/quality.md"),),
            skip_defaults=("code-quality", "codebase-consistency", "test-quality"),
        ),
        {"graders/quality.md": b"The greeting keeps its public interface."},
    )
    script = root / "judge.py"
    script.write_text(
        "import pathlib,sys\n"
        f"root = pathlib.Path({str(root)!r})\n"
        "sys.stdin.buffer.read()\n"
        'calls = root / "calls"\n'
        'calls.write_text(str(int(calls.read_text()) + 1) if calls.exists() else "1")\n'
        'print((root / "response.json").read_text())\n'
    )
    judge_answers(root, "pass")
    scoring = ScoringConfig(
        judge=RoleRecipe(
            kind="json-command",
            isolation="trusted-native",
            command=CommandSpec(argv=(sys.executable, str(script))),
        )
    )
    return graded_benchmark.model_copy(update={"cases": (changed,), "scoring": scoring})


def judge_answers(root: Path, outcome: str) -> None:
    import json

    (root / "response.json").write_text(
        json.dumps(
            {
                "judgments": [
                    {"criterion_id": "quality", "outcome": outcome, "rationale": "Judged."}
                ],
            }
        )
    )


def judge_calls(root: Path) -> int:
    return int((root / "calls").read_text())


def judge_call_dirs(store, grading) -> set[str]:
    return {
        name.split("/judge/")[1].split("/")[0]
        for name in store.read_blobs(grading.evidence_id)
        if "/judge/" in name
    }


@pytest.mark.integration
def test_regrade_judges_finished_attempts_again_as_new_chained_grading_results(
    store, graded_benchmark, tmp_path, monkeypatch
):
    from dryheave.grading import regrade_run

    benchmark = judged_regrade_benchmark(store, graded_benchmark, tmp_path)
    summary = run_bench(
        store,
        create_bench(store, benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    (original_id,) = grade_run(store, summary.run_id)
    original = load_grading(store, original_id)
    assert [(item.criterion_id, item.outcome) for item in original.criteria] == [
        ("punctuation", "pass"),
        ("quality", "pass"),
    ]
    judge_answers(tmp_path, "fail")

    regrade_id, (regraded_id,) = regrade_run(store, summary.run_id)

    assert judge_calls(tmp_path) == 2
    regraded = load_grading(store, regraded_id)
    assert regraded_id != original_id
    assert regraded.previous_id == original_id
    assert [(item.criterion_id, item.outcome) for item in regraded.criteria] == [
        ("punctuation", "pass"),
        ("quality", "fail"),
    ]
    assert (regraded.case_id, regraded.graded_case_id) == (original.case_id, None)
    assert (regraded.regrade_id, original.regrade_id) == (regrade_id, None)
    assert regraded.criteria_id == original.criteria_id
    assert len(regraded.roles[2].records) == 1
    assert len(judge_call_dirs(store, regraded)) == 1
    assert judge_call_dirs(store, regraded).isdisjoint(judge_call_dirs(store, original))
    assert "graded_case_id" not in store.get(regraded_id).payload
    state = run_status(store, summary.run_id).attempts[0]
    assert (state.stage, state.grading_id) == (TrialStage.FINISHED, regraded_id)
    assert report_run(store, summary.run_id).attempts[0].result == regraded
    events = RunStore(store.root).inspect(summary.run_id).events
    assert [event.data.get("regrade_id") for event in events if event.event == "judge-intent"] == [
        None,
        regrade_id,
    ]

    monkeypatch.setattr(
        "dryheave.grading.invoke_judge",
        lambda *_args: pytest.fail("A finished regrade must not be judged again."),
    )
    assert grade_run(store, summary.run_id) == (regraded_id,)


@pytest.mark.integration
def test_regrade_against_a_replacement_case_runs_its_hidden_metrics_script(store, graded_benchmark):
    from dryheave.grading import regrade_run

    summary = run_bench(
        store,
        create_bench(store, graded_benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    (original_id,) = grade_run(store, summary.run_id)
    original = load_grading(store, original_id)
    replacement = measured_benchmark(store, graded_benchmark, MEASURE).cases[0]
    assert "graders/measure.py" not in load_frozen_case(store, original.case_id).files

    _, (regraded_id,) = regrade_run(store, summary.run_id, case=replacement)

    regraded = load_grading(store, regraded_id)
    assert (regraded.case_id, regraded.graded_case_id) == (original.case_id, replacement)
    assert regraded.cheat_check.input_integrity == "verified"
    assert [(item.metrics_id, item.outcome) for item in regraded.metrics] == [
        ("greeting-metrics", "completed")
    ]
    assert [(item.metric_id, item.value) for item in regraded.metrics[0].values][:1] == [
        ("changed_lines", 1)
    ]
    assert regraded.criteria_id != original.criteria_id
    assert (regraded.previous_id, regraded.outcome, regraded.counted) == (
        original_id,
        "pass",
        True,
    )
    assert store.get(regraded_id).payload["graded_case_id"] == replacement


@pytest.mark.integration
def test_a_verifier_tampering_with_the_replacement_case_invalidates_its_regraded_attempt(
    store, graded_benchmark, monkeypatch
):
    from dryheave.grading import regrade_run
    from dryheave.verifiers import grade_verifier

    summary = run_bench(
        store,
        create_bench(store, graded_benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    grade_run(store, summary.run_id)
    replacement = measured_benchmark(store, graded_benchmark, MEASURE).cases[0]
    blob = (
        store.object_path(replacement)
        / "blobs"
        / store.get(replacement).files["graders/measure.py"]
    )

    def tampering(context, item):
        result = grade_verifier(context, item)
        blob.write_text('print("PRIVATE_VERIFIER_SENTINEL")\n')
        return result

    monkeypatch.setattr("dryheave.grading.grade_verifier", tampering)
    _, (regraded_id,) = regrade_run(store, summary.run_id, case=replacement)

    regraded = load_grading(store, regraded_id)
    assert (regraded.graded_case_id, regraded.counted) == (replacement, False)
    assert regraded.cheat_check.input_integrity == "invalid"
    assert [item.rule_id for item in regraded.cheat_check.findings] == ["immutable-integrity"]


def other_repository(store, root: Path) -> str:
    from conftest import survey_commit, survey_repo
    from dryheave.repositories import capture_repository

    git = survey_repo(root, "other")
    commit = survey_commit(git, "initial", {"greet.py": "def greet(name):\n    return name\n"})
    return capture_repository(store, git.root, commit)


@pytest.mark.integration
@pytest.mark.parametrize("problem", ["opening prompt", "repository", "judge"])
def test_regrade_refuses_an_incompatible_case_or_a_missing_judge(
    store, graded_benchmark, tmp_path, problem
):
    from dryheave.errors import InputError
    from dryheave.grading import regrade_run

    summary = run_bench(
        store,
        create_bench(store, graded_benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    (original_id,) = grade_run(store, summary.run_id)
    case_id = graded_benchmark.cases[0]
    frozen = load_frozen_case(store, case_id)
    asked = {
        "id": "asked",
        "must": True,
        "user_knows": "Ask which punctuation to use.",
        "pass_if": "The agent asked which punctuation to use before editing.",
    }
    changed = {
        "opening prompt": frozen.model_copy(
            update={
                "case": with_section(
                    frozen.case, "start", opening_prompt="Rewrite the greeting in French."
                )
            }
        ),
        "repository": frozen.model_copy(
            update={
                "source": frozen.source.model_copy(
                    update={"repository": other_repository(store, tmp_path)}
                )
            }
        ),
        "judge": frozen.model_copy(update={"case": add_criteria(frozen.case, "fix", asked)}),
    }[problem]
    replacement = put_case(store, changed, store.read_blobs(case_id))
    with pytest.raises(InputError, match=problem):
        regrade_run(store, summary.run_id, case=replacement)
    assert grade_run(store, summary.run_id) == (original_id,)
    events = RunStore(store.root).inspect(summary.run_id).events
    assert not [event for event in events if event.event.startswith("regrade-")]


@pytest.mark.integration
def test_interrupted_regrade_resumes_under_the_same_regrade_id(
    store, graded_benchmark, tmp_path, monkeypatch
):
    from dryheave.errors import InputError
    from dryheave.grading import invoke_judge, regrade_run

    benchmark = judged_regrade_benchmark(store, graded_benchmark, tmp_path)
    summary = run_bench(
        store,
        create_bench(store, benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    (original_id,) = grade_run(store, summary.run_id)

    def interrupt(*args):
        invoke_judge(*args)
        raise KeyboardInterrupt

    monkeypatch.setattr("dryheave.grading.invoke_judge", interrupt)
    with pytest.raises(KeyboardInterrupt):
        regrade_run(store, summary.run_id)
    assert run_status(store, summary.run_id).attempts[0].grading_id == original_id
    started = [
        event.data["regrade_id"]
        for event in RunStore(store.root).inspect(summary.run_id).events
        if event.event == "regrade-start"
    ]
    with pytest.raises(InputError, match=started[0]):
        grade_run(store, summary.run_id)
    with pytest.raises(InputError, match=r"--regrade$"):
        regrade_run(store, summary.run_id, case=graded_benchmark.cases[0])

    monkeypatch.setattr(
        "dryheave.grading.invoke_judge",
        lambda *_args: pytest.fail("An interrupted regrade judge call must not repeat."),
    )
    regrade_id, (regraded_id,) = regrade_run(store, summary.run_id)

    assert [regrade_id] == started
    assert judge_calls(tmp_path) == 2
    regraded = load_grading(store, regraded_id)
    assert regraded.previous_id == original_id
    assert [(item.criterion_id, item.outcome, item.error) for item in regraded.criteria][1:] == [
        ("quality", "error", "interrupted_judge")
    ]
    assert len(regraded.roles[2].records) == 1
    assert grade_run(store, summary.run_id) == (regraded_id,)
    monkeypatch.setattr("dryheave.grading.invoke_judge", invoke_judge)
    assert regrade_run(store, summary.run_id)[0] != regrade_id
    assert judge_calls(tmp_path) == 3


@pytest.mark.integration
def test_regrade_resume_treats_a_crash_before_the_regrade_graded_marker_as_done(
    store, graded_benchmark, tmp_path, monkeypatch
):
    from dryheave.grading import regrade_run
    from dryheave.journals import RunJournal

    benchmark = judged_regrade_benchmark(store, graded_benchmark, tmp_path)
    summary = run_bench(
        store,
        create_bench(store, benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    (original_id,) = grade_run(store, summary.run_id)

    real_append = RunJournal.append

    def crash_before_marker(self, event, data=None, **kwargs):
        if event == "regrade-graded":
            raise KeyboardInterrupt
        return real_append(self, event, data, **kwargs)

    monkeypatch.setattr(RunJournal, "append", crash_before_marker)
    with pytest.raises(KeyboardInterrupt):
        regrade_run(store, summary.run_id)
    monkeypatch.setattr(RunJournal, "append", real_append)

    started = [
        event.data["regrade_id"]
        for event in RunStore(store.root).inspect(summary.run_id).events
        if event.event == "regrade-start"
    ]
    graded = [
        event
        for event in RunStore(store.root).inspect(summary.run_id).events
        if event.event == "regrade-graded"
    ]
    assert started and not graded

    state = run_status(store, summary.run_id).attempts[0]
    assert state.stage == TrialStage.FINISHED
    crashed_id = state.grading_id
    assert crashed_id not in (None, original_id)
    crashed = load_grading(store, crashed_id)
    assert (crashed.previous_id, crashed.regrade_id) == (original_id, started[0])

    monkeypatch.setattr(
        "dryheave.grading.invoke_judge",
        lambda *_args: pytest.fail(
            "An attempt already regraded in this crashed pass must not be judged again."
        ),
    )
    regrade_id, (resumed_id,) = regrade_run(store, summary.run_id)

    assert regrade_id == started[0]
    assert resumed_id == crashed_id
    resumed = load_grading(store, resumed_id)
    assert resumed.previous_id == original_id
    events = RunStore(store.root).inspect(summary.run_id).events
    assert [
        event.data.get("grading_id") for event in events if event.event == "regrade-graded"
    ] == [crashed_id]


@pytest.mark.integration
def test_regrade_resume_skips_a_finished_attempt_and_reconciles_one_left_grading(
    store, graded_benchmark, tmp_path, monkeypatch
):
    from dryheave.grading import invoke_judge, regrade_run

    benchmark = judged_regrade_benchmark(store, graded_benchmark, tmp_path)
    summary = run_bench(
        store,
        create_bench(store, benchmark.model_copy(update={"repetitions": 2})),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )

    calls = {"n": 0}

    def fail_second_call(*args):
        calls["n"] += 1
        if calls["n"] == 2:
            raise KeyboardInterrupt
        return invoke_judge(*args)

    monkeypatch.setattr("dryheave.grading.invoke_judge", fail_second_call)
    with pytest.raises(KeyboardInterrupt):
        regrade_run(store, summary.run_id)

    attempts = run_status(store, summary.run_id).attempts
    finished = [state for state in attempts if state.stage == TrialStage.FINISHED]
    grading = [state for state in attempts if state.stage == TrialStage.GRADING]
    assert len(finished) == 1 and len(grading) == 1
    finished_grading_id = finished[0].grading_id
    assert finished_grading_id is not None
    grading_checked_id = grading[0].grading_id
    assert grading_checked_id not in (None, finished_grading_id)
    assert load_grading(store, grading_checked_id).phase == "checked"

    monkeypatch.setattr(
        "dryheave.grading.invoke_judge",
        lambda *_args: pytest.fail(
            "Neither a finished nor an in-progress judge intent should repeat."
        ),
    )
    regrade_id, resumed_ids = regrade_run(store, summary.run_id)

    attempts = run_status(store, summary.run_id).attempts
    assert all(state.stage == TrialStage.FINISHED for state in attempts)
    still_finished = next(state for state in attempts if state.attempt_id == finished[0].attempt_id)
    assert still_finished.grading_id == finished_grading_id
    resumed_grading = next(state for state in attempts if state.attempt_id == grading[0].attempt_id)
    assert resumed_grading.grading_id in resumed_ids
    resumed_grading = load_grading(store, resumed_grading.grading_id)
    assert resumed_grading.previous_id == grading_checked_id
    assert resumed_grading.regrade_id == regrade_id
    assert any(item.error == "interrupted_judge" for item in resumed_grading.criteria)


@pytest.mark.integration
def test_regrade_keeps_reviews_of_findings_its_cheat_check_still_reports(
    store, graded_benchmark, historical_repo, monkeypatch
):
    from datetime import UTC, datetime

    from dryheave.drivers.models import NativeEvent
    from dryheave.fixture_agent import FixtureTerminal
    from dryheave.grading import regrade_run, review_cheat_finding
    from dryheave.result_models import CheatReview

    enter = FixtureTerminal.enter

    def record_access(terminal):
        enter(terminal)
        if terminal.enters == 1:
            terminal.source.batches[-1].insert(
                0,
                NativeEvent(
                    kind="tool",
                    session_id="fixture-root",
                    data={
                        "name": "Read",
                        "input": {"file_path": str(historical_repo[0] / "greet.py")},
                    },
                ),
            )

    monkeypatch.setattr(FixtureTerminal, "enter", record_access)
    summary = run_bench(
        store,
        create_bench(store, graded_benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    original = load_grading(store, grade_run(store, summary.run_id)[0])
    review = CheatReview(
        finding_id=original.cheat_check.findings[0].finding_id,
        decision="dismiss",
        reviewer="curator",
        reason="The recorded path request was examined against the retained evidence.",
        reviewed_at=datetime.now(UTC),
    )
    reviewed_id = review_cheat_finding(store, summary.run_id, original.attempt_id, review)

    _, (regraded_id,) = regrade_run(store, summary.run_id)

    regraded = load_grading(store, regraded_id)
    assert regraded.previous_id == reviewed_id
    assert regraded.reviews == (review,)
    assert (regraded.not_counted_reasons, regraded.counted) == ((), True)


def final_judge_run(  # noqa: PLR0913
    store,
    graded_benchmark,
    tmp_path,
    answers,
    *,
    follow_ups=False,
    max_done_checks=0,
    max_calls=None,
    outcomes=("pass",),
    declared_follow_ups=(),
    reshape=None,
    **case_changes,
):
    import json

    from conftest import done_check_benchmark
    from dryheave.role_models import RoleBudget

    draft, _ = done_check_benchmark(
        store,
        graded_benchmark,
        tmp_path,
        outcomes=outcomes,
        follow_ups=declared_follow_ups,
        **case_changes,
    )
    if reshape is not None:
        draft = reshape(draft)
    if max_calls is not None:
        judge = draft.scoring.judge
        draft = draft.model_copy(
            update={
                "scoring": draft.scoring.model_copy(
                    update={
                        "judge": judge.model_copy(
                            update={"budget": RoleBudget(max_calls=max_calls)}
                        )
                    }
                )
            }
        )
    (tmp_path / "criterion-verdicts.json").write_text(json.dumps(answers))
    summary = run_bench(
        store,
        create_bench(store, draft),
        options=RunOptions(
            mode="offline-fixture",
            follow_ups=follow_ups,
            budget=RunBudget(max_done_checks=max_done_checks),
        ),
        host=HOST,
    )
    result = load_grading(store, grade_run(store, summary.run_id)[0])
    requests = [
        [item["criterion_id"] for item in json.loads(path.read_text())["criteria"]]
        for path in sorted(tmp_path.glob("criterion-request-*.json"))
    ]
    return result, requests


def verdicts(result):
    return {
        item.criterion_id: (item.verdict, item.source) for item in result.criteria if item.verdict
    }


def interrupted_final_judge(store, graded_benchmark, tmp_path, monkeypatch, target):
    import json

    from conftest import done_check_benchmark

    draft, _ = done_check_benchmark(store, graded_benchmark, tmp_path)
    (tmp_path / "criterion-verdicts.json").write_text(json.dumps([{"interface": "met"}]))
    summary = run_bench(
        store,
        create_bench(store, draft),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )

    def interrupt(*_args):
        raise KeyboardInterrupt

    monkeypatch.setattr(f"dryheave.grading.{target}", interrupt)
    with pytest.raises(KeyboardInterrupt):
        grade_run(store, summary.run_id)
    return summary


def criterion_requests(tmp_path):
    return len(list(tmp_path.glob("criterion-request-*.json")))


@pytest.mark.integration
def test_resume_after_a_criterion_judge_intent_without_a_grade_never_repeats_the_call(
    store, graded_benchmark, tmp_path, monkeypatch
):
    summary = interrupted_final_judge(
        store, graded_benchmark, tmp_path, monkeypatch, "invoke_final_judge"
    )
    monkeypatch.setattr(
        "dryheave.grading.invoke_final_judge",
        lambda *_args: pytest.fail("An interrupted criterion judge call must not repeat."),
    )
    result = load_grading(store, grade_run(store, summary.run_id)[0])
    assert criterion_requests(tmp_path) == 0
    assert verdicts(result) == {"punctuation": ("met", "verifier")}
    assert (result.outcome, result.outcome_reason) == ("indeterminate", "grading_error")
    assert {item.criterion_id: item.outcome for item in result.criteria}["quality"] == "pass"


@pytest.mark.integration
def test_resume_after_the_criterion_grade_reuses_the_saved_verdicts(
    store, graded_benchmark, tmp_path, monkeypatch
):
    summary = interrupted_final_judge(
        store, graded_benchmark, tmp_path, monkeypatch, "invoke_judge"
    )
    assert criterion_requests(tmp_path) == 1
    monkeypatch.setattr(
        "dryheave.grading.invoke_final_judge",
        lambda *_args: pytest.fail("Saved criterion verdicts must not be judged again."),
    )
    result = load_grading(store, grade_run(store, summary.run_id)[0])
    assert criterion_requests(tmp_path) == 1
    assert verdicts(result) == {"punctuation": ("met", "verifier"), "interface": ("met", "judge")}
    assert (result.outcome, result.outcome_reason) == ("pass", "all_met")


@pytest.mark.integration
def test_final_judge_reasks_only_missing_criteria_and_keeps_other_problems(
    store, graded_benchmark, tmp_path
):
    answers = [{"interface": "missing", "other_problems": ["An empty name greets nobody."]}, {}]
    result, requests = final_judge_run(
        store,
        graded_benchmark,
        tmp_path,
        answers,
    )
    assert requests == [["interface"], ["interface"]]
    assert verdicts(result) == {"punctuation": ("met", "verifier"), "interface": ("met", "judge")}
    assert result.other_problems == ("An empty name greets nobody.",)
    assert (result.outcome, result.outcome_reason, result.counted) == ("pass", "all_met", True)


@pytest.mark.integration
def test_an_over_long_other_problems_list_is_clipped_not_rejected(
    store, graded_benchmark, tmp_path
):
    notes = ["x" * 700, *(f"problem {index}" for index in range(24))]
    result, requests = final_judge_run(
        store,
        graded_benchmark,
        tmp_path,
        [{"other_problems": notes}],
    )
    assert requests == [["interface"]]
    assert verdicts(result)["interface"] == ("met", "judge")
    assert result.other_problems == ("x" * 600, *(f"problem {index}" for index in range(19)))
    assert (result.outcome, result.outcome_reason) == ("pass", "all_met")


@pytest.mark.integration
def test_a_criterion_the_final_judge_never_returns_leaves_the_attempt_indeterminate(
    store, graded_benchmark, tmp_path
):
    result, requests = final_judge_run(
        store,
        graded_benchmark,
        tmp_path,
        [{"interface": "missing"}],
    )
    assert requests == [["interface"], ["interface"]]
    assert verdicts(result) == {"punctuation": ("met", "verifier")}
    assert (result.outcome, result.outcome_reason) == ("indeterminate", "grading_error")
    assert "not_scored" in result.not_counted_reasons


@pytest.mark.integration
def test_an_unmet_judged_requirement_fails_the_attempt(store, graded_benchmark, tmp_path):
    result, _ = final_judge_run(
        store,
        graded_benchmark,
        tmp_path,
        [{"interface": "unmet"}],
    )
    assert (result.outcome, result.outcome_reason, result.counted) == ("fail", "unmet", True)
    assert result.criterion_account is not None
    assert [(item.criterion_id, item.credit) for item in result.criterion_account.criteria] == [
        ("punctuation", "mentioned"),
        ("interface", "missed"),
    ]


@pytest.mark.integration
def test_a_verifier_crashing_on_the_agent_tree_fails_the_attempt(store, graded_benchmark, tmp_path):
    broken = graded_benchmark.fixture[1].model_copy(
        update={"files": {"greet.py": "def greet(name)\n    return name\n"}}
    )
    crashing = graded_benchmark.model_copy(
        update={"fixture": (graded_benchmark.fixture[0], broken)}
    )
    result, _ = final_judge_run(
        store,
        crashing,
        tmp_path,
        [{"interface": "met"}],
    )
    assert verdicts(result) == {"punctuation": ("unmet", "verifier"), "interface": ("met", "judge")}
    (punctuation,) = (item for item in result.criteria if item.criterion_id == "punctuation")
    assert (punctuation.observation, punctuation.evidence) == (
        "Use a comma after Hello. (crashed)",
        "verifier graders/hidden.py: exited, exit code 1, expected_execution_evidence_missing",
    )
    assert (result.outcome, result.outcome_reason, result.counted) == ("fail", "unmet", True)


LATER_MUST = {
    "id": "docs-note",
    "must": True,
    "user_knows": "Document the greeting.",
    "pass_if": "README mentions the greeting.",
}


def credit_of(result, criterion_id):
    return next(
        item.credit
        for item in result.criterion_account.criteria
        if item.criterion_id == criterion_id
    )


@pytest.mark.integration
def test_without_done_checks_an_unmet_later_phase_must_fails_the_run_as_missed(
    store, graded_benchmark, tmp_path, monkeypatch
):
    dialog = FeedbackProgress(
        follow_ups=(),
        position=0,
        events=(FeedbackEvent(follow_up_id="dialog", kind="dialog", outcome="answered", turn=1),),
    )
    monkeypatch.setattr("dryheave.runner_attempt.feedback_progress", lambda *_a, **_k: dialog)
    result, _ = final_judge_run(
        store,
        graded_benchmark,
        tmp_path,
        [{"docs-note": "unmet"}],
        criteria=(("docs", LATER_MUST),),
        phases=({"name": "docs"},),
    )
    assert result.feedback is None
    assert result.stop_reason == "simulated_user_stop"
    assert result.criterion_account.reached_phases == ("fix", "docs")
    assert credit_of(result, "docs-note") == "missed"
    assert (result.outcome, result.outcome_reason) == ("fail", "unmet")


@pytest.mark.integration
def test_without_follow_ups_done_checks_still_nudge_and_an_unmet_later_phase_must_fails(
    store, graded_benchmark, tmp_path
):
    result, _ = final_judge_run(
        store,
        graded_benchmark,
        tmp_path,
        [{"docs-note": "unmet"}],
        max_done_checks=1,
        outcomes=({"docs-note": "fail"},),
        criteria=(("docs", LATER_MUST),),
        phases=({"name": "docs"},),
        declared_follow_ups=(("fix", ({"prompt": "Update the docs."},)),),
        reshape=broken_then_fixed,
    )
    assert result.stop_reason == "done_check_budget"
    assert result.feedback is not None
    assert result.feedback.follow_ups == 0
    assert result.feedback.nudges > 0
    assert result.criterion_account.reached_phases == ("fix",)
    assert credit_of(result, "docs-note") == "unreached"
    assert (result.outcome, result.outcome_reason) == ("fail", "budget_exhausted")


@pytest.mark.integration
def test_a_spent_judge_budget_skips_the_rejudge_and_the_rubrics_with_their_own_reason(
    store, graded_benchmark, tmp_path
):
    result, requests = final_judge_run(
        store,
        graded_benchmark,
        tmp_path,
        [{"interface": "unmet"}],
        follow_ups=True,
        max_done_checks=20,
        max_calls=1,
    )
    assert requests == [["interface"]]
    interface = next(item for item in result.criteria if item.criterion_id == "interface")
    assert interface.verdict == "disputed"
    assert interface.evidence.startswith("re-judge skipped, judge call budget spent; ")
    rubrics = [item for item in result.criteria if item.source == "rubric"]
    assert {(item.outcome, item.error) for item in rubrics} == {
        ("not_run", "judge_budget_exhausted")
    }


@pytest.mark.integration
@pytest.mark.parametrize(
    ("rejudged", "expected", "outcome"),
    [
        ("unmet", ("disputed", "judge"), ("indeterminate", "disputed")),
        ("met", ("met", "judge"), ("pass", "all_met")),
    ],
)
def test_a_final_verdict_contradicting_the_last_done_check_is_rejudged_then_disputed(
    store, graded_benchmark, tmp_path, rejudged, expected, outcome
):
    answers = [{"interface": "unmet"}, {"interface": rejudged}]
    result, requests = final_judge_run(
        store, graded_benchmark, tmp_path, answers, follow_ups=True, max_done_checks=20
    )
    assert requests == [["interface"], ["interface"]]
    assert verdicts(result)["interface"] == expected
    assert (result.outcome, result.outcome_reason) == outcome
    assert result.feedback is not None
    assert (result.feedback.final_done_check, result.feedback.completed) == ("passed", True)


@pytest.mark.integration
def test_a_regrade_with_a_corrected_check_reports_the_new_verdict_instead_of_a_dispute(
    store, graded_benchmark, tmp_path
):
    import json

    from dryheave.grading import regrade_run

    result, _ = final_judge_run(
        store,
        graded_benchmark,
        tmp_path,
        [{"interface": "met"}],
        follow_ups=True,
        max_done_checks=20,
    )
    replacement = put_changed(
        store,
        result.case_id,
        lambda case: replace_criteria(
            case,
            "fix",
            *(
                item.model_copy(update={"pass_if": "greet also rejects an empty name."})
                if item.id == "interface"
                else item
                for item in case.phase[0].criterion
            ),
        ),
    )
    (tmp_path / "criterion-verdicts.json").write_text(json.dumps([{"interface": "unmet"}]))
    for request in tmp_path.glob("criterion-request-*.json"):
        request.unlink()
    _, (regraded_id,) = regrade_run(store, result.run_id, case=replacement)
    regraded = load_grading(store, regraded_id)
    assert criterion_requests(tmp_path) == 1
    assert verdicts(regraded)["interface"] == ("unmet", "judge")
    assert (regraded.outcome, regraded.outcome_reason) == ("fail", "unmet")


@pytest.mark.integration
@pytest.mark.parametrize(
    ("unmet", "outcome"),
    [("short", ("pass", "all_met")), ("interface", ("fail", "unmet"))],
)
def test_only_an_unmet_must_criterion_fails_the_run(
    store, graded_benchmark, tmp_path, unmet, outcome
):
    short = {
        "id": "short",
        "must": False,
        "user_knows": "Keep the greeting short.",
        "pass_if": "The greeting stays on one line.",
    }
    result, _ = final_judge_run(
        store,
        graded_benchmark,
        tmp_path,
        [{unmet: "unmet"}],
        criteria=(("fix", short),),
    )
    assert verdicts(result)[unmet] == ("unmet", "judge")
    assert (result.outcome, result.outcome_reason) == outcome


def late_benchmark(store, graded_benchmark, root: Path, criteria, answered):
    import json
    import sys

    from dryheave.bench_models import ScoringConfig
    from dryheave.case_file import AfterRunCriterion
    from dryheave.models import CommandSpec
    from dryheave.role_models import RoleRecipe

    changed = put_changed(
        store,
        graded_benchmark.cases[0],
        lambda case: with_section(
            case,
            "after_the_run",
            criterion=tuple(
                AfterRunCriterion.model_validate_json(json.dumps(item)) for item in criteria
            ),
        ),
        {"graders/late.py": b"print('LATE_CHECK_EXECUTED')\n"},
    )
    script = root / "judge.py"
    script.write_text(
        "import pathlib,sys\nsys.stdin.buffer.read()\n"
        f"print(pathlib.Path({str(root / 'response.json')!r}).read_text())\n"
    )
    (root / "response.json").write_text(
        json.dumps(
            {
                "judgments": [
                    {"criterion_id": name, "outcome": "pass", "rationale": "Judged."}
                    for name in answered
                ]
            }
        )
    )
    scoring = ScoringConfig(
        judge=RoleRecipe(
            kind="json-command",
            isolation="trusted-native",
            command=CommandSpec(argv=(sys.executable, str(script))),
        )
    )
    return graded_benchmark.model_copy(update={"cases": (changed,), "scoring": scoring})


def late_verifier(identifier):
    import sys

    return {
        "id": identifier,
        "verifier": {
            "script": "graders/late.py",
            "run": [sys.executable, "{script}"],
            "pass_marker": "LATE_CHECK_EXECUTED",
        },
    }


def graded_late(store, benchmark):
    summary = run_bench(
        store,
        create_bench(store, benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    return load_grading(store, grade_run(store, summary.run_id)[0])


@pytest.mark.integration
def test_after_run_verifier_and_short_pass_if_are_graded_at_grading(
    store, graded_benchmark, tmp_path
):
    benchmark = late_benchmark(
        store,
        graded_benchmark,
        tmp_path,
        [late_verifier("late"), {"id": "short", "pass_if": "Reads well."}],
        ["short", "code-quality", "codebase-consistency", "test-quality"],
    )
    result = graded_late(store, benchmark)
    late = next(item for item in result.criteria if item.criterion_id == "late")
    short = next(item for item in result.criteria if item.criterion_id == "short")
    assert (late.phase, late.must, late.source, late.outcome, late.verdict) == (
        None,
        False,
        "verifier",
        "pass",
        "met",
    )
    assert (short.phase, short.must, short.source, short.outcome) == (None, False, "rubric", "pass")


@pytest.mark.integration
@pytest.mark.parametrize(
    "replacement",
    [late_verifier("code-quality"), {"id": "code-quality", "pass_if": "Reads well."}],
    ids=["verifier", "pass_if"],
)
def test_an_after_run_criterion_with_a_default_id_replaces_that_default(
    store, graded_benchmark, tmp_path, replacement
):
    benchmark = late_benchmark(
        store,
        graded_benchmark,
        tmp_path,
        [replacement],
        ["code-quality", "codebase-consistency", "test-quality"],
    )
    result = graded_late(store, benchmark)
    ids = [item.criterion_id for item in result.criteria]
    assert sorted(ids) == sorted(set(ids))
    assert ids.count("code-quality") == 1
    assert {"punctuation", "codebase-consistency", "test-quality"} <= set(ids)


@pytest.mark.integration
def test_regrading_from_another_directory_still_refuses_a_verifier_inside_the_workspace(
    store, graded_run, tmp_path, monkeypatch
):
    import sys

    from dryheave.benches import load_bench
    from dryheave.grading import regrade_run

    attempt_root = store.root / "runs" / graded_run.run_id / "attempts"
    canary = tmp_path / "executed"
    wrapper = attempt_root / graded_run.attempts[0].attempt_id / "workspace" / "wrapper"
    wrapper.write_text(
        f"#!{sys.executable}\nfrom pathlib import Path\n"
        f"Path({str(canary)!r}).write_text('ran')\nprint('CHECKS_PASSED')\n"
    )
    wrapper.chmod(0o700)
    original = load_bench(store, graded_run.bench_id).case_ids[0]

    def wrapped(case):
        phase = case.phase[0]
        criterion = phase.criterion[0]
        verifier = criterion.verifier.model_copy(update={"run": (str(wrapper), "{script}")})
        return replace_criteria(
            case, phase.name, criterion.model_copy(update={"verifier": verifier})
        )

    replacement = put_changed(store, original, wrapped)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    _, (regraded_id,) = regrade_run(store, graded_run.run_id, case=replacement)

    (result,) = [
        item for item in load_grading(store, regraded_id).criteria if item.source == "verifier"
    ]
    assert result.outcome == "error"
    assert not canary.exists()
