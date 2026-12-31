import json
from pathlib import Path
from threading import Event

import pytest

from conftest import HOST
from dryheave.benches import create_bench
from dryheave.cli import main
from dryheave.errors import InputError
from dryheave.runner import load_capture, run_bench
from dryheave.runner_models import RunOptions
from dryheave.workspaces import Workspace, WorkspaceConfig, resolve_transport


@pytest.mark.integration
def test_grade_convenience_completes_existing_pipeline(store, graded_benchmark, capsys):
    identifier = create_bench(store, graded_benchmark)
    common = ["--store", str(store.root), "--json"]
    assert (
        main([*common, "advanced", "run", identifier, "--mode", "offline-fixture", "--grade"]) == 0
    )
    data = json.loads(capsys.readouterr().out)["data"]
    assert len(data["grading_ids"]) == 1
    assert data["attempts"][0]["grading_id"] == data["grading_ids"][0]
    assert data["pending_grading"] == []
    assert main([*common, "advanced", "run", "--resume", data["run_id"], "--grade"]) == 0
    resumed = json.loads(capsys.readouterr().out)["data"]
    assert resumed["grading_ids"] == data["grading_ids"]


@pytest.mark.integration
def test_run_follow_up_and_done_check_flags_reach_run_options(store, benchmark, capsys):
    identifier = create_bench(store, benchmark)
    common = ["--store", str(store.root), "--json"]
    run = [*common, "advanced", "run", identifier, "--mode", "offline-fixture"]
    assert main([*run, "--follow-ups", "--max-done-checks", "0"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["options"]["follow_ups"] is True
    assert data["options"]["budget"]["max_done_checks"] == 0


@pytest.mark.integration
def test_status_rejects_grading(store, benchmark, capsys):
    result = run_bench(
        store,
        create_bench(store, benchmark),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    assert capsys.readouterr().err == f"dryheave run reserved: {result.run_id}\n"
    assert (
        main(
            [
                "--store",
                str(store.root),
                "--json",
                "advanced",
                "run",
                "--status",
                result.run_id,
                "--grade",
            ]
        )
        == 2
    )
    assert "status cannot" in json.loads(capsys.readouterr().err)["error"]["message"]


@pytest.mark.parametrize(
    "failure",
    ["unstarted", "missing-capture", "capture-error", "input-error", "cleanup", "cancelled"],
)
def test_grade_guard_preserves_run_identity_without_spending(
    store, graded_run, capsys, monkeypatch, failure
):
    identifier = graded_run.bench_id
    summary = graded_run
    capture = load_capture(store, summary.attempts[0].capture_id)
    if failure == "unstarted":
        summary = summary.model_copy(update={"unstarted_trials": ("pending-trial",)})
    elif failure == "input-error":
        summary = summary.model_copy(update={"input_error": "corrupt"})
    elif failure in {"missing-capture", "capture-error"}:
        state = summary.attempts[0].model_copy(
            update={"capture_id": None}
            if failure == "missing-capture"
            else {"capture_error": "failure"}
        )
        summary = summary.model_copy(update={"attempts": (state,)})
    elif failure == "cleanup":
        capture = capture.model_copy(
            update={"cleanup": capture.cleanup.model_copy(update={"errors": ("unresolved",)})}
        )

    def launch(*_args, **kwargs):
        if failure == "cancelled":
            kwargs["cancelled"].set()
        return summary

    def grade(*_args, **_kwargs):
        pytest.fail("Guarded incomplete execution must not start grading.")

    monkeypatch.setattr("dryheave.runner_cli.run_bench", launch)
    monkeypatch.setattr("dryheave.runner_cli.load_capture", lambda *_args: capture)
    monkeypatch.setattr("dryheave.runner_cli.grade_run", grade)
    assert (
        main(
            [
                "--store",
                str(store.root),
                "--json",
                "advanced",
                "run",
                identifier,
                "--mode",
                "offline-fixture",
                "--grade",
            ]
        )
        == 2
    )
    error = json.loads(capsys.readouterr().err)["error"]["message"]
    assert f"Run {summary.run_id} retains its evidence" in error
    assert f"dryheave grade {summary.run_id}" in error


@pytest.mark.integration
def test_grade_guard_reserves_an_executed_run_before_refusing_it(
    store, benchmark, capsys, monkeypatch
):
    identifier = create_bench(store, benchmark)
    summary = run_bench(
        store,
        identifier,
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    assert capsys.readouterr().err == f"dryheave run reserved: {summary.run_id}\n"
    capture = load_capture(store, summary.attempts[0].capture_id)
    guarded = summary.model_copy(update={"unstarted_trials": ("pending-trial",)})

    def grade(*_args, **_kwargs):
        pytest.fail("Guarded incomplete execution must not start grading.")

    monkeypatch.setattr("dryheave.runner_cli.run_bench", lambda *_args, **_kwargs: guarded)
    monkeypatch.setattr("dryheave.runner_cli.load_capture", lambda *_args: capture)
    monkeypatch.setattr("dryheave.runner_cli.grade_run", grade)
    assert (
        main(
            [
                "--store",
                str(store.root),
                "--json",
                "advanced",
                "run",
                identifier,
                "--mode",
                "offline-fixture",
                "--grade",
            ]
        )
        == 2
    )
    error = json.loads(capsys.readouterr().err)["error"]["message"]
    assert f"Run {summary.run_id} retains its evidence" in error
    assert f"dryheave grade {summary.run_id}" in error


@pytest.mark.integration
@pytest.mark.parametrize("error", [InputError("synthetic grading failure"), KeyboardInterrupt()])
def test_grading_failure_keeps_run_id_and_recovery_command(
    store, benchmark, capsys, monkeypatch, error
):
    identifier = create_bench(store, benchmark)
    summary = run_bench(
        store,
        identifier,
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    assert capsys.readouterr().err == f"dryheave run reserved: {summary.run_id}\n"
    monkeypatch.setattr("dryheave.runner_cli.run_bench", lambda *_args, **_kwargs: summary)

    def grade(*_args, **_kwargs):
        raise error

    monkeypatch.setattr("dryheave.runner_cli.grade_run", grade)
    assert (
        main(
            [
                "--store",
                str(store.root),
                "--json",
                "advanced",
                "run",
                identifier,
                "--mode",
                "offline-fixture",
                "--grade",
            ]
        )
        == 2
    )
    response = json.loads(capsys.readouterr().err)
    assert f"run --resume {summary.run_id}" in response["error"]["message"]


@pytest.mark.integration
def test_grading_a_captured_run_hashes_its_repository_once_before_grading(
    store, benchmark, monkeypatch
):
    from dryheave.cases import load_frozen_case
    from dryheave.runner_cli import grade_captured_run

    summary = run_bench(
        store,
        create_bench(store, benchmark.model_copy(update={"repetitions": 3})),
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    repository = load_frozen_case(store, store.resolve(benchmark.cases[0])).source.repository
    probe = store._probe
    probed: list[str] = []

    def counted(identifier):
        probed.append(identifier)
        return probe(identifier)

    monkeypatch.setattr(store, "_probe", counted)
    monkeypatch.setattr("dryheave.runner_cli.grade_run", lambda *_args, **_kwargs: ("graded",))
    assert grade_captured_run(store, summary, Event()) == ("graded",)
    assert probed.count(repository) == 1


def test_transport_resolution_prefers_the_config_over_the_path(tmp_path, monkeypatch):
    workspace = Workspace(tmp_path, WorkspaceConfig(tui_test="tools/tui-test"))
    monkeypatch.setattr("dryheave.workspaces.shutil.which", lambda _name: "/installed/tui-test")
    assert resolve_transport(workspace) == tmp_path / "tools/tui-test"
    assert resolve_transport(Workspace(tmp_path, WorkspaceConfig())) == Path("/installed/tui-test")
    monkeypatch.setattr("dryheave.workspaces.shutil.which", lambda _name: None)
    assert resolve_transport(None) is None


@pytest.mark.integration
def test_new_cli_run_ignores_a_set_tui_test_and_resume_keeps_the_frozen_options(
    store, benchmark, tmp_path, monkeypatch, capsys
):
    identifier = create_bench(store, benchmark)
    summary = run_bench(
        store,
        identifier,
        options=RunOptions(mode="offline-fixture"),
        host=HOST,
    )
    runtime = (Path(".cache") / "rt").absolute()
    (tmp_path / "dryheave.toml").write_text(
        f"store = {json.dumps(str(store.root))}\nrunning = {json.dumps(str(runtime))}\ntui_test = 'tools/tui-test'\n"
    )
    seen = []

    def launch(*_args, **kwargs):
        seen.append(kwargs["options"])
        return summary

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("dryheave.runner_cli.run_bench", launch)
    assert main(["advanced", "run", identifier, "--json"]) == 0
    assert "tui_test in dryheave.toml is no longer used" in capsys.readouterr().err
    assert (seen[-1].runtime_root, seen[-1].transport) == (str(runtime), None)
    assert main(["advanced", "run", identifier, "--tui-test", "override", "--json"]) == 0
    assert "--tui-test is no longer used" in capsys.readouterr().err
    assert seen[-1].transport is None
    assert main(["advanced", "run", identifier, "--mode", "offline-fixture", "--json"]) == 0
    assert capsys.readouterr().err == ""
    assert main(["advanced", "run", "--resume", summary.run_id, "--json"]) == 0
    assert (seen[-1], capsys.readouterr().err) == (None, "")
    resumed = ["advanced", "run", "--resume", summary.run_id, "--tui-test", "override", "--json"]
    assert main(resumed) == 0
    assert "--tui-test is no longer used" in capsys.readouterr().err
    assert seen[-1] is None
