import hashlib
import json
import shutil
import signal
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import (
    HOST,
    broken_then_fixed,
    done_check_benchmark,
    put_changed,
    replace_criteria,
    with_section,
)
from dryheave import transcript_cli
from dryheave.benches import create_bench
from dryheave.cases import load_frozen_case
from dryheave.cli import main
from dryheave.errors import CancelledError, InputError, IntegrityError, LockBusyError, NotFoundError
from dryheave.journals import RunStore
from dryheave.judges import (
    CriterionJudgeInput,
    CriterionJudgeResponse,
    CriterionJudgment,
    JudgeCriterion,
)
from dryheave.models import ObjectKind
from dryheave.replay import (
    ReplayOutput,
    ReplayOverrides,
    ReplayRoles,
    StoredCall,
    _judgment_lines,
    _old_output,
    _prepare,
    _roles,
    _selected,
    done_check_judge_request,
    render_replay,
    replay_attempt,
    simulated_user_request,
    stored_call,
)
from dryheave.role_calls import simulated_user_projection
from dryheave.role_models import NudgedCriterion, RoleCall
from dryheave.runner import run_bench
from dryheave.runner_models import RunOptions
from dryheave.runner_state import ExecutionJournal
from dryheave.voices import Voice, load_frozen_voice

VOICE = Voice(
    name="terse",
    instructions="Answer in as few words as possible.",
    disclosure_policy="Share what the user knows only when asked.",
    unknown_answer_policy="Say you do not know.",
    reviewed_agent_safe=True,
    safety_review="Hand-written test voice.",
)


def tree(root):
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file() and not path.is_symlink()
    }


def attempt(store, run_id):
    execution = ExecutionJournal(RunStore(store.root).inspect(run_id))
    (state,) = execution.attempts.values()
    return execution, state


def test_replay_resends_every_simulated_user_call_with_the_overridden_voice(
    store, graded_run, tmp_path
):
    voice_id = store.put(ObjectKind.VOICE, VOICE)
    _, state = attempt(store, graded_run.run_id)
    before = tree(store.root)
    report = replay_attempt(
        store,
        graded_run.run_id,
        state.attempt_id,
        call_id=None,
        overrides=ReplayOverrides(voice_id=voice_id, voice=load_frozen_voice(store, voice_id)),
        out=tmp_path / "replay",
        inherited={},
    )
    assert tree(store.root) == before
    assert [item.call_id for item in report.calls] == [call.call_id for call in state.calls]
    first, second = report.calls
    assert (first.source, first.old.decision.text, first.new.decision.text) == (
        "store",
        "Use a comma after Hello.",
        "Use a comma after Hello.",
    )
    assert (second.old.decision.action, second.new.decision.action) == ("stop", "stop")
    sent = json.loads(
        (tmp_path / "replay" / first.call_id / "simulated-user" / "000001-request.json").read_text()
    )
    assert sent["voice"]["instructions"] == VOICE.instructions
    assert sent["dialogue"][-1] == {"role": "assistant", "text": "Which punctuation?"}
    saved = json.loads((tmp_path / "replay" / "replay.json").read_text())
    assert (saved["voice_id"], len(saved["calls"])) == (voice_id, 2)


def test_replay_reads_the_capture_when_the_run_directory_lost_its_requests(
    store, graded_run, tmp_path
):
    _, state = attempt(store, graded_run.run_id)
    shutil.rmtree(
        store.root / "runs" / graded_run.run_id / "attempts" / state.attempt_id / "simulated-user"
    )
    report = replay_attempt(
        store,
        graded_run.run_id,
        state.attempt_id,
        call_id=state.calls[0].call_id,
        overrides=ReplayOverrides(),
        out=tmp_path / "replay",
        inherited={},
    )
    (call,) = report.calls
    assert (call.source, call.new.status) == ("store", "completed")


def test_a_call_with_no_stored_request_anywhere_is_refused(store, graded_run):
    execution, state = attempt(store, graded_run.run_id)
    shutil.rmtree(
        store.root / "runs" / graded_run.run_id / "attempts" / state.attempt_id / "simulated-user"
    )
    detached = state.model_copy(update={"capture_id": None})
    with pytest.raises(InputError, match="No stored request for call c-"):
        stored_call(store, execution, detached, state.calls[0])


def test_the_run_directory_supplies_requests_for_an_uncaptured_attempt(store, graded_run):
    execution, state = attempt(store, graded_run.run_id)
    detached = state.model_copy(update={"capture_id": None})
    stored = stored_call(store, execution, detached, state.calls[1])
    assert (stored.source, stored.index, stored.role) == ("run", 1, "simulated_user")


def test_replay_refuses_unknown_calls_and_outputs_inside_the_store_or_taken(
    store, graded_run, tmp_path
):
    _, state = attempt(store, graded_run.run_id)

    def replay(**changes):
        arguments = {
            "call_id": state.calls[0].call_id,
            "overrides": ReplayOverrides(),
            "out": tmp_path / "fresh",
            "inherited": {},
        } | changes
        return replay_attempt(store, graded_run.run_id, state.attempt_id, **arguments)

    with pytest.raises(NotFoundError, match="no simulated user or done-check judge call c-missing"):
        replay(call_id="c-missing")
    with pytest.raises(InputError, match="outside the store"):
        replay(out=store.root / "replay")
    (tmp_path / "taken").mkdir()
    with pytest.raises(InputError, match="already exists"):
        replay(out=tmp_path / "taken")
    assert not (tmp_path / "fresh").exists()


def test_a_replacement_case_rewrites_the_simulated_user_criteria_and_nudges(
    store, graded_benchmark
):
    frozen = load_frozen_case(store, graded_benchmark.cases[0])
    case = frozen.case
    request = simulated_user_projection(
        case,
        load_frozen_voice(store, frozen.voice_id),
        (),
        3,
        nudges=(
            NudgedCriterion(criterion_id="punctuation", user_knows="old text", outcome="not met"),
        ),
    )
    punctuation = (
        case.phase[0]
        .criterion[0]
        .model_copy(update={"user_knows": "Put a comma right after Hello."})
    )
    changed = with_section(
        replace_criteria(case, "fix", punctuation), "start", opening_prompt="Greet well."
    )
    rebuilt = simulated_user_request(request, ReplayOverrides(case=changed), 128 * 1024)
    assert rebuilt.opening_prompt == "Greet well."
    assert [(item.criterion_id, item.user_knows) for item in rebuilt.criteria] == [
        ("punctuation", "Put a comma right after Hello.")
    ]
    assert [(item.user_knows, item.outcome) for item in rebuilt.nudges] == [
        ("Put a comma right after Hello.", "not met")
    ]
    with pytest.raises(InputError, match="has no criterion punctuation"):
        simulated_user_request(request, ReplayOverrides(case=replace_criteria(case, "fix")), 131072)


def test_a_replacement_case_gives_the_done_check_judge_the_new_pass_if_and_context(
    store, graded_benchmark
):
    case = load_frozen_case(store, graded_benchmark.cases[0]).case
    request = CriterionJudgeInput(
        opening_prompt=case.start.opening_prompt,
        criteria=(
            JudgeCriterion.model_validate(
                {"criterion_id": "punctuation", "user_knows": "old", "pass_if": "old check"}
            ),
        ),
        files={"greet.py": "def greet(name):\n"},
        omitted_binary_files=(),
    )
    punctuation = (
        case.phase[0]
        .criterion[0]
        .model_copy(update={"pass_if": "greet('A') returns 'Hello, A'.", "verifier": None})
    )
    changed = with_section(
        replace_criteria(case, "fix", punctuation),
        "graders",
        context="The greeting appears in the banner.",
    )
    rebuilt = done_check_judge_request(request, ReplayOverrides(case=changed), 65536)
    assert [(item.criterion_id, item.pass_if) for item in rebuilt.criteria] == [
        ("punctuation", "greet('A') returns 'Hello, A'.")
    ]
    assert rebuilt.context == "The greeting appears in the banner."
    assert rebuilt.files == request.files


def test_replay_cli_shows_old_output_next_to_new(store, graded_run, tmp_path, capsys):
    _, state = attempt(store, graded_run.run_id)
    prefix = [
        "--store",
        str(store.root),
        "replay",
        graded_run.run_id,
        "--attempt",
        state.attempt_id,
    ]
    assert main(prefix) == 2
    assert "one of the arguments --call --all-simulated-user is required" in (
        capsys.readouterr().err
    )
    voice_id = store.put(ObjectKind.VOICE, VOICE)
    store.set_alias("voice/terse", voice_id)
    chosen = ["--all-simulated-user", "--voice", "terse", "--out", str(tmp_path / "out")]
    assert main([*prefix, *chosen]) == 0
    printed = capsys.readouterr().out
    assert f"Voice: {voice_id}\n" in printed
    first = state.calls[0].call_id
    assert f"simulated user call {first} (request from store)\n    old:\n      reply\n" in printed
    assert printed.count("        Use a comma after Hello.") == 2
    assert f"Output: {(tmp_path / 'out').resolve()}" in printed


@pytest.mark.integration
def test_replaying_a_done_check_sends_the_new_check_and_reports_a_failed_resend(
    store, graded_benchmark, tmp_path
):
    draft, done_check_judge = done_check_benchmark(store, graded_benchmark, tmp_path)
    result = run_bench(
        store,
        create_bench(store, broken_then_fixed(draft)),
        options=RunOptions(mode="offline-fixture", follow_ups=True),
        host=HOST,
    )
    _, state = attempt(store, result.run_id)
    judge = next(call for call in state.calls if call.role == "judge")
    changed = put_changed(
        store,
        draft.cases[0],
        lambda case: replace_criteria(
            case,
            "fix",
            *(
                item.model_copy(update={"pass_if": "greet keeps one parameter called name."})
                if item.id == "interface"
                else item
                for item in case.phase[0].criterion
            ),
        ),
    )
    before = tree(store.root / "runs" / result.run_id)
    sent = len(list(done_check_judge.glob("request-*.json")))
    report = replay_attempt(
        store,
        result.run_id,
        state.attempt_id,
        call_id=judge.call_id,
        overrides=ReplayOverrides(case_id=changed, case=load_frozen_case(store, changed).case),
        out=tmp_path / "inspect",
        inherited={},
    )
    assert tree(store.root / "runs" / result.run_id) == before
    (call,) = report.calls
    assert (call.role, call.new.status) == ("done_check_judge", "completed")
    assert [(item.criterion_id, item.verdict) for item in call.old.judgments] == [
        ("interface", "met")
    ]
    printed = render_replay(report)
    assert f"done-check judge call {judge.call_id} (request from store)" in printed
    assert "        interface: met — Reads well." in printed
    resent = json.loads((done_check_judge / f"request-{sent}.json").read_text())
    assert resent["criteria"] == [
        {
            "criterion_id": "interface",
            "user_knows": "Keep greet's public interface.",
            "pass_if": "greet keeps one parameter called name.",
        }
    ]

    (done_check_judge / "outcomes.json").write_text(json.dumps(["broken"]))
    failed = replay_attempt(
        store,
        result.run_id,
        state.attempt_id,
        call_id=judge.call_id,
        overrides=ReplayOverrides(),
        out=tmp_path / "broken",
        inherited={},
    )
    (call,) = failed.calls
    assert (call.new.status, call.new.error, call.new.judgments) == ("failed", "InputError", ())


def test_a_cancelled_replay_stops_with_the_cancelled_error_and_writes_no_report(
    store, graded_run, tmp_path, monkeypatch
):
    _, state = attempt(store, graded_run.run_id)
    sent = []
    before = signal.getsignal(signal.SIGTERM)

    def fake(recipe, request, artifacts, context):
        sent.append(context.call_id)
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        assert context.cancelled.is_set()
        return state.calls[0].model_copy(update={"call_id": context.call_id})

    monkeypatch.setattr("dryheave.replay.invoke_role", fake)
    out = tmp_path / "replay"
    with pytest.raises(CancelledError):
        replay_attempt(
            store,
            graded_run.run_id,
            state.attempt_id,
            call_id=None,
            overrides=ReplayOverrides(),
            out=out,
            inherited={},
        )
    assert len(sent) == 1
    assert not (out / "replay.json").exists()
    assert signal.getsignal(signal.SIGTERM) is before


def test_the_old_done_check_judge_output_applies_the_same_settling_as_the_run():
    response = CriterionJudgeResponse(
        judgments=(
            CriterionJudgment(
                criterion_id="punctuation", verdict="met", observation="ok", evidence=""
            ),
        )
    )
    stored = StoredCall(
        call=RoleCall(call_id="j-old", role="judge", status="completed"),
        role="done_check_judge",
        index=0,
        source="store",
        files={"000001-response.json": response.model_dump_json().encode()},
    )
    assert [item.verdict for item in _old_output(stored).judgments] == ["unclear"]


def test_a_busy_native_lock_leaves_no_output_directory_behind(store, graded_run, tmp_path):
    _, state = attempt(store, graded_run.run_id)
    with store.native_lock(), pytest.raises(LockBusyError):
        replay_attempt(
            store,
            graded_run.run_id,
            state.attempt_id,
            call_id=state.calls[0].call_id,
            overrides=ReplayOverrides(),
            out=tmp_path / "replay",
            inherited={},
        )
    assert not (tmp_path / "replay").exists()


def test_a_corrupt_capture_blob_is_not_replaced_by_the_run_directory_copy(store, graded_run):
    execution, state = attempt(store, graded_run.run_id)
    blobs = store.object_path(state.capture_id) / "blobs"
    for blob in blobs.iterdir():
        blob.write_bytes(b"{}")
    with pytest.raises(IntegrityError, match="hash mismatch"):
        stored_call(store, execution, state, state.calls[0])


def test_done_check_judge_calls_refuse_a_voice_and_a_missing_done_check_judge(store, graded_run):
    execution, state = attempt(store, graded_run.run_id)
    judge = RoleCall(call_id="j-x", role="judge", status="completed")
    held = state.model_copy(update={"calls": (*state.calls, judge)})
    voice = load_frozen_voice(store, store.put(ObjectKind.VOICE, VOICE))
    with pytest.raises(InputError, match="--voice applies to simulated user calls"):
        _selected(held, "j-x", ReplayOverrides(voice=voice))
    request = CriterionJudgeInput(
        opening_prompt="Fix it.",
        criteria=(
            JudgeCriterion.model_validate(
                {"criterion_id": "punctuation", "user_knows": "t", "pass_if": "c"}
            ),
        ),
        files={},
        omitted_binary_files=(),
    )
    stored = StoredCall(
        call=judge,
        role="done_check_judge",
        index=0,
        source="store",
        files={"000001-request.json": request.model_dump_json().encode()},
    )
    roles = replace(_roles(store, execution), done_check_judge=None)
    assert isinstance(roles, ReplayRoles)
    with pytest.raises(InputError, match="no done-check judge to replay"):
        _prepare(stored, roles, ReplayOverrides())


def test_an_attempt_without_simulated_user_calls_has_nothing_to_replay_in_bulk(store, graded_run):
    _, state = attempt(store, graded_run.run_id)
    with pytest.raises(InputError, match="made no simulated user calls"):
        _selected(state.model_copy(update={"calls": ()}), None, ReplayOverrides())


def test_replay_cli_resolves_a_replacement_case_and_a_workspace_voice(
    store, graded_run, graded_benchmark, tmp_path, capsys, monkeypatch
):
    _, state = attempt(store, graded_run.run_id)
    case_id = graded_benchmark.cases[0]
    prefix = [
        "--store",
        str(store.root),
        "replay",
        graded_run.run_id,
        "--attempt",
        state.attempt_id,
    ]
    assert (
        main(
            [
                *prefix,
                "--call",
                state.calls[0].call_id,
                "--case",
                case_id,
                "--out",
                str(tmp_path / "o"),
            ]
        )
        == 0
    )
    assert f"Case: {case_id}\n" in capsys.readouterr().out
    voice_id = store.put(ObjectKind.VOICE, VOICE)
    catalog = SimpleNamespace(voices={"mine": SimpleNamespace(name="mine", voice_id=voice_id)})
    monkeypatch.setattr("dryheave.transcript_cli.read_catalog", lambda _: catalog)
    workspace = SimpleNamespace(path=lambda _: tmp_path)
    assert transcript_cli._voice(store, workspace, "mine") == voice_id


@pytest.mark.integration
def test_replay_cli_defaults_its_output_to_the_workspace_replays_folder(
    store, graded_run, tmp_path, short_runtime, monkeypatch, capsys
):
    _, state = attempt(store, graded_run.run_id)
    workspace = tmp_path / "ws"
    assert main(["init", str(workspace), "--runtime-root", str(short_runtime), "--json"]) == 0
    capsys.readouterr()
    monkeypatch.chdir(workspace)
    prefix = [
        "--store",
        str(store.root),
        "replay",
        graded_run.run_id,
        "--attempt",
        state.attempt_id,
    ]
    assert main([*prefix, "--all-simulated-user", "--json"]) == 0
    output = Path(json.loads(capsys.readouterr().out)["data"]["out"])
    assert output.parent == (workspace / "replays").resolve()
    assert len(output.name) == 12
    assert "replays/" in (workspace / ".gitignore").read_text().splitlines()


def test_replay_cli_without_a_workspace_defaults_to_the_current_directory(
    store, graded_run, tmp_path, monkeypatch, capsys
):
    _, state = attempt(store, graded_run.run_id)
    monkeypatch.chdir(tmp_path)
    prefix = [
        "--store",
        str(store.root),
        "replay",
        graded_run.run_id,
        "--attempt",
        state.attempt_id,
    ]
    assert main([*prefix, "--all-simulated-user", "--json"]) == 0
    output = Path(json.loads(capsys.readouterr().out)["data"]["out"])
    assert output.parent == tmp_path.resolve()
    assert output.name.startswith("replay-")


def test_replayed_judgments_print_the_report_words_for_their_verdicts():
    output = ReplayOutput(
        status="completed",
        judgments=(
            CriterionJudgment(
                criterion_id="punctuation", verdict="unmet", observation="no period", evidence=""
            ),
        ),
    )
    assert _judgment_lines(output) == [
        "      completed",
        "        punctuation: not met — no period",
    ]
