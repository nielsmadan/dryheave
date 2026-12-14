import json
from pathlib import Path

import pytest

from conftest import ExamplePayload
from dryheave.cli import main
from dryheave.models import ObjectKind
from dryheave.storage import ObjectStore


def test_store_inspect_verify_and_alias_lifecycle(
    store: ObjectStore, payload: ExamplePayload, capsys: pytest.CaptureFixture[str]
) -> None:
    identifier = store.put(ObjectKind.CASE, payload)
    base = ["--store", str(store.root), "--json", "advanced", "store"]
    assert main([*base, "alias", "set", "case-one", identifier]) == 0
    assert json.loads(capsys.readouterr().out)["data"] == {"name": "case-one", "id": identifier}
    assert main([*base, "inspect", "case-one"]) == 0
    inspected = json.loads(capsys.readouterr().out)["data"]
    assert inspected["id"] == identifier
    assert inspected["manifest"]["payload"]["title"] == payload.title
    assert main([*base, "verify", "case-one"]) == 0
    assert json.loads(capsys.readouterr().out)["data"] == {
        "id": identifier,
        "kind": "case",
        "verified": True,
    }
    assert main([*base, "alias", "list"]) == 0
    assert json.loads(capsys.readouterr().out)["data"] == {"aliases": {"case-one": identifier}}
    assert main([*base, "alias", "delete", "case-one"]) == 0
    assert json.loads(capsys.readouterr().out)["data"] == {"deleted": "case-one"}


@pytest.mark.integration
def test_clean_compacts_finished_runs_skips_unfinished_ones_and_prunes_failed_launches(
    store, graded_run, graded_benchmark, capsys: pytest.CaptureFixture[str]
) -> None:
    from conftest import FIRST_SHOT, HOST
    from dryheave.benches import create_bench
    from dryheave.runner import run_bench

    unfinished = run_bench(
        store, create_bench(store, graded_benchmark), options=FIRST_SHOT, host=HOST
    ).run_id
    failed = store.root / "failed-launches" / "old"
    failed.mkdir(parents=True)
    run = store.root / "runs" / graded_run.run_id
    workspace = run / "attempts" / graded_run.attempts[0].attempt_id / "workspace"

    assert main(["--store", str(store.root), "clean"]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert f"run {unfinished}: skipped (unfinished run)" in lines
    assert any(line.startswith(f"run {graded_run.run_id}: removed ") for line in lines)
    assert f"  attempts/{workspace.parent.name}/workspace" in lines
    assert "failed launches: removed 1, freed 0 bytes" in lines
    assert lines[-1].startswith("freed ")
    assert not workspace.exists()
    assert not failed.exists()
    unfinished_attempts = store.root / "runs" / unfinished / "attempts"
    assert [(path / "workspace").is_dir() for path in unfinished_attempts.iterdir()] == [True]


@pytest.mark.integration
def test_clean_one_run_reports_bytes_freed_as_json(
    store, graded_run, capsys: pytest.CaptureFixture[str]
) -> None:
    failed = store.root / "failed-launches" / "old"
    failed.mkdir(parents=True)
    assert main(["--store", str(store.root), "--json", "clean", graded_run.run_id]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    (run,) = data["runs"]
    assert run["run_id"] == graded_run.run_id
    assert run["skipped"] is None
    assert data["bytes_freed"] == run["bytes_freed"] > 0
    assert "failed_launches" not in data
    assert failed.is_dir()


@pytest.mark.integration
def test_clean_exits_non_zero_when_a_run_cannot_be_compacted(
    store, graded_run, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    attempts = store.root / "runs" / graded_run.run_id / "attempts"
    outside = tmp_path / "outside"
    attempts.rename(outside)
    attempts.symlink_to(outside, target_is_directory=True)

    assert main(["--store", str(store.root), "clean"]) == 1

    error = capsys.readouterr().err
    assert f"run {graded_run.run_id}: error: Attempt path attempts is a symlink" in error
    assert "clean failed for 1 item(s)." in error
    assert all((path / "workspace").is_dir() for path in outside.iterdir())


@pytest.mark.integration
def test_clean_json_keeps_its_results_when_one_run_fails(
    store, graded_run, graded_benchmark, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from conftest import FIRST_SHOT, HOST
    from dryheave.benches import create_bench
    from dryheave.grading import grade_run
    from dryheave.runner import run_bench

    other = run_bench(
        store, create_bench(store, graded_benchmark), options=FIRST_SHOT, host=HOST
    ).run_id
    grade_run(store, other)
    attempts = store.root / "runs" / graded_run.run_id / "attempts"
    outside = tmp_path / "outside"
    attempts.rename(outside)
    attempts.symlink_to(outside, target_is_directory=True)

    capsys.readouterr()
    assert main(["--store", str(store.root), "--json", "clean"]) == 1

    error = json.loads(capsys.readouterr().err)["error"]
    assert error["code"] == "clean_failed"
    (cleaned,) = error["data"]["runs"]
    assert cleaned["run_id"] == other
    assert error["data"]["bytes_freed"] == cleaned["bytes_freed"] > 0
    (failure,) = error["data"]["errors"]
    assert failure["item"] == f"run {graded_run.run_id}"
    assert failure["message"].startswith("Attempt path attempts is a symlink")


@pytest.mark.parametrize(
    ("run", "code", "exit_code"),
    [("nosuchrun", "invalid_input", 2), ("e" * 32, "not_found", 1)],
)
def test_clean_one_unknown_run_names_the_run_problem(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], run: str, code: str, exit_code: int
) -> None:
    assert main(["--store", str(tmp_path / "store"), "--json", "clean", run]) == exit_code
    assert json.loads(capsys.readouterr().err)["error"]["code"] == code
