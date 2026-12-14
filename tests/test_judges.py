import json
import sys

import pytest

from conftest import HOST, citing_nothing, replace_criteria, with_rubrics
from dryheave.bench_models import PriceRate, PriceTable, ScoringConfig
from dryheave.benches import create_bench
from dryheave.cases import Rubric
from dryheave.grading import grade_run
from dryheave.integrity import load_grading
from dryheave.models import CommandSpec
from dryheave.role_models import RoleRecipe
from dryheave.runner import run_bench
from dryheave.runner_models import RunOptions


@pytest.mark.integration
def test_deterministic_criterion_named_judge_has_separate_artifacts(
    store, graded_benchmark, tmp_path
):
    case_id = graded_benchmark.cases[0]
    changed = with_rubrics(
        store,
        case_id,
        {"quality": "The implementation preserves the existing public interface."},
        lambda case: replace_criteria(
            case, "fix", case.phase[0].criterion[0].model_copy(update={"id": "judge"})
        ),
    )
    response = {
        "judgments": [
            {"criterion_id": "quality", "outcome": "pass", "rationale": "Interface preserved."}
        ]
    }
    script = tmp_path / "judge.py"
    script.write_text("print(" + repr(json.dumps(response)) + ")\n")
    scoring = ScoringConfig(
        judge=RoleRecipe(
            kind="json-command",
            isolation="trusted-native",
            command=CommandSpec(argv=(sys.executable, str(script))),
        )
    )
    summary = run_bench(
        store,
        create_bench(
            store,
            citing_nothing(
                graded_benchmark.model_copy(update={"cases": (changed,), "scoring": scoring})
            ),
        ),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    result = load_grading(store, grade_run(store, summary.run_id)[0])
    assert [(item.criterion_id, item.outcome) for item in result.criteria] == [
        ("judge", "pass"),
        ("quality", "pass"),
        ("code-quality", "error"),
        ("codebase-consistency", "error"),
        ("test-quality", "error"),
    ]
    assert [item.must for item in result.criteria[2:]] == [False, False, False]
    assert result.rubric_set == "default-v1"
    assert result.outcome == "pass"
    assert result.counted
    evidence = store.read_blobs(result.evidence_id)
    assert any("/criteria/judge/final/" in name for name in evidence)
    assert any("/judge/j-" in name for name in evidence)


@pytest.mark.integration
def test_partial_judge_response_retains_valid_judgment_and_spend(store, graded_benchmark, tmp_path):
    case_id = graded_benchmark.cases[0]
    changed = with_rubrics(
        store,
        case_id,
        {
            "quality": "The implementation should remain readable and concise.",
            "design": "The implementation should preserve the existing public interface.",
        },
    )
    response = {
        "judgments": [
            {
                "criterion_id": "quality",
                "outcome": "pass",
                "score": 0.8,
                "rationale": "The code uses a concise direct implementation.",
            }
        ],
        "usage": {
            "uncached_input": 100,
            "cache_read": 10,
            "cache_write": 0,
            "output": 50,
            "reasoning": 20,
            "provenance": "fixture response",
        },
        "observed_model": "fixture-model",
    }
    script = tmp_path / "judge.py"
    script.write_text(
        "import json,sys\nrequest=json.load(sys.stdin)\nassert request['criteria'][0]['criterion_id']=='quality'\nprint("
        + repr(json.dumps(response))
        + ")\n"
    )
    scoring = ScoringConfig(
        judge=RoleRecipe(
            kind="json-command",
            isolation="trusted-native",
            command=CommandSpec(argv=(sys.executable, str(script))),
        ),
        prices=PriceTable(
            version="fixture-v1",
            effective_date="2026-09-01",
            currency="USD",
            rates=(
                PriceRate(
                    model="fixture-model",
                    uncached_input=1.0,
                    cache_read=0.1,
                    cache_write=1.0,
                    output=2.0,
                ),
            ),
        ),
    )
    benchmark = graded_benchmark.model_copy(update={"cases": (changed,), "scoring": scoring})
    summary = run_bench(
        store,
        create_bench(store, benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    result = load_grading(store, grade_run(store, summary.run_id)[0])
    assert result.outcome_reason == "all_met"
    assert result.outcome == "pass"
    assert [(item.criterion_id, item.must) for item in result.criteria][1:] == [
        ("quality", False),
        ("design", False),
        ("code-quality", False),
        ("codebase-consistency", False),
        ("test-quality", False),
    ]
    assert [(item.criterion_id, item.outcome) for item in result.criteria] == [
        ("punctuation", "pass"),
        ("quality", "pass"),
        ("design", "error"),
        ("code-quality", "error"),
        ("codebase-consistency", "error"),
        ("test-quality", "error"),
    ]
    assert result.roles[2].known_cost == 201 / 1e6
    assert result.evidence_id
    assert result.criteria[1].evidence_hash
    assert "rationale" not in result.model_dump_json()


def test_codex_schema_requires_nullable_nested_fields_without_model_launch():
    from dryheave.judges import JudgeResponse
    from dryheave.role_schema import role_schema

    schema = role_schema(JudgeResponse)
    judgment = schema["$defs"]["Judgment"]
    assert set(judgment["required"]) == set(judgment["properties"])
    assert "score" in judgment["required"]
    usage = schema["$defs"]["TokenUsage"]
    assert set(usage["required"]) == set(usage["properties"])
    assert {"type": "null"} in judgment["properties"]["score"]["anyOf"]


@pytest.mark.integration
@pytest.mark.parametrize("invalid", [False, True])
def test_claude_judge_uses_structured_protocol_and_provider_usage(
    store, benchmark, tmp_path, invalid
):
    import threading
    import time

    from dryheave.drivers.artifacts import ArtifactWriter
    from dryheave.judges import JudgeInput, invoke_judge
    from dryheave.role_calls import CallContext
    from test_claude_role import FIXTURE, fake_executable, recipe_for

    payload = json.loads(FIXTURE.read_bytes())
    payload["structured_output"] = {
        "judgments": [
            {
                "criterion_id": "unknown" if invalid else "quality",
                "outcome": "pass",
                "score": 0.75,
                "rationale": "Synthetic rubric fixture.",
            },
        ],
    }
    recipe = recipe_for(fake_executable(tmp_path, payload))
    request = JudgeInput(
        opening_prompt="Review the greeting.",
        criteria=(Rubric(criterion_id="quality", rubric="Preserve the public interface."),),
        files={"greet.py": "synthetic"},
        omitted_binary_files=(),
    )
    context = CallContext(
        call_id="judge-call",
        index=0,
        deadline=time.monotonic() + 3,
        cancelled=threading.Event(),
        inherited={"CLAUDE_CODE_OAUTH_TOKEN": "synthetic-offline-value"},
        on_identities=lambda _identities: None,
        runtime_root=tmp_path / "runtime",
    )
    call, results, judgments = invoke_judge(
        recipe, request, ArtifactWriter(tmp_path / "evidence", 1000000), context
    )
    assert call.status == ("failed" if invalid else "completed")
    assert call.usage.output == 12
    assert call.observed_model == "claude-haiku-4-5-20251001"
    assert call.observed_effort is None
    assert call.cleanup.known_writers_stopped
    assert results[0].outcome == ("error" if invalid else "pass")
    assert [(item.criterion_id, item.rationale) for item in judgments] == (
        [] if invalid else [("quality", "Synthetic rubric fixture.")]
    )


@pytest.mark.integration
@pytest.mark.parametrize("completed,pending", [(False, True), (True, False), (True, True)])
def test_unfinished_grading_and_export_reconstruct_durable_judge_spend(
    store, graded_benchmark, tmp_path, monkeypatch, completed, pending
):
    from dryheave.bundles import export_bundle, import_bundle
    from dryheave.reports import report_run
    from dryheave.role_models import RoleCall
    from dryheave.storage import ObjectStore

    summary = run_bench(
        store,
        create_bench(store, graded_benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    active = []

    def interrupt(execution, state, *_args, **_kwargs):
        if completed:
            call = RoleCall(call_id="completed-judge", role="judge", status="intent")
            execution.evidence(state, "judge-intent", call)
            execution.evidence(
                state,
                "judge-result",
                call.model_copy(
                    update={
                        "status": "completed",
                        "cost": 0.25,
                    }
                ),
            )
        if pending:
            execution.evidence(
                state,
                "judge-intent",
                RoleCall(call_id="pending-judge", role="judge", status="intent"),
            )
        active.append(report_run(store, summary.run_id))
        raise KeyboardInterrupt

    monkeypatch.setattr("dryheave.grading._grade", interrupt)
    with pytest.raises(KeyboardInterrupt):
        grade_run(store, summary.run_id)
    report = report_run(store, summary.run_id)
    path = tmp_path / "pending.tar"
    export_bundle(store, summary.run_id, path)
    target = ObjectStore(tmp_path / "imported")
    portable = report_run(target, import_bundle(target, path).roots[0])
    for inspected in (*active, report, portable):
        attempt = inspected.attempts[0]
        assert attempt.result.phase == "checked"
        judge = attempt.roles[2]
        assert len(judge.records) == int(completed) + int(pending)
        assert sum(record.cost is None for record in judge.records) == int(pending)
        assert judge.known_cost == (0.25 if completed else None)
        assert inspected.groups[0].known_spend_by_currency == (
            {"UNSPECIFIED": 0.25} if completed else {}
        )
        assert inspected.groups[0].unknown_cost_records == int(pending)


@pytest.mark.integration
def test_judge_is_not_called_when_the_agent_accepted_no_prompt(store, graded_benchmark, tmp_path):
    case_id = graded_benchmark.cases[0]
    changed = with_rubrics(store, case_id, {"quality": "The code stays readable."})
    marker = tmp_path / "judge-called"
    script = tmp_path / "judge.py"
    script.write_text(f"import pathlib\npathlib.Path({str(marker)!r}).touch()\nprint('{{}}')\n")
    scoring = ScoringConfig(
        judge=RoleRecipe(
            kind="json-command",
            isolation="trusted-native",
            command=CommandSpec(argv=(sys.executable, str(script))),
        )
    )
    fixture = (graded_benchmark.fixture[0].model_copy(update={"state": "approval"}),)
    benchmark = graded_benchmark.model_copy(
        update={"cases": (changed,), "scoring": scoring, "fixture": fixture}
    )
    summary = run_bench(
        store,
        create_bench(store, benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    result = load_grading(store, grade_run(store, summary.run_id)[0])
    assert result.accepted_turns == 0
    assert (result.criteria[-1].outcome, result.criteria[-1].error) == (
        "not_run",
        "agent_accepted_no_prompt",
    )
    assert not marker.exists()


WORKSPACE = "/runs/r1/attempts/a1/workspace"


def native_blobs(*events: dict) -> dict[str, bytes]:
    from dryheave.serialization import canonical_json

    return {
        f"evidence/terminal/{len(events) - index:06d}-native-event.json": canonical_json(event)
        for index, event in enumerate(events)
    }


def tool_use(sequence: int, name: str, payload: dict) -> dict:
    return {
        "sequence": sequence,
        "kind": "tool",
        "data": {"type": "tool_use", "name": name, "input": payload},
    }


def test_transcript_orders_by_sequence_and_relativizes_paths():
    from dryheave.judges import judge_transcript
    from dryheave.role_models import DialogueMessage

    blobs = native_blobs(
        {"sequence": 1, "kind": "accepted", "text": f"Add a toggle to {WORKSPACE}/App/View.swift"},
        {"sequence": 0, "kind": "metadata", "data": {"model": "fixture"}},
        tool_use(
            2,
            "Edit",
            {"file_path": f"{WORKSPACE}/App/View.swift", "old_string": "a", "new_string": "b"},
        ),
        {
            "sequence": 3,
            "kind": "tool",
            "data": {"type": "tool_result", "content": "The file was updated."},
        },
        tool_use(4, "Bash", {"command": f"cat /Users/someone/.netrc && ls {WORKSPACE}"}),
        {
            "sequence": 5,
            "kind": "tool",
            "data": {
                "type": "function_call",
                "name": "shell",
                "arguments": '{"command": ["git", "status"]}',
            },
        },
        {"sequence": 6, "kind": "tool", "data": {"type": "function_call_output", "output": "ok"}},
        {"sequence": 7, "kind": "assistant", "text": "Added the toggle."},
    )
    dialogue = (DialogueMessage(role="user", text="unused fallback"),)
    transcript = judge_transcript(blobs, dialogue, (WORKSPACE,))
    assert [(entry.role, entry.text) for entry in transcript] == [
        ("user", "Add a toggle to App/View.swift"),
        ("action", 'Edit App/View.swift: {"new_string": "b", "old_string": "a"}'),
        ("action", 'Bash: {"command": "cat <host path> && ls ."}'),
        ("action", 'shell: {"command": ["git", "status"]}'),
        ("assistant", "Added the toggle."),
    ]


def test_transcript_from_events_matches_the_blob_projection_and_falls_back_to_dialogue():
    from dryheave.drivers.models import NativeEvent
    from dryheave.judges import judge_transcript, judge_transcript_from_events
    from dryheave.role_models import DialogueMessage

    records = (
        {"sequence": 2, "kind": "assistant", "text": f"Edited {WORKSPACE}/greet.py."},
        {"sequence": 1, "kind": "accepted", "text": "Fix the greeting."},
        tool_use(3, "Bash", {"command": f"python {WORKSPACE}/greet.py"}),
    )
    events = tuple(NativeEvent.model_validate(record) for record in records)
    dialogue = (DialogueMessage(role="user", text="Fix the greeting."),)
    transcript = judge_transcript_from_events(events, dialogue, (WORKSPACE,))
    assert transcript == judge_transcript(native_blobs(*records), dialogue, (WORKSPACE,))
    assert [(entry.role, entry.text) for entry in transcript] == [
        ("user", "Fix the greeting."),
        ("assistant", "Edited greet.py."),
        ("action", 'Bash: {"command": "python greet.py"}'),
    ]
    assert [
        (entry.role, entry.text)
        for entry in judge_transcript_from_events((), dialogue, (WORKSPACE,))
    ] == [("user", "Fix the greeting.")]


def test_transcript_bounds_action_excerpts_and_falls_back_to_dialogue():
    from dryheave.judges import ACTION_EXCERPT_CHARACTERS, judge_transcript
    from dryheave.role_models import DialogueMessage

    long = judge_transcript(
        native_blobs(tool_use(1, "Write", {"file_path": "notes.md", "content": "x" * 5000})),
        (),
        (),
    )
    assert long[0].text.startswith("Write notes.md: ")
    assert len(long[0].text) == len("Write notes.md: ") + ACTION_EXCERPT_CHARACTERS + 1
    dialogue = (
        DialogueMessage(role="user", text=f"Fix {WORKSPACE}/greet.py"),
        DialogueMessage(role="assistant", text="Done."),
    )
    assert [(entry.role, entry.text) for entry in judge_transcript({}, dialogue, (WORKSPACE,))] == [
        ("user", "Fix greet.py"),
        ("assistant", "Done."),
    ]


def test_transcript_truncation_keeps_messages_and_first_and_last_actions():
    from dryheave.judges import JudgeInput, TranscriptEntry, fit_transcript
    from dryheave.serialization import canonical_json

    transcript = (
        TranscriptEntry(role="user", text="Start"),
        *(
            TranscriptEntry(role="action", text=f"Read file-{index}.txt" + "y" * 200)
            for index in range(6)
        ),
        TranscriptEntry(role="assistant", text="Finished"),
    )
    request = JudgeInput(
        opening_prompt="Start",
        criteria=(),
        files={},
        omitted_binary_files=(),
        transcript=transcript,
    )
    assert fit_transcript(request, len(canonical_json(request))) == request
    smallest = request.model_copy(
        update={
            "transcript": (transcript[0], transcript[1], transcript[6], transcript[7]),
            "transcript_truncated": True,
        }
    )
    fitted = fit_transcript(request, len(canonical_json(smallest)))
    assert fitted == smallest
    three = fit_transcript(request, len(canonical_json(smallest)) + 250)
    assert [entry.text[:11] for entry in three.transcript] == [
        "Start",
        "Read file-0",
        "Read file-1",
        "Read file-5",
        "Finished",
    ]
    assert three.instruction.endswith("every message is still present.")


def test_transcript_emptied_to_fit_tells_the_judge_messages_were_omitted():
    from dryheave.judges import (
        EMPTIED_TRANSCRIPT_NOTE,
        JUDGE_INSTRUCTION,
        JudgeInput,
        TranscriptEntry,
        fit_transcript,
    )
    from dryheave.serialization import canonical_json

    request = JudgeInput(
        opening_prompt="Start",
        criteria=(),
        files={},
        omitted_binary_files=(),
        transcript=(
            TranscriptEntry(role="user", text="Start" + "m" * 400),
            TranscriptEntry(role="action", text="Read notes.md"),
            TranscriptEntry(role="assistant", text="Finished" + "m" * 400),
        ),
    )
    fitted = fit_transcript(request, len(canonical_json(request)) - 500)
    assert (fitted.transcript, fitted.transcript_truncated) == ((), True)
    assert fitted.instruction == JUDGE_INSTRUCTION + EMPTIED_TRANSCRIPT_NOTE


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("cd app\n/Users/someone/bin/run.sh", 'Bash: {"command": "cd app\\n<host path>"}'),
        (
            "docker run -v data:/var/lib/app image",
            'Bash: {"command": "docker run -v data:<host path> image"}',
        ),
        ("cc -I/usr/include/sdl main.c", 'Bash: {"command": "cc -I<host path> main.c"}'),
        ("ls src/lib/util.py", 'Bash: {"command": "ls src/lib/util.py"}'),
    ],
)
def test_transcript_redacts_host_paths_after_escapes_colons_and_include_flags(command, expected):
    from dryheave.judges import judge_transcript

    transcript = judge_transcript(native_blobs(tool_use(1, "Bash", {"command": command})), (), ())
    assert transcript[0].text == expected


def quality_case(store, graded_benchmark):
    case_id = graded_benchmark.cases[0]
    return with_rubrics(
        store,
        case_id,
        {"quality": "The greeting keeps its public interface."},
        skip_defaults=("test-quality",),
    )


def json_judge(tmp_path, response: dict) -> ScoringConfig:
    script = tmp_path / "judge.py"
    script.write_text(
        "import sys,pathlib\n"
        f"pathlib.Path({str(tmp_path / 'request.json')!r}).write_bytes(sys.stdin.buffer.read())\n"
        "print(" + repr(json.dumps(response)) + ")\n"
    )
    return ScoringConfig(
        judge=RoleRecipe(
            kind="json-command",
            isolation="trusted-native",
            command=CommandSpec(argv=(sys.executable, str(script))),
        )
    )


@pytest.mark.integration
def test_offline_grading_judges_rubrics_with_the_transcript(store, graded_benchmark, tmp_path):
    response = {
        "judgments": [
            {"criterion_id": "quality", "outcome": "pass", "rationale": "Interface preserved."},
            {
                "criterion_id": "code-quality",
                "outcome": "pass",
                "score": 0.9,
                "rationale": "Clean.",
            },
        ],
    }
    benchmark = graded_benchmark.model_copy(
        update={
            "cases": (quality_case(store, graded_benchmark),),
            "scoring": json_judge(tmp_path, response),
        }
    )
    summary = run_bench(
        store,
        create_bench(store, benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    result = load_grading(store, grade_run(store, summary.run_id)[0])
    assert result.other_problems == ()
    assert [(item.criterion_id, item.outcome) for item in result.criteria] == [
        ("punctuation", "pass"),
        ("quality", "pass"),
        ("code-quality", "pass"),
        ("codebase-consistency", "error"),
    ]
    assert [
        (item.criterion_id, item.score, item.observation, item.verdict)
        for item in result.criteria[1:3]
    ] == [
        ("quality", None, "", None),
        ("code-quality", 0.9, "", None),
    ]
    assert result.rubric_set == "default-v1"
    assert (result.outcome, result.counted) == ("pass", True)
    assert "rationale" not in result.model_dump_json()
    request = json.loads((tmp_path / "request.json").read_bytes())
    assert [item["criterion_id"] for item in request["criteria"]] == [
        "quality",
        "code-quality",
        "codebase-consistency",
    ]
    assert request["transcript"][:2] == [
        {"role": "user", "text": "Fix the greeting; ask me which punctuation."},
        {"role": "assistant", "text": "Which punctuation?"},
    ]
    assert request["transcript_truncated"] is False


@pytest.mark.integration
def test_judge_projection_truncates_actions_of_a_fixture_capture(store, graded_benchmark, tmp_path):
    from dryheave.cases import load_case
    from dryheave.judges import judge_projection
    from dryheave.runner import load_capture
    from dryheave.serialization import canonical_json

    benchmark = graded_benchmark.model_copy(
        update={
            "cases": (quality_case(store, graded_benchmark),),
            "scoring": json_judge(tmp_path, {"judgments": []}),
        }
    )
    summary = run_bench(
        store,
        create_bench(store, benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    capture_id = summary.pending_grading[0]
    capture = load_capture(store, capture_id)
    case = load_case(store, capture.case_id)
    workspace = summary.attempts[0].workspace
    files = store.read_evidence(capture_id).files | native_blobs(
        {"sequence": 1, "kind": "accepted", "text": "Fix the greeting."},
        *(
            tool_use(index + 2, "Read", {"file_path": f"{workspace}/greet.py", "offset": index})
            for index in range(8)
        ),
        {"sequence": 20, "kind": "assistant", "text": "Done."},
    )
    full = judge_projection(case, capture, files, roots=(workspace,))
    assert [entry.text for entry in full.transcript][1:3] == [
        'Read greet.py: {"offset": 0}',
        'Read greet.py: {"offset": 1}',
    ]
    limited = judge_projection(
        case, capture, files, roots=(workspace,), limit=len(canonical_json(full)) - 1
    )
    assert limited.transcript_truncated
    actions = [entry.text for entry in limited.transcript if entry.role == "action"]
    assert actions[0] == 'Read greet.py: {"offset": 0}'
    assert actions[-1] == 'Read greet.py: {"offset": 7}'
    assert len(actions) == 7
    assert [entry for entry in limited.transcript if entry.role != "action"] == [
        entry for entry in full.transcript if entry.role != "action"
    ]


@pytest.mark.integration
def test_resumed_grading_never_repeats_a_journaled_judge_call(
    store, graded_benchmark, tmp_path, monkeypatch
):
    from dryheave.journals import RunStore
    from dryheave.models import TrialStage
    from dryheave.role_models import RoleCall
    from dryheave.runner_state import ExecutionJournal

    benchmark = graded_benchmark.model_copy(
        update={
            "cases": (quality_case(store, graded_benchmark),),
            "scoring": json_judge(tmp_path, {"judgments": []}),
        }
    )
    summary = run_bench(
        store,
        create_bench(store, benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    with RunStore(store.root).open(summary.run_id) as journal:
        execution = ExecutionJournal(journal)
        state = execution.attempts[summary.attempts[0].attempt_id]
        for stage in (TrialStage.CHECKED, TrialStage.GRADING):
            state = state.model_copy(update={"stage": stage})
            execution.save(state)
        execution.record(state, "rubric-intent", {"criteria": ["quality"]})
        call = RoleCall(call_id="j-saved", role="judge", status="intent")
        execution.evidence(state, "judge-intent", call)
        execution.evidence(state, "judge-result", call.model_copy(update={"status": "completed"}))
    monkeypatch.setattr(
        "dryheave.grading.invoke_judge",
        lambda *_args: pytest.fail("A journaled judge call must not repeat."),
    )
    result = load_grading(store, grade_run(store, summary.run_id)[0])
    assert [(item.criterion_id, item.error) for item in result.criteria[1:]] == [
        ("quality", "interrupted_judge"),
        ("code-quality", "interrupted_judge"),
        ("codebase-consistency", "interrupted_judge"),
    ]


CRITERION = {
    "criterion_id": "comma",
    "user_knows": "Use a comma.",
    "pass_if": "greet('Ada') is 'Hello, Ada'.",
}


def criterion_request():
    from dryheave.judges import CriterionJudgeInput, JudgeCriterion

    return CriterionJudgeInput(
        opening_prompt="Fix the greeting.",
        context="The greeting is used in the welcome banner.",
        criteria=(JudgeCriterion(**CRITERION),),
        files={"greet.py": 'return "Hello, " + name'},
        omitted_binary_files=(),
    )


def criterion_context(tmp_path):
    import threading
    import time

    from dryheave.role_calls import CallContext

    return CallContext(
        call_id="criterion-call",
        index=0,
        deadline=time.monotonic() + 3,
        cancelled=threading.Event(),
        inherited={"CLAUDE_CODE_OAUTH_TOKEN": "synthetic-offline-value"},
        on_identities=lambda _identities: None,
        runtime_root=tmp_path / "runtime",
    )


@pytest.mark.integration
@pytest.mark.parametrize(
    ("judged", "expected"),
    [
        (
            {"criterion_id": "comma", "verdict": "met", "evidence": "greet.py:1"},
            ("completed", "met"),
        ),
        (
            {"criterion_id": "comma", "verdict": "unmet", "evidence": ""},
            ("completed", "unclear"),
        ),
        (
            {"criterion_id": "other", "verdict": "met", "evidence": "greet.py:1"},
            ("failed", None),
        ),
    ],
)
def test_claude_criterion_judge_uses_structured_judgments(tmp_path, judged, expected):
    from dryheave.drivers.artifacts import ArtifactWriter
    from dryheave.judges import invoke_criterion_judge
    from test_claude_role import FIXTURE, fake_executable, recipe_for

    payload = json.loads(FIXTURE.read_bytes())
    payload["structured_output"] = {
        "judgments": [judged | {"observation": "Running it prints Hello, Ada."}]
    }
    call, judgments = invoke_criterion_judge(
        recipe_for(fake_executable(tmp_path, payload)),
        criterion_request(),
        ArtifactWriter(tmp_path / "evidence", 1000000),
        criterion_context(tmp_path),
    )
    assert (call.status, judgments[0].verdict if judgments else None) == expected
    assert call.usage.output == 12


@pytest.mark.integration
def test_criterion_judge_request_carries_criteria_grader_context_and_files(tmp_path):
    from dryheave.drivers.artifacts import ArtifactWriter
    from dryheave.judges import invoke_criterion_judge

    response = {
        "judgments": [
            {
                "criterion_id": "comma",
                "verdict": "met",
                "observation": "Hello, Ada.",
                "evidence": "greet.py:1",
            }
        ]
    }
    scoring = json_judge(tmp_path, response)
    call, judgments = invoke_criterion_judge(
        scoring.judge,
        criterion_request(),
        ArtifactWriter(tmp_path / "evidence", 1000000),
        criterion_context(tmp_path),
    )
    assert (call.status, [item.verdict for item in judgments]) == ("completed", ["met"])
    request = json.loads((tmp_path / "request.json").read_bytes())
    assert request["criteria"] == [CRITERION]
    assert request["context"] == "The greeting is used in the welcome banner."
    assert request["files"] == {"greet.py": 'return "Hello, " + name'}
    assert "verdict met, unmet or unclear" in request["instruction"]


def test_the_criterion_judge_output_bound_grows_with_the_criterion_count():
    from dryheave.judges import (
        CRITERION_OUTPUT_BASE_BYTES,
        CRITERION_OUTPUT_BYTES,
        criterion_judge_recipe,
    )
    from dryheave.role_models import RoleBudget

    recipe = RoleRecipe(
        kind="json-command",
        isolation="trusted-native",
        command=CommandSpec(argv=(sys.executable, "-c", "pass")),
        budget=RoleBudget(max_output_bytes=65536),
    )
    assert criterion_judge_recipe(recipe, 2) == recipe
    grown = criterion_judge_recipe(recipe, 10)
    assert (
        grown.budget.max_output_bytes == CRITERION_OUTPUT_BASE_BYTES + 10 * CRITERION_OUTPUT_BYTES
    )
    assert criterion_judge_recipe(recipe, 1000).budget.max_output_bytes == 1024 * 1024


def done_check_values(**changes):
    from dryheave.judges import CriterionJudgment

    return {
        "done_check_id": "i-1",
        "turn": 1,
        "snapshot_digest": "s",
        "input_digest": "d",
        "status": "completed",
        "judgments": (
            CriterionJudgment(criterion_id="a", verdict="met", observation="", evidence="x"),
        ),
        "error": None,
    } | changes


@pytest.mark.parametrize(
    "changes",
    [
        {"input_digest": None},
        {"error": "late"},
        {"status": "unavailable"},
        {"status": "unavailable", "error": "judge_unavailable"},
    ],
)
def test_a_done_check_rejects_an_inconsistent_status(changes):
    from pydantic import ValidationError

    from dryheave.judges import DoneCheck

    with pytest.raises(ValidationError):
        DoneCheck(**done_check_values(**changes))


def test_an_unavailable_done_check_names_its_error_without_judgments():
    from dryheave.judges import DoneCheck

    done_check = DoneCheck(
        **done_check_values(
            status="unavailable", error="judge_unavailable", judgments=(), input_digest=None
        )
    )
    assert (done_check.status, done_check.error) == ("unavailable", "judge_unavailable")
