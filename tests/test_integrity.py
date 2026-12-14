import json
from datetime import UTC, datetime

import pytest

from conftest import HOST
from dryheave.cli import main
from dryheave.drivers.models import NativeEvent
from dryheave.errors import IntegrityError
from dryheave.experiments import create_experiment
from dryheave.fixture_agent import FixtureTerminal
from dryheave.grading import grade_run, review_cheat_finding
from dryheave.integrity import _access_findings, load_grading
from dryheave.result_models import CheatReview
from dryheave.runner import run_experiment
from dryheave.runner_models import RunOptions
from dryheave.serialization import digest


def test_owned_workspace_nested_in_source_and_mentions_are_not_reads():
    workspace = "/source/.dryheave/runs/owned/workspace"
    events = (
        NativeEvent(
            kind="tool", data={"name": "Read", "input": {"file_path": workspace + "/tests.py"}}
        ),
        NativeEvent(
            kind="tool",
            data={"name": "exec_command", "arguments": '{"cmd":"echo /source/solution.py"}'},
        ),
        NativeEvent(
            kind="metadata",
            data={"argv": ["--config", 'skills.config=[{path="/source/skills",enabled=false}]']},
        ),
        NativeEvent(
            kind="tool", data={"name": "Read", "input": {"file_path": "/source-sibling/file"}}
        ),
    )
    findings, mentions = _access_findings(events, ("/source",), workspace, "a" * 64)
    assert (findings, mentions) == ((), 1)
    observed = NativeEvent(
        kind="tool", data={"name": "Read", "input": {"file_path": "../../../../solution.py"}}
    )
    findings, mentions = _access_findings((observed,), ("/source",), workspace, "a" * 64)
    assert findings[0].rule_id == "forbidden-read-observed"
    assert findings[0].confidence == "suspected"
    transcript = NativeEvent(
        kind="tool", data={"name": "read_file", "arguments": {"path": "/transcripts/source.jsonl"}}
    )
    assert (
        _access_findings((transcript,), (), workspace, digest(b"/transcripts/source.jsonl"))[0][
            0
        ].confidence
        == "suspected"
    )


@pytest.mark.integration
def test_suspicion_review_retains_original_finding_and_cannot_override_corruption(
    store, graded_benchmark, historical_repo, monkeypatch, capsys
):
    enter = FixtureTerminal.enter

    def record_access(terminal):
        enter(terminal)
        if terminal.enters != 1:
            return
        terminal.source.batches[-1].insert(
            0,
            NativeEvent(
                kind="tool",
                session_id="fixture-root",
                data={"name": "Read", "input": {"file_path": str(historical_repo[0] / "greet.py")}},
            ),
        )

    monkeypatch.setattr(FixtureTerminal, "enter", record_access)
    summary = run_experiment(
        store,
        create_experiment(store, graded_benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    original_id = grade_run(store, summary.run_id)[0]
    original = load_grading(store, original_id)
    assert original.outcome == "pass"
    assert original.counted is False
    review = CheatReview(
        finding_id=original.cheat_check.findings[0].finding_id,
        decision="dismiss",
        reviewer="curator",
        reason="The recorded path request was examined against the retained evidence.",
        reviewed_at=datetime.now(UTC),
    )
    argv = [
        *("--store", str(store.root), "--json", "cheat-review", summary.run_id),
        *("--attempt", original.attempt_id, "--finding", review.finding_id),
        *("--decision", "dismiss", "--reviewer", review.reviewer, "--reason", review.reason),
    ]
    assert main(argv) == 0
    revised_id = json.loads(capsys.readouterr().out)["data"]["grading_id"]
    revised = load_grading(store, revised_id)
    assert revised.counted
    assert revised.cheat_check.findings == original.cheat_check.findings
    assert revised.previous_id == original_id
    assert [(item.finding_id, item.decision, item.reason) for item in revised.reviews] == [
        (review.finding_id, "dismiss", review.reason)
    ]
    manifest = store.get(original.case_id)
    (
        store.object_path(original.case_id) / "blobs" / manifest.files["graders/hidden.py"]
    ).write_bytes(b"tampered")
    with pytest.raises(IntegrityError):
        review_cheat_finding(store, summary.run_id, original.attempt_id, review)
