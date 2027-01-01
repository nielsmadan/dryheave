import pytest
from pydantic import ValidationError

from dryheave.result_models import CheckExecution, CriterionResult, verifier_verdict

MISSING = "expected_execution_evidence_missing"


def ran(returncode, process="exited", outcome="error", error=MISSING):
    return CheckExecution(
        outcome=outcome, returncode=returncode, process_outcome=process, error=error
    )


@pytest.mark.parametrize(
    "execution, verdict",
    [
        pytest.param(ran(0, outcome="pass", error=None), "met", id="met-marker"),
        pytest.param(ran(1, outcome="fail", error=None), "unmet", id="failure-marker"),
        pytest.param(ran(1), "unmet", id="crash"),
        pytest.param(ran(0), "unmet", id="exit-zero-without-marker"),
        pytest.param(ran(-11, error=None), "unmet", id="killed-by-signal"),
        pytest.param(ran(-9, "timeout"), "unmet", id="own-timeout"),
        pytest.param(ran(-9, "timeout", error=None), "unmet", id="own-timeout-after-marker"),
        pytest.param(ran(-9, "timeout", error="deadline_exhausted"), None, id="attempt-deadline"),
        pytest.param(ran(-9, "output_limit"), "unmet", id="output-limit"),
        pytest.param(ran(0, error="verifier_cleanup_failed"), None, id="cleanup-unconfirmed"),
        pytest.param(ran(1, error="hidden_verifier_changed"), None, id="hidden-inputs-changed"),
        pytest.param(CheckExecution(outcome="error", error="InputError"), None, id="not-launched"),
        pytest.param(CheckExecution(outcome="error", error="OSError"), None, id="restore-failed"),
        pytest.param(CheckExecution(outcome="not_run"), None, id="not-run"),
    ],
)
def test_verifier_verdict_reads_each_execution_state(execution, verdict):
    assert verifier_verdict(execution) == verdict


@pytest.mark.parametrize("outcome", ["error", "not_run"])
def test_a_criterion_verdict_requires_a_pass_or_fail_outcome(outcome):
    with pytest.raises(ValidationError, match="punctuation has a verdict without an outcome"):
        CriterionResult(
            criterion_id="punctuation",
            phase="fix",
            must=True,
            source="verifier",
            outcome=outcome,
            verdict="unmet",
        )


def test_stalled_calls_omitted_when_empty_and_preserved_when_present():
    from datetime import UTC, datetime

    from dryheave.drivers.models import StalledCall
    from dryheave.models import TokenUsage
    from dryheave.result_models import CheatCheck, Grading, RoleMetrics
    from dryheave.serialization import canonical_json

    tokens = TokenUsage(provenance="fixture")
    roles = tuple(
        RoleMetrics(role=role, records=(), known_tokens=tokens, coverage="unknown", reasons=("x",))
        for role in ("agent", "simulated_user", "judge")
    )
    base = Grading(
        run_id="a" * 32,
        bench_id="b" * 64,
        trial_id="t1",
        attempt_id="att1",
        capture_id=None,
        case_id="c" * 64,
        profile_id="d" * 64,
        simulated_user_id="e" * 64,
        scoring_id="f" * 64,
        criteria_id=None,
        variant="base",
        repetition=1,
        seed=1,
        mode="offline-fixture",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        phase="finished",
        cheat_check=CheatCheck(
            input_integrity="verified",
            capture_integrity="verified",
            cleanup="stopped",
            capture_complete=True,
            coverage=(),
        ),
        not_counted_reasons=("not_scored",),
        stop_reason="timeout",
        agent_observation="timeout",
        roles=roles,
    )
    raw_bytes = canonical_json(base)
    assert b"stalled_calls" not in raw_bytes
    assert canonical_json(Grading.model_validate_json(raw_bytes)) == raw_bytes

    stalled = StalledCall(
        tool_call_id="u1",
        tool_name="Bash",
        command="pytest -q",
        thread_id="sub-1",
        parent_thread_id="root",
        agent_kind="subagent",
        agent_name="reviewer",
        agent_type="code-reviewer",
        status="open",
        reported_after_seconds=600.0,
        duration_seconds=900.0,
        at_timeout=True,
    )
    with_stall = base.model_copy(update={"stalled_calls": (stalled,)})
    assert (with_stall.outcome, with_stall.counted, with_stall.not_counted_reasons) == (
        base.outcome,
        base.counted,
        base.not_counted_reasons,
    )
    reloaded = Grading.model_validate_json(canonical_json(with_stall))
    assert reloaded.stalled_calls == (stalled,)


def test_captured_attempt_omits_empty_stalled_calls_and_loads_legacy_bytes():
    from datetime import UTC, datetime

    from dryheave.drivers.models import CleanupReport, UsageObservation
    from dryheave.runner_models import CapturedAttempt
    from dryheave.saved_files_models import SavedFiles
    from dryheave.serialization import canonical_json

    capture = CapturedAttempt(
        run_id="a" * 32,
        bench_id="b" * 64,
        trial_id="t1",
        attempt_id="att1",
        case_id="c" * 64,
        profile_id="d" * 64,
        voice_id="e" * 64,
        simulated_user_id="f" * 64,
        scoring_id="0" * 64,
        mode="offline-fixture",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        captured_at=datetime(2026, 1, 1, tzinfo=UTC),
        agent_seconds=1.0,
        stop_reason="completed",
        last_observation=None,
        accepted_turns=1,
        delivery_attempts=1,
        dialogue=(),
        launch_plan=None,
        launch=None,
        cleanup=CleanupReport(terminal_closed=True, known_writers_stopped=True),
        usage=UsageObservation(
            records=(), unattributed=(), session_graph={}, missing_session_usage=()
        ),
        role_calls=(),
        workspace=SavedFiles(complete=True, git_complete=True),
        evidence_files={},
    )
    raw = canonical_json(capture)
    assert b"stalled_calls" not in raw
    assert canonical_json(CapturedAttempt.model_validate_json(raw)) == raw
