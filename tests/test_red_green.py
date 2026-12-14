import io
import json
import os
import signal
import subprocess
import sys
import tarfile
import threading
from pathlib import Path

import psutil
import pytest

from conftest import GRADED_CASE, HOST, case_folder, fake_judge, write_case
from dryheave.bundles import export_bundle, import_bundle
from dryheave.case_file import AfterRunCriterion, AfterTheRun, Criterion, Phase
from dryheave.cases import check_case_folder, load_frozen_case
from dryheave.cli import main
from dryheave.drivers.models import CleanupReport, ProcessIdentity
from dryheave.errors import InputError, IntegrityError, LockBusyError
from dryheave.models import CommandSpec, ObjectKind
from dryheave.red_green import (
    case_name,
    check_red_green,
    freeze_case,
    load_case_red_green,
    load_red_green,
    red_green_alias,
    run_red_green,
)
from dryheave.red_green_models import (
    CriterionRedGreen,
    RedGreenEvidence,
    RedGreenRecord,
    criterion_status,
    red_green_flags,
    red_green_status,
)
from dryheave.red_green_recovery import (
    RedGreenOperation,
    RedGreenOwnership,
    reconcile_red_green,
)
from dryheave.role_models import RoleCall
from dryheave.serialization import canonical_json, digest, parse_model
from dryheave.storage import ObjectStore

RUBRIC = "The greeting reads naturally and the change stays small and focused."


def folder_for(  # noqa: PLR0913
    store,
    tmp_path: Path,
    case_id: str,
    *,
    name: str = "greeting",
    program: str | None = None,
    criteria: tuple[Criterion, ...] | None = None,
    after: tuple[AfterRunCriterion, ...] | None = None,
    solution: bool = True,
    setup: tuple[CommandSpec, ...] | None = None,
    files: dict[str, bytes] | None = None,
    context: str | None = None,
) -> Path:
    frozen = load_frozen_case(store, case_id)
    case = frozen.case
    updates = {}
    if criteria is not None:
        updates["phase"] = (Phase(name="fix", criterion=criteria),)
    if after is not None:
        updates["after_the_run"] = AfterTheRun(criterion=after)
    if setup is not None:
        updates["start"] = case.start.model_copy(update={"setup": setup})
    if context is not None:
        updates["graders"] = case.graders.model_copy(update={"context": context})
    case = case.model_copy(update=updates)
    written = sorted({item.id for phase in case.phase for item in phase.criterion})
    source = frozen.source.model_copy(update={"written_by_hand": tuple(written)})
    blobs = store.read_blobs(case_id) | (files or {})
    if program is not None:
        blobs["graders/hidden.py"] = program.encode()
    if not solution:
        blobs.pop("solution.patch", None)
    return write_case(tmp_path / "cases" / name, case, source, blobs)


def punctuation(store, case_id: str) -> Criterion:
    return load_frozen_case(store, case_id).case.phase[0].criterion[0]


def verified(store, case_id: str, criterion_id: str | None = None, **changes) -> Criterion:
    criterion = punctuation(store, case_id)
    verifier = criterion.verifier.model_copy(update=changes)
    return criterion.model_copy(update={"id": criterion_id or criterion.id, "verifier": verifier})


def judged(criterion_id: str) -> Criterion:
    return Criterion.model_validate(
        {
            "id": criterion_id,
            "user_knows": "Greet with a comma.",
            "pass_if": "Calling greet('Ada') returns 'Hello, Ada'.",
        }
    )


def red_green_objects(store):
    return [
        path.name
        for path in (store.root / "objects").iterdir()
        if store.get(path.name).kind == ObjectKind.RED_GREEN
    ]


def checked(store, tmp_path, case_id, **changes):
    folder = folder_for(store, tmp_path, case_id, **changes)
    return folder, load_red_green(store, run_red_green(store, folder, {}, inherited={}))


@pytest.mark.integration
def test_public_red_green_retains_red_failure_green_success_without_run(
    store, graded_benchmark, historical_repo, tmp_path, capsys
):
    folder = folder_for(store, tmp_path, graded_benchmark.cases[0])
    source = historical_repo[0]
    original = (source / "greet.py").read_bytes()
    common = ["--store", str(store.root), "--json"]
    assert main([*common, "case", "red-green", str(folder)]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    identifier = data["id"]
    record = load_red_green(store, identifier)
    repository = load_frozen_case(store, graded_benchmark.cases[0]).source.repository
    assert (record.case_name, record.repository_id) == ("greeting", repository)
    assert record.status == "passed"
    assert data["flagged"] == []
    assert data["alias"] == "red-green/greeting"
    assert store.resolve("red-green/greeting") == identifier
    assert data["next"].endswith(f"every criterion behaves; freeze it with case freeze {folder}.")
    result = record.criteria[0]
    assert (result.criterion_id, result.phase, result.must) == ("punctuation", "fix", True)
    assert (result.red, result.green) == ("unmet", "met")
    assert record.judge_calls == ()
    assert result.red_execution.outcome == "fail"
    assert result.green_execution.outcome == "pass"
    assert result.red_execution.execution_observed
    assert result.green_execution.execution_observed
    assert (source / "greet.py").read_bytes() == original
    assert not (store.root / "runs").exists()
    path = next(
        name
        for name in store.get(record.evidence_id).files
        if "/red/" in name and name.endswith("stdout.bin")
    )
    assert (
        main(
            [*common, "case", "red-green", "--show", identifier, "--evidence", path, "--limit", "8"]
        )
        == 0
    )
    shown = json.loads(capsys.readouterr().out)["data"]
    assert path in shown["evidence_files"]
    evidence = shown["evidence"]
    assert evidence["text"] == "GREETING"
    assert evidence["next_offset"] == 8
    assert evidence["truncated"] is True
    assert store.get(identifier).references == (repository,)
    assert list(store.get(identifier).files) == ["cleanup.json"]
    assert store.get(record.evidence_id).kind == ObjectKind.RED_GREEN_EVIDENCE


@pytest.mark.integration
@pytest.mark.parametrize(
    "program",
    [
        "raise RuntimeError('broken runtime')\n",
        "import nonexistent_red_green_dependency\n",
        "invalid python syntax\n",
        "print('no actual checks')\n",
        "print('PRIVATE_VERIFIER_SENTINEL'); raise SystemExit(1)\n",
    ],
)
def test_runtime_and_unobserved_execution_errors_do_not_pass(
    store, graded_benchmark, tmp_path, program
):
    _, record = checked(store, tmp_path, graded_benchmark.cases[0], program=program)
    assert record.status == "unavailable"
    assert (record.criteria[0].red, record.criteria[0].flags) == ("unclear", ())
    result = record.criteria[0]
    assert result.red_execution.outcome == "error"
    assert result.green_execution.outcome == "error"
    assert result.red_execution.error == "expected_execution_evidence_missing"


@pytest.mark.integration
def test_an_unavailable_check_names_the_criteria_and_where_their_errors_are(
    store, graded_benchmark, tmp_path, capsys
):
    folder = folder_for(store, tmp_path, graded_benchmark.cases[0], program="print('no checks')\n")
    assert main(["--store", str(store.root), "--json", "case", "red-green", str(folder)]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert (data["red_green"]["status"], data["flagged"]) == ("unavailable", [])
    assert "no verdict on a side for punctuation" in data["next"]
    assert "criteria[].{red,green}_execution.error" in data["next"]
    assert "exit nonzero" in data["next"]


@pytest.mark.integration
def test_passing_red_fails_the_check(store, graded_benchmark, tmp_path):
    _, record = checked(
        store,
        tmp_path,
        graded_benchmark.cases[0],
        program="print('PRIVATE_VERIFIER_SENTINEL')\n",
    )
    assert record.status == "failed"
    assert record.criteria[0].flags == ("met_on_red",)
    assert record.criteria[0].red_execution.outcome == "pass"
    assert record.criteria[0].green_execution.outcome == "pass"


@pytest.mark.integration
def test_failing_green_flags_the_verifier_criterion(store, graded_benchmark, tmp_path):
    _, record = checked(
        store,
        tmp_path,
        graded_benchmark.cases[0],
        program="print('GREETING_ASSERTION_FAILED'); raise SystemExit(1)\n",
    )
    assert record.status == "failed"
    assert (record.criteria[0].red, record.criteria[0].green) == ("unmet", "unmet")
    assert [(item.criterion_id, item.flags) for item in record.flagged] == [
        ("punctuation", ("unmet_on_green",))
    ]


@pytest.mark.integration
def test_direct_executable_hidden_entrypoint_is_trusted(store, graded_benchmark, tmp_path):
    case_id = graded_benchmark.cases[0]
    program = f"#!{sys.executable}\n" + store.read_blob(case_id, "graders/hidden.py").decode()
    criterion = verified(store, case_id, run=("{script}",))
    _, record = checked(store, tmp_path, case_id, program=program, criteria=(criterion,))
    assert record.status == "passed"


@pytest.mark.integration
def test_single_byte_markers_check_freeze_and_grade_with_retained_metadata(
    store, graded_benchmark, tmp_path
):
    from dryheave.benches import create_bench
    from dryheave.grading import grade_run
    from dryheave.integrity import load_grading
    from dryheave.runner import run_bench
    from dryheave.runner_models import RunOptions

    case_id = graded_benchmark.cases[0]
    criterion = verified(store, case_id, pass_marker="P", fail_marker="F")  # noqa: S106
    folder = folder_for(
        store,
        tmp_path,
        case_id,
        program=(
            "import runpy, sys\n"
            "greet = runpy.run_path('greet.py')['greet']\n"
            "passed = greet('Niels') == 'Hello, Niels' and greet('') == 'Hello, '\n"
            "sys.stdout.write('P' if passed else 'F')\n"
            "raise SystemExit(0 if passed else 1)\n"
        ),
        criteria=(criterion,),
    )
    identifier = run_red_green(store, folder, {}, inherited={})
    record = load_red_green(store, identifier)
    assert record.status == "passed"
    for side, outcome in (("red", "fail"), ("green", "pass")):
        execution = getattr(record.criteria[0], side + "_execution")
        assert execution.outcome == outcome
        assert execution.process_outcome == "exited"
        assert execution.execution_observed
        assert execution.error is None
    for side, marker in (("red", b"F"), ("green", b"P")):
        stdout = next(
            name
            for name in store.get(record.evidence_id).files
            if f"/{side}/" in name and name.endswith("stdout.bin")
        )
        assert store.read_blob(record.evidence_id, stdout) == marker
    frozen = freeze_case(store, folder, {}, name="greeting")
    assert load_frozen_case(store, frozen).red_green_id == identifier
    summary = run_bench(
        store,
        create_bench(store, graded_benchmark.model_copy(update={"cases": (frozen,)})),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    result = load_grading(store, grade_run(store, summary.run_id)[0])
    assert result.outcome == "pass"
    assert result.counted
    check = result.criteria[0]
    assert check.execution.outcome == "pass"
    assert check.execution.stdout_sha256 == digest(b"P")
    assert check.red_green == "passed"


@pytest.mark.integration
def test_timeout_is_a_retained_error_and_stops_verifier(store, graded_benchmark, tmp_path):
    case_id = graded_benchmark.cases[0]
    _, record = checked(
        store,
        tmp_path,
        case_id,
        program="import time\nprint('PRIVATE_VERIFIER_SENTINEL', flush=True)\ntime.sleep(30)\n",
        criteria=(verified(store, case_id, timeout_seconds=1),),
    )
    assert record.status == "unavailable"
    assert record.criteria[0].red_execution.process_outcome == "timeout"
    assert record.criteria[0].green_execution.outcome == "error"


@pytest.mark.integration
def test_completed_verifier_stops_observed_detached_child_before_snapshot(
    store, graded_benchmark, tmp_path, monkeypatch
):
    from dryheave.process_ownership import ProcessOwner

    child_pid, observed = tmp_path / "child.pid", tmp_path / "observed"
    scan = ProcessOwner.scan

    def acknowledging_scan(owner):
        scan(owner)
        if child_pid.exists() and any(
            str(identity.pid) == child_pid.read_text() for identity in owner.snapshot()
        ):
            observed.touch()

    monkeypatch.setattr(ProcessOwner, "scan", acknowledging_scan)
    program = (
        "import pathlib, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
        "start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"pathlib.Path({str(child_pid)!r}).write_text(str(child.pid))\n"
        "deadline = time.monotonic() + 10\n"
        f"while not pathlib.Path({str(observed)!r}).exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.05)\n"
        "print('PRIVATE_VERIFIER_SENTINEL', flush=True)\n"
    )
    _, record = checked(store, tmp_path, graded_benchmark.cases[0], program=program, solution=False)
    assert observed.exists()
    assert record.status == "failed"
    state = parse_model(
        next((store.root / "red-green").glob("*/operation.json")).read_bytes(),
        RedGreenOperation,
    )
    assert state.case_name == "greeting"
    assert len(state.owned) >= 2
    assert state.cleanup.known_writers_stopped
    for identity in state.owned:
        try:
            process = psutil.Process(identity.pid)
            assert (
                process.create_time() != identity.created
                or process.status() == psutil.STATUS_ZOMBIE
            )
        except psutil.NoSuchProcess:
            pass


@pytest.mark.integration
def test_missing_solution_patch_remains_honest(store, graded_benchmark, tmp_path):
    _, record = checked(store, tmp_path, graded_benchmark.cases[0], solution=False)
    assert record.status == "unavailable"
    assert (record.criteria[0].red, record.criteria[0].green) == ("unmet", None)
    assert record.criteria[0].red_execution.outcome == "fail"
    assert record.criteria[0].green_execution is None


@pytest.mark.integration
def test_judged_criteria_take_one_judge_call_per_side_and_are_flagged(
    store, graded_benchmark, tmp_path
):
    case_id = graded_benchmark.cases[0]
    criteria = (punctuation(store, case_id), judged("comma"), judged("already"), judged("never"))
    folder = folder_for(store, tmp_path, case_id, criteria=criteria)
    recipe, root = fake_judge(
        tmp_path,
        {"comma": "unmet", "already": "met", "never": "unmet"},
        {"comma": "met", "already": "met", "never": "unmet"},
    )
    record = load_red_green(store, run_red_green(store, folder, {}, judge=recipe, inherited={}))
    assert [
        (item.criterion_id, item.source, item.status, item.flags) for item in record.criteria
    ] == [
        ("punctuation", "verifier", "passed", ()),
        ("comma", "judge", "passed", ()),
        ("already", "judge", "failed", ("met_on_red",)),
        ("never", "judge", "failed", ("unmet_on_green",)),
    ]
    assert record.status == "failed"
    assert [call.status for call in record.judge_calls] == ["completed", "completed"]
    requests = [json.loads(path.read_text()) for path in sorted(root.glob("request-*.json"))]
    assert [[item["criterion_id"] for item in request["criteria"]] for request in requests] == [
        ["comma", "already", "never"],
        ["comma", "already", "never"],
    ]
    assert [request["files"]["greet.py"] for request in requests] == [
        'def greet(name):\n    return "Hello " + name\n',
        'def greet(name):\n    return "Hello, " + name\n',
    ]
    assert record.criteria[2].red_judgment.observation == "Seen."
    evidence = store.get(record.evidence_id).files
    assert any(name.startswith("judge/red/") for name in evidence)
    assert not any("/workspace/" in name for name in evidence if name.startswith("judge/"))


@pytest.mark.integration
def test_graders_context_reaches_the_red_green_judge_requests(store, graded_benchmark, tmp_path):
    case_id = graded_benchmark.cases[0]
    criteria = (punctuation(store, case_id), judged("comma"))
    folder = folder_for(
        store, tmp_path, case_id, criteria=criteria, context="CONTEXTSENTINEL applies."
    )
    recipe, root = fake_judge(tmp_path, {"comma": "unmet"}, {"comma": "met"})
    load_red_green(store, run_red_green(store, folder, {}, judge=recipe, inherited={}))
    requests = sorted(root.glob("request-*.json"))
    assert len(requests) == 2
    assert all("CONTEXTSENTINEL applies." in path.read_text() for path in requests)


@pytest.mark.integration
def test_after_run_pass_if_is_checked_and_rubric_files_are_not(store, graded_benchmark, tmp_path):
    case_id = graded_benchmark.cases[0]
    after = (
        AfterRunCriterion.model_validate(
            {"id": "style", "pass_if": "The greeting keeps the comma before the name."}
        ),
        AfterRunCriterion(id="review", rubric_file="graders/review.md"),
    )
    folder = folder_for(
        store, tmp_path, case_id, after=after, files={"graders/review.md": RUBRIC.encode()}
    )
    recipe, root = fake_judge(tmp_path, {"style": "unmet"}, {"style": "met"})
    record = load_red_green(store, run_red_green(store, folder, {}, judge=recipe, inherited={}))
    assert [
        (item.criterion_id, item.phase, item.must, item.status) for item in record.criteria
    ] == [
        ("punctuation", "fix", True, "passed"),
        ("style", None, False, "passed"),
    ]
    requests = [json.loads(path.read_text()) for path in sorted(root.glob("request-*.json"))]
    assert [[item["criterion_id"] for item in request["criteria"]] for request in requests] == [
        ["style"],
        ["style"],
    ]
    assert RUBRIC not in json.dumps(requests)


@pytest.mark.integration
def test_red_green_scales_the_judge_output_limit_with_the_criterion_count(
    store, graded_benchmark, tmp_path, monkeypatch
):
    from dryheave import red_green

    case_id = graded_benchmark.cases[0]
    folder = folder_for(
        store,
        tmp_path,
        case_id,
        criteria=(punctuation(store, case_id), judged("comma"), judged("already")),
    )
    recipe, _ = fake_judge(
        tmp_path, {"comma": "unmet", "already": "unmet"}, {"comma": "met", "already": "met"}
    )
    small = recipe.model_copy(
        update={"budget": recipe.budget.model_copy(update={"max_output_bytes": 1024})}
    )
    seen = []
    real = red_green.invoke_criterion_judge

    def recording(used, *args, **kwargs):
        seen.append(used.budget.max_output_bytes)
        return real(used, *args, **kwargs)

    monkeypatch.setattr(red_green, "invoke_criterion_judge", recording)
    record = load_red_green(store, run_red_green(store, folder, {}, judge=small, inherited={}))
    assert record.status == "passed"
    assert seen == [4096 + 2 * 16 * 1024] * 2


@pytest.mark.integration
@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ("criterion-id", "different criterion"),
        ("failed-call", "failed judge call"),
        ("blank-evidence", "without evidence"),
        ("dropped-call", "judge calls differ from one call per checked side"),
    ],
)
def test_red_green_rejects_inconsistent_judge_judgments(
    store, graded_benchmark, tmp_path, mutation, message
):
    case_id = graded_benchmark.cases[0]
    folder = folder_for(
        store, tmp_path, case_id, criteria=(punctuation(store, case_id), judged("comma"))
    )
    recipe, _ = fake_judge(tmp_path, {"comma": "unmet"}, {"comma": "met"})
    identifier = run_red_green(store, folder, {}, judge=recipe, inherited={})
    record = load_red_green(store, identifier)
    files = store.read_blobs(identifier)
    result = record.criteria[1]
    if mutation == "criterion-id":
        judgment = result.red_judgment.model_copy(update={"criterion_id": "punctuation"})
        result = result.model_copy(update={"red_judgment": judgment})
    elif mutation == "blank-evidence":
        judgment = result.red_judgment.model_copy(update={"evidence": " "})
        result = result.model_copy(update={"red_judgment": judgment})
    calls = record.judge_calls
    if mutation == "failed-call":
        calls = (calls[0].model_copy(update={"status": "failed"}), *calls[1:])
    if mutation == "dropped-call":
        calls = calls[:1]
    changed = record.model_copy(
        update={"criteria": (record.criteria[0], result), "judge_calls": calls}
    )
    stored = store.put(
        ObjectKind.RED_GREEN, changed, files=files, references=(record.repository_id,)
    )
    frozen, blobs = check_case_folder(store, folder, {})
    with pytest.raises(IntegrityError, match=message):
        check_red_green(store, stored, frozen, blobs)


@pytest.mark.integration
def test_unjudged_criteria_stay_unclear_and_without_solution_take_one_call(
    store, graded_benchmark, tmp_path
):
    case_id = graded_benchmark.cases[0]
    folder = folder_for(
        store,
        tmp_path,
        case_id,
        criteria=(punctuation(store, case_id), judged("comma"), judged("silent")),
        solution=False,
    )
    recipe, _ = fake_judge(tmp_path, {"comma": "unmet"})
    record = load_red_green(store, run_red_green(store, folder, {}, judge=recipe, inherited={}))
    assert [(item.criterion_id, item.red, item.green) for item in record.criteria[1:]] == [
        ("comma", "unmet", None),
        ("silent", "unclear", None),
    ]
    assert len(record.judge_calls) == 1
    assert record.status == "unavailable"


@pytest.mark.integration
def test_red_green_refuses_a_green_side_for_a_case_without_a_solution_patch(
    store, graded_benchmark, tmp_path
):
    folder = folder_for(store, tmp_path, graded_benchmark.cases[0], solution=False)
    identifier = run_red_green(store, folder, {}, inherited={})
    record = load_red_green(store, identifier)
    result = record.criteria[0]
    green = result.model_copy(
        update={
            "green": "met",
            "green_execution": result.red_execution.model_copy(update={"outcome": "pass"}),
            "flags": red_green_flags(result.red, "met"),
            "status": criterion_status(result.red, "met"),
        }
    )
    changed = store.put(
        ObjectKind.RED_GREEN,
        record.model_copy(update={"criteria": (green,), "status": red_green_status((green,))}),
        files=store.read_blobs(identifier),
        references=(record.repository_id,),
    )
    frozen, blobs = check_case_folder(store, folder, {})
    assert check_red_green(store, identifier, frozen, blobs).record.status == "unavailable"
    with pytest.raises(IntegrityError, match="sides differ from the available solution patch"):
        check_red_green(store, changed, frozen, blobs)


def test_judged_criteria_need_a_judge_for_red_green(store, graded_benchmark, tmp_path):
    case_id = graded_benchmark.cases[0]
    folder = folder_for(
        store, tmp_path, case_id, criteria=(punctuation(store, case_id), judged("comma"))
    )
    with pytest.raises(InputError, match=r"\(comma\); pass --judge"):
        run_red_green(store, folder, {}, inherited={})
    assert red_green_objects(store) == []


@pytest.mark.integration
def test_shared_suites_keep_side_order_and_independent_copies(store, graded_benchmark, tmp_path):
    case_id = graded_benchmark.cases[0]
    program = (
        "from pathlib import Path\nimport sys, runpy\n"
        "greet = runpy.run_path('greet.py')['greet']\n"
        "side = 'reference' if greet('Niels') == 'Hello, Niels' else 'baseline'\n"
        "state = Path('state')\n"
        "if sys.argv[1] == 'first':\n"
        "    assert not state.exists()\n"
        "    state.write_text(side)\n"
        "else:\n"
        "    assert state.read_text() == side\n"
        "print('PRIVATE_VERIFIER_SENTINEL' if side == 'reference' else 'GREETING_ASSERTION_FAILED')\n"
        "raise SystemExit(0 if side == 'reference' else 1)\n"
    )

    def pair(suite):
        return tuple(
            verified(store, case_id, name, suite=suite, run=(sys.executable, "{script}", name))
            for name in ("first", "second")
        )

    _, record = checked(
        store, tmp_path, case_id, name="shared", program=program, criteria=pair("ordered")
    )
    assert record.status == "passed"
    assert [item.criterion_id for item in record.criteria] == ["first", "second"]
    _, record = checked(
        store, tmp_path, case_id, name="isolated", program=program, criteria=pair(None)
    )
    assert record.status == "unavailable"
    assert record.criteria[1].red_execution.outcome == "error"
    assert record.criteria[1].green_execution.outcome == "error"


@pytest.mark.integration
def test_verifier_environment_and_setup_match_grading_contract(store, graded_benchmark, tmp_path):
    marker = tmp_path / "setup-ran"
    setup = CommandSpec(
        argv=(sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).touch()")
    )
    _, record = checked(store, tmp_path, graded_benchmark.cases[0], setup=(setup,))
    assert record.status == "passed"
    assert not marker.exists()


def _red_green_mutation(record, files, mutation):  # noqa: PLR0911
    def evidence_path(side, suffix):
        return next(name for name in files if f"/{side}/" in name and name.endswith(suffix))

    def criterion(**update):
        return CriterionRedGreen.model_validate(record.criteria[0].model_dump() | update)

    if mutation == "fingerprint":
        return record.model_copy(update={"fingerprint": "a" * 64}), files
    if mutation == "criteria":
        return record.model_copy(update={"criteria": (criterion(must=False),)}), files
    if mutation == "files":
        return record, {}
    if mutation == "outside":
        return record, files | {"checks/elsewhere/notes.txt": b"stray\n"}
    if mutation == "criteria-count":
        extra = CriterionRedGreen(
            criterion_id="extra",
            phase=None,
            must=False,
            source="judge",
            red="unclear",
            green="unclear",
            flags=red_green_flags("unclear", "unclear"),
            status=criterion_status("unclear", "unclear"),
        )
        criteria = (*record.criteria, extra)
        return record.model_copy(
            update={"criteria": criteria, "status": red_green_status(criteria)}
        ), files
    if mutation == "judge-calls":
        call = RoleCall(call_id="judge-red", role="judge", status="failed")
        return record.model_copy(update={"judge_calls": (call,)}), files
    if mutation == "green-side":
        red = record.criteria[0].red
        changed = criterion(
            green=None,
            green_execution=None,
            flags=red_green_flags(red, None),
            status=criterion_status(red, None),
        )
        return record.model_copy(
            update={"criteria": (changed,), "status": red_green_status((changed,))}
        ), files
    if mutation == "unobserved":
        execution = record.criteria[0].red_execution.model_copy(update={"error": "not observed"})
        result = evidence_path("red", "result.json")
        return record.model_copy(
            update={"criteria": (criterion(red_execution=execution.model_dump()),)}
        ), files | {result: canonical_json(execution)}
    if mutation == "verifier-cleanup":
        path = evidence_path("red", "-cleanup.json")
        cleanup = parse_model(files[path], CleanupReport)
        return record, files | {
            path: canonical_json(cleanup.model_copy(update={"known_writers_stopped": False}))
        }
    path = evidence_path(
        "red",
        {"command": "-command.json", "stdout": "stdout.bin"}.get(mutation, "result.json"),
    )
    if mutation == "missing-result":
        return record, {name: content for name, content in files.items() if name != path}
    if mutation == "stdout":
        return record, files | {path: b"different observed output\n"}
    if mutation == "command":
        command = parse_model(files[path], CommandSpec).model_copy(update={"timeout_seconds": 1})
        return record, files | {path: canonical_json(command)}
    if mutation == "result":
        return record, files | {path: canonical_json(record.criteria[0].green_execution)}
    return record, files


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ("fingerprint", "fingerprint differs from its frozen case"),
        ("criteria", "criterion differs from the case's criterion"),
        ("files", "omits a retained execution result"),
        ("evidence-owner", "evidence belongs to a different check"),
        ("stdout", "stream digest differs from execution evidence"),
        ("result", "execution differs from its retained evidence"),
        ("missing-result", "omits a retained execution result"),
        ("command", "command differs from its verifier"),
        ("outside", "evidence outside its declared executions"),
        ("criteria-count", "criteria differ from the case's checked criteria"),
        ("judge-calls", "judge calls differ from one call per checked side"),
        ("green-side", "sides differ from the available solution patch"),
        ("unobserved", "lacks observed verifier execution evidence"),
        ("verifier-cleanup", "verifier cleanup evidence is unresolved or missing"),
        ("record-cleanup", "requires stopped owned writers"),
        ("record-files", "manifest differs from its repository or cleanup report"),
        ("evidence-map", "evidence map differs from its manifest"),
    ],
)
def test_red_green_validates_its_case_and_retained_evidence(
    store, graded_benchmark, red_green_checked, tmp_path, mutation, message
):
    identifier = red_green_checked
    folder = case_folder(store, graded_benchmark.cases[0], tmp_path / GRADED_CASE)
    frozen, blobs = check_case_folder(store, folder, {})
    record = load_red_green(store, identifier)
    files = store.read_blobs(record.evidence_id)
    record, files = _red_green_mutation(record, files, mutation)
    declared = {name: digest(content) for name, content in files.items()}
    evidence = RedGreenEvidence(
        case_name=record.case_name,
        fingerprint="b" * 64 if mutation == "evidence-owner" else record.fingerprint,
        files=declared | ({"checks/unstored.txt": "c" * 64} if mutation == "evidence-map" else {}),
    )
    record = record.model_copy(
        update={"evidence_id": store.put(ObjectKind.RED_GREEN_EVIDENCE, evidence, files=files)}
    )
    record_files = store.read_blobs(identifier)
    if mutation == "record-cleanup":
        cleanup = parse_model(record_files["cleanup.json"], CleanupReport)
        record_files["cleanup.json"] = canonical_json(
            cleanup.model_copy(update={"known_writers_stopped": False})
        )
    if mutation == "record-files":
        record_files["notes.txt"] = b"extra\n"
    changed = store.put(
        ObjectKind.RED_GREEN,
        record,
        files=record_files,
        references=(record.repository_id,),
    )
    with pytest.raises((InputError, IntegrityError), match=message):
        check_red_green(store, changed, frozen, blobs)
    assert check_red_green(store, identifier, frozen, blobs).record.status == "passed"


@pytest.mark.integration
def test_freeze_needs_a_fresh_red_green_check_and_records_it(store, graded_benchmark, tmp_path):
    case_id = graded_benchmark.cases[0]
    folder = folder_for(store, tmp_path, case_id)
    with pytest.raises(InputError, match="run case red-green greeting first"):
        freeze_case(store, folder, {}, name="greeting")
    first = run_red_green(store, folder, {}, inherited={})
    (folder / "graders/hidden.py").write_text("print('PRIVATE_VERIFIER_SENTINEL')\n")
    with pytest.raises(InputError, match="the case changed since its red/green check"):
        freeze_case(store, folder, {}, name="greeting")
    second = run_red_green(store, folder, {}, inherited={})
    assert second != first
    assert store.resolve("red-green/greeting") == second
    assert load_red_green(store, first).status == "passed"
    assert load_red_green(store, second).status == "failed"
    frozen_id = freeze_case(store, folder, {}, name="greeting")
    frozen = load_frozen_case(store, frozen_id)
    assert frozen.red_green_id == second
    assert store.get(frozen_id).references == tuple(
        sorted((frozen.source.repository, frozen.voice_id, second))
    )
    assert load_case_red_green(store, frozen_id) == load_red_green(store, second)
    with pytest.raises(InputError, match="run case red-green other first"):
        freeze_case(store, folder, {}, name="other")


@pytest.mark.integration
def test_a_frozen_case_bundle_carries_its_red_green_summary_and_raw_evidence_on_request(
    store, graded_benchmark, tmp_path
):
    folder = folder_for(store, tmp_path, graded_benchmark.cases[0])
    identifier = run_red_green(store, folder, {}, inherited={})
    record = load_red_green(store, identifier)
    case_id = freeze_case(store, folder, {}, name="greeting")
    path = tmp_path / "case.tar"
    exported = export_bundle(store, case_id, path)
    assert identifier in exported.objects
    assert record.evidence_id not in exported.objects
    assert exported.included == ("curated-inputs", "structured-results")
    assert "red/green verifier and judge outputs" in exported.omitted
    with tarfile.open(path) as archive:
        names = archive.getnames()
        content = b"".join(
            archive.extractfile(member).read() for member in archive if member.isfile()
        )
    assert not any(name.startswith(f"objects/{record.evidence_id}/") for name in names)
    assert str(store.root).encode() not in content
    target = ObjectStore(tmp_path / "imported")
    assert import_bundle(target, path) == exported
    assert load_frozen_case(target, case_id).red_green_id == identifier
    assert load_case_red_green(target, case_id) == record
    frozen = load_frozen_case(target, case_id)
    assert check_red_green(target, identifier, frozen, target.read_blobs(case_id)) == (
        record,
        False,
    )
    sensitive = tmp_path / "case-sensitive.tar"
    exported = export_bundle(store, case_id, sensitive, include_sensitive=("red-green-evidence",))
    assert record.evidence_id in exported.objects
    assert "red-green-evidence" in exported.included
    assert "red/green verifier and judge outputs" not in exported.omitted
    with tarfile.open(sensitive) as archive:
        content = b"".join(
            archive.extractfile(member).read() for member in archive if member.isfile()
        )
    assert str(store.root).encode() in content
    target = ObjectStore(tmp_path / "imported-sensitive")
    assert import_bundle(target, sensitive) == exported
    assert target.read_blobs(record.evidence_id) == store.read_blobs(record.evidence_id)
    assert check_red_green(target, identifier, frozen, target.read_blobs(case_id)) == (
        record,
        True,
    )


@pytest.mark.integration
def test_raw_red_green_evidence_needs_its_declared_sensitive_class(
    store, graded_benchmark, tmp_path
):
    _, record = checked(store, tmp_path, graded_benchmark.cases[0])
    identifier = store.resolve("red-green/greeting")
    with pytest.raises(InputError, match="red-green-evidence"):
        export_bundle(store, record.evidence_id, tmp_path / "undeclared.tar")
    summary = export_bundle(store, identifier, tmp_path / "summary.tar")
    assert summary.objects == tuple(sorted((identifier, record.repository_id)))
    path = tmp_path / "red-green.tar"
    exported = export_bundle(store, identifier, path, include_sensitive=("red-green-evidence",))
    assert record.evidence_id in exported.objects
    assert "red-green-evidence" in exported.included
    assert "red/green verifier and judge outputs" not in exported.omitted
    target = ObjectStore(tmp_path / "imported")
    assert import_bundle(target, path) == exported
    assert load_red_green(target, identifier) == record
    assert target.read_blobs(record.evidence_id) == store.read_blobs(record.evidence_id)
    unsafe = tmp_path / "unsafe.tar"
    with tarfile.open(path) as source, tarfile.open(unsafe, "w") as output:
        for member in source:
            content = source.extractfile(member).read()
            if member.name == "bundle.json":
                manifest = json.loads(content)
                manifest["included"].remove("red-green-evidence")
                content = canonical_json(manifest)
                member.size = len(content)
            output.addfile(member, io.BytesIO(content))
    destination = ObjectStore(tmp_path / "rejected")
    with pytest.raises(IntegrityError, match="undeclared sensitive"):
        import_bundle(destination, unsafe)
    assert not (destination.root / "objects").exists()


def test_native_lock_prevents_red_green_execution(store, graded_benchmark, tmp_path):
    folder = folder_for(store, tmp_path, graded_benchmark.cases[0])
    with store.native_lock(), pytest.raises(LockBusyError):
        run_red_green(store, folder, {}, inherited={})
    assert red_green_objects(store) == []


@pytest.mark.integration
@pytest.mark.parametrize("action", ["red-green", "run", "grade"])
def test_hard_interrupted_initial_publication_allows_later_native_progress(
    store, graded_benchmark, tmp_path, action
):
    from dryheave.benches import create_bench
    from dryheave.grading import grade_run
    from dryheave.integrity import load_grading
    from dryheave.runner import run_bench
    from dryheave.runner_models import RunOptions

    folder = folder_for(store, tmp_path, graded_benchmark.cases[0])
    bench = create_bench(store, graded_benchmark)
    summary = (
        run_bench(
            store,
            bench,
            options=RunOptions(mode="offline-fixture"),
            host=HOST,
        )
        if action == "grade"
        else None
    )
    program = (
        "import os, signal, sys\n"
        "from pathlib import Path\n"
        "from dryheave import filesystem\n"
        "from dryheave.red_green import run_red_green\n"
        "from dryheave.storage import ObjectStore\n"
        "def interrupt(*args, **kwargs):\n"
        "    os.kill(os.getpid(), signal.SIGKILL)\n"
        "filesystem.write_all = interrupt\n"
        "run_red_green(ObjectStore(Path(sys.argv[1])), Path(sys.argv[2]), {}, inherited={})\n"
    )
    interrupted = subprocess.run(
        [sys.executable, "-c", program, str(store.root), str(folder)],
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert interrupted.returncode == -signal.SIGKILL, interrupted.stderr.decode()
    entries = list((store.root / "red-green").iterdir())
    assert len(entries) == 1
    staged = entries[0]
    assert staged.name.startswith(".pending-")
    original = {path.name: path.read_bytes() for path in staged.iterdir()}
    assert len(original) == 1
    assert list(original.values()) == [b""]
    if action == "red-green":
        assert (
            load_red_green(store, run_red_green(store, folder, {}, inherited={})).status == "passed"
        )
    elif action == "run":
        result = run_bench(
            store,
            bench,
            options=RunOptions(mode="offline-fixture"),
            host=HOST,
        )
        assert len(result.pending_grading) == 1
    else:
        result = load_grading(store, grade_run(store, summary.run_id)[0])
        assert result.outcome == "pass"
        assert result.counted
    assert {path.name: path.read_bytes() for path in staged.iterdir()} == original


@pytest.mark.integration
def test_interrupted_verifier_stops_owned_writers_and_retains_recovery_evidence(
    store, graded_benchmark, tmp_path, monkeypatch
):
    from dryheave import red_green

    folder = folder_for(
        store,
        tmp_path,
        graded_benchmark.cases[0],
        program="import time\nprint('started', flush=True)\ntime.sleep(30)\n",
    )
    check = red_green.check_copy
    timers = []

    def cancel(context, criterion, side):
        own = context.on_identities

        def cancel_after_launch(identities):
            own(identities)
            timer = threading.Timer(0.2, context.cancelled.set)
            timers.append(timer)
            timer.start()

        context.on_identities = cancel_after_launch
        return check(context, criterion, side)

    monkeypatch.setattr(red_green, "check_copy", cancel)
    with pytest.raises(KeyboardInterrupt):
        run_red_green(store, folder, {}, inherited={})
    for timer in timers:
        timer.join()
    state_path = next((store.root / "red-green").glob("*/operation.json"))
    state = parse_model(state_path.read_bytes(), RedGreenOperation)
    assert state.owned
    assert state.cleanup.known_writers_stopped
    assert state.result_id is None
    assert red_green_objects(store) == []
    assert list(state_path.parent.glob("checks/**/*-cleanup.json"))
    assert all(
        not psutil.pid_exists(item.pid) or psutil.Process(item.pid).create_time() != item.created
        for item in state.owned
    )


@pytest.mark.integration
def test_unresolved_owned_writers_block_evidence_capture_and_publication(
    store, graded_benchmark, tmp_path, monkeypatch
):
    from dryheave import red_green

    def unresolved(_self):
        raise InputError("unresolved owned writers")

    def capture_forbidden(*_args):
        pytest.fail("Captured evidence while writers were unresolved")

    folder = folder_for(store, tmp_path, graded_benchmark.cases[0])
    monkeypatch.setattr(RedGreenOwnership, "reconcile", unresolved)
    monkeypatch.setattr(red_green, "_evidence", capture_forbidden)
    with pytest.raises(InputError, match="unresolved"):
        run_red_green(store, folder, {}, inherited={})
    assert red_green_objects(store) == []
    assert list((store.root / "red-green").glob("*/operation.json"))


@pytest.mark.integration
@pytest.mark.parametrize("matching", [True, False])
def test_recovery_stops_only_matching_recorded_process_identities(store, matching):
    root = store.root / "red-green" / ("a" * 32)
    ownership = RedGreenOwnership.create(root, "greeting")
    with subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as process:
        try:
            identity = ProcessIdentity(
                pid=process.pid,
                created=psutil.Process(process.pid).create_time() + (0 if matching else 1),
            )
            ownership.own((identity,))
            with store.native_lock():
                reconcile_red_green(store)
            if matching:
                assert process.poll() is not None
            else:
                assert process.poll() is None
            state = parse_model((root / "operation.json").read_bytes(), RedGreenOperation)
            assert state.cleanup.known_writers_stopped
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=5)


def test_red_green_show_validates_a_retained_record_and_refuses_run_only_flags(
    store, red_green_checked, capsys
):
    common = ["--store", str(store.root), "--json", "case", "red-green"]
    assert main([*common, "--show", red_green_alias(GRADED_CASE)]) == 0
    shown = json.loads(capsys.readouterr().out)["data"]
    assert (shown["id"], shown["red_green"]["case_name"]) == (red_green_checked, GRADED_CASE)
    judged = [*common, "--show", red_green_checked, "--judge", "claude-haiku-4-5"]
    assert main(judged) == 2
    assert "cannot be used with --show" in json.loads(capsys.readouterr().err)["error"]["message"]
    assert main([*common, "unused-case", "--evidence", "checks/x"]) == 2
    assert "use it with --show" in json.loads(capsys.readouterr().err)["error"]["message"]
    for paging in (["--offset", "4"], ["--limit", "8"]):
        assert main([*common, "--show", red_green_checked, *paging]) == 2
        assert json.loads(capsys.readouterr().err)["error"]["message"] == (
            "--offset and --limit page an evidence file; use them with --evidence."
        )


def test_schema_version_is_strict(store, red_green_checked):
    record = load_red_green(store, red_green_checked)
    for version in (2, "1", True):
        payload = record.model_dump(mode="json") | {"schema_version": version}
        with pytest.raises(InputError):
            parse_model(canonical_json(payload), RedGreenRecord)


@pytest.mark.integration
@pytest.mark.parametrize("suite", [None, "workspace"])
def test_criterion_names_do_not_hide_required_evidence(store, graded_benchmark, tmp_path, suite):
    case_id = graded_benchmark.cases[0]
    criterion = verified(store, case_id, "hidden", suite=suite)
    _, record = checked(store, tmp_path, case_id, criteria=(criterion,))
    assert record.status == "passed"
    assert any(
        name.endswith("hidden-evidence/stdout.bin") for name in store.get(record.evidence_id).files
    )


@pytest.mark.integration
@pytest.mark.parametrize("action", ["red-green", "run", "grade"])
def test_unresolved_red_green_recovery_guards_all_native_entrypoints(
    store, graded_benchmark, tmp_path, monkeypatch, action
):
    from dryheave.benches import create_bench
    from dryheave.grading import grade_run
    from dryheave.runner import run_bench
    from dryheave.runner_models import RunOptions

    folder = folder_for(store, tmp_path, graded_benchmark.cases[0])
    bench = create_bench(store, graded_benchmark)
    summary = (
        run_bench(
            store,
            bench,
            options=RunOptions(mode="offline-fixture"),
            host=HOST,
        )
        if action == "grade"
        else None
    )
    ownership = RedGreenOwnership.create(store.root / "red-green" / ("b" * 32), "greeting")
    current = psutil.Process()
    ownership.own((ProcessIdentity(pid=current.pid, created=current.create_time()),))
    process = psutil.Process

    def denied(pid=None):
        if pid == current.pid:
            raise psutil.AccessDenied(pid)
        return process(pid)

    monkeypatch.setattr("dryheave.red_green_recovery.psutil.Process", denied)
    with pytest.raises(InputError, match="unresolved owned writers"):
        if action == "red-green":
            run_red_green(store, folder, {}, inherited={})
        elif action == "run":
            run_bench(
                store,
                bench,
                options=RunOptions(mode="offline-fixture"),
                host=HOST,
            )
        else:
            grade_run(store, summary.run_id)
    state = parse_model((ownership.root / "operation.json").read_bytes(), RedGreenOperation)
    assert state.cleanup.errors == ("recovery_process_visibility_denied",)
    assert not state.cleanup.known_writers_stopped


def test_public_cancellation_returns_retry_instruction(
    store, graded_benchmark, tmp_path, monkeypatch, capsys
):
    judges = []

    def interrupted(_store, _root, _voices, *, judge, inherited):
        judges.append((judge, inherited))
        raise KeyboardInterrupt

    monkeypatch.setattr("dryheave.case_cli.run_red_green", interrupted)
    folder = folder_for(store, tmp_path, graded_benchmark.cases[0])
    common = ["--store", str(store.root), "case", "red-green", str(folder), "--json"]
    assert main(common) == 130
    assert main([*common, "--judge", "claude-haiku-4-5"]) == 130
    first, second = capsys.readouterr().err.splitlines()
    assert json.loads(first)["error"]["code"] == "cancelled"
    assert f"case red-green {folder}" in json.loads(first)["error"]["message"]
    assert (
        f"case red-green {folder} --judge claude-haiku-4-5"
        in json.loads(second)["error"]["message"]
    )
    assert judges[0] == (None, os.environ)
    judge, inherited = judges[1]
    assert (judge.kind, judge.model, judge.command.argv) == (
        "claude",
        "claude-haiku-4-5",
        ("claude",),
    )
    assert inherited is os.environ


@pytest.mark.integration
def test_run_export_discloses_unlinked_red_green_evidence(store, graded_benchmark, tmp_path):
    from dryheave.benches import create_bench
    from dryheave.runner import run_bench
    from dryheave.runner_models import RunOptions

    summary = run_bench(
        store,
        create_bench(store, graded_benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    manifest = export_bundle(
        store, summary.run_id, tmp_path / "run.tar", include_sensitive=("red-green-evidence",)
    )
    assert "red/green verifier and judge outputs" in manifest.omitted
    assert manifest.included == ("curated-inputs", "structured-results")


def test_a_case_folder_name_must_start_with_a_letter_or_digit(tmp_path):
    assert case_name(tmp_path / "greeting-2") == "greeting-2"
    with pytest.raises(InputError, match=r"^Case folder name '\.hidden' must start with a letter"):
        case_name(tmp_path / ".hidden")
