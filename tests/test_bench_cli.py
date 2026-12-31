import json
from datetime import UTC
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import (
    FIRST_SHOT,
    Executed,
    baseline_run,
    case_folder,
    codex_manifest,
    live_codex_home,
)
from dryheave import bench_cli, bench_run
from dryheave.baseline import baseline_budget
from dryheave.bench_run import PreviousRun
from dryheave.benches import create_bench, load_bench
from dryheave.cases import FollowUpStep
from dryheave.cli import build_parser
from dryheave.compaction import prune_failed_launches
from dryheave.drivers.base import DeliveryUncertain
from dryheave.drivers.models import Observation
from dryheave.errors import ConflictError, InputError, MissingSkillError, SnapshotChangedError
from dryheave.host import HostContext
from dryheave.journals import RunStore
from dryheave.models import AgentKind
from dryheave.profiles import load_profile
from dryheave.reports import report_run
from dryheave.role_choices import parse_variant
from dryheave.runner import FollowUpPlan, run_bench
from dryheave.runner_models import RunBudget, RunOptions
from dryheave.runner_state import ExecutionJournal
from dryheave.workspaces import Workspace, initialize_workspace

REVIEW = FollowUpPlan(
    {"case": (FollowUpStep("fix-follow-up-1", "fix", "/code-review --quick", None),)},
    (),
)
NO_FOLLOW_UPS = FollowUpPlan({}, ())
HOST = HostContext({}, Path("/nonexistent-home"))
SONNET = "sonnet=claude-sonnet-4-6@low"


def _bench(store, bench_workspace, *argv):
    args = build_parser().parse_args(["bench", *argv])
    args.benchmark_workspace = bench_workspace
    return args.handler(args, store)


def _bench_file(bench_workspace, name="models"):
    return json.loads((bench_workspace.benches_dir / f"{name}.json").read_text())


def _graded_baseline(store, graded_benchmark):
    case_id = store.resolve(graded_benchmark.cases[0])
    store.set_alias("graded", case_id)
    return case_id, baseline_run(store, graded_benchmark, case_id)


@pytest.mark.integration
def test_bench_create_records_the_newest_passed_baseline_and_skipped_without_one(
    store, graded_benchmark, bench_workspace, capsys
):
    _, run_id = _graded_baseline(store, graded_benchmark)
    variants = ("--variant", SONNET, "--variant", "terra=codex:gpt-5.6-terra@high")
    result = _bench(
        store, bench_workspace, "create", "models", "--case", "graded", "--case", "task", *variants
    )
    written = _bench_file(bench_workspace)
    assert written["cases"] == [
        {"case": "graded", "baseline": run_id},
        {"case": "task", "baseline": "skipped"},
    ]
    assert written["variants"] == [
        {
            "name": "sonnet",
            "agent": "claude",
            "model": "claude-sonnet-4-6",
            "effort": "low",
            "removed_mcp_servers": [],
        },
        {
            "name": "terra",
            "agent": "codex",
            "model": "gpt-5.6-terra",
            "effort": "high",
            "removed_mcp_servers": [],
        },
    ]
    assert (written["judge"], written["done_check_judge"]) == ("claude-sonnet-4-6@medium", None)
    assert (result["commit_paths"], result["message"], result["next"]) == (
        ["benches/models.json"],
        "bench: create models",
        "dryheave bench run models --check-only",
    )
    err = capsys.readouterr().err
    assert f"dryheave bench: case graded: baseline run {run_id}\n" in err
    assert "dryheave bench: case task: No baseline: case untested, default budgets.\n" in err
    with pytest.raises(ConflictError, match="pass --replace"):
        _bench(store, bench_workspace, "create", "models", "--case", "task", "--variant", SONNET)


def test_bench_create_refuses_a_case_that_is_not_frozen(store, benchmark, bench_workspace):
    with pytest.raises(InputError, match="Case draft is not frozen; freeze draft first"):
        _bench(store, bench_workspace, "create", "models", "--case", "draft", "--variant", SONNET)
    assert not bench_workspace.benches_dir.exists()


def test_bench_create_records_its_settings_and_refuses_figures_it_would_derive(
    store, benchmark, bench_workspace
):
    _bench(
        store,
        bench_workspace,
        "create",
        "models",
        "--case",
        "task",
        "--variant",
        SONNET,
        "--no-follow-ups",
        "--max-done-checks",
        "0",
        "--done-check-judge",
        "claude-haiku-4-5",
        "--repetitions",
        "3",
    )
    written = _bench_file(bench_workspace)
    assert (written["follow_ups"], written["repetitions"], written["done_check_judge"]) == (
        False,
        3,
        "claude-haiku-4-5",
    )
    assert written["budget"] == {"max_turns": 60, "max_user_replies": 40, "max_done_checks": 0}
    derived = ("--budget-from-baseline", "--replace")
    with pytest.raises(InputError, match="drop max_turns"):
        _bench(
            store,
            bench_workspace,
            "create",
            "models",
            "--case",
            "task",
            "--variant",
            SONNET,
            "--max-turns",
            "12",
            *derived,
        )
    with pytest.raises(
        InputError, match=r"no case has a baseline run \(task\).*drop --budget-from-baseline\."
    ):
        _bench(
            store,
            bench_workspace,
            "create",
            "models",
            "--case",
            "task",
            "--variant",
            SONNET,
            *derived,
        )


@pytest.mark.integration
def test_a_budget_from_baselines_without_any_baseline_is_created_once_a_baseline_ran(
    store, graded_benchmark, bench_workspace
):
    case_id = store.resolve(graded_benchmark.cases[0])
    store.set_alias("graded", case_id)
    create = ("create", "models", "--case", "graded", "--variant", SONNET)
    with pytest.raises(
        InputError,
        match=r"no case has a baseline run \(graded\); run `dryheave baseline CASE --agent AGENT` "
        r"first, then create the bench again with `dryheave bench create models \.\.\. --replace`",
    ):
        _bench(store, bench_workspace, *create, "--budget-from-baseline")
    run_id = baseline_run(store, graded_benchmark, case_id)
    _bench(store, bench_workspace, *create, "--budget-from-baseline", "--replace")
    assert _bench_file(bench_workspace)["cases"] == [{"case": "graded", "baseline": run_id}]


@pytest.mark.integration
def test_bench_run_on_two_cases_with_one_baseline_derives_that_case_budget_only(
    store, graded_benchmark, bench_workspace, launched, monkeypatch, capsys
):
    case_id, run_id = _graded_baseline(store, graded_benchmark)
    checked = []
    monkeypatch.setattr(
        bench_cli,
        "check_baseline",
        lambda _store, run, _bench_id, case, **_kw: checked.append((run, case)),
    )
    _bench(
        store,
        bench_workspace,
        "create",
        "models",
        "--case",
        "graded",
        "--case",
        "task",
        "--variant",
        SONNET,
        "--budget-from-baseline",
    )
    with pytest.raises(Executed):
        _bench(store, bench_workspace, "run", "models")
    ((bench_id, resume, options),) = launched["executed"]
    assert resume is None
    assert checked == [(run_id, case_id)]
    assert (options.budget, options.budgets, options.baseline_runs, options.follow_ups) == (
        RunBudget(),
        {case_id: baseline_budget(store, run_id, case_name="graded", bench_name="models").budget},
        {case_id: run_id},
        True,
    )
    bench = load_bench(store, bench_id)
    assert (bench.name, bench.bench_file, bench.case_ids) == (
        "models",
        True,
        (case_id, store.resolve("task")),
    )
    err = capsys.readouterr().err
    assert "No baseline: case untested, default budgets. Cases without a baseline: task" in err
    assert f"case graded: budget from baseline {run_id}" in err


@pytest.mark.integration
@pytest.mark.parametrize("flags", [("--no-follow-ups",), ("--max-done-checks", "0")])
def test_bench_create_refuses_budget_from_baseline_with_follow_ups_off(
    store, graded_benchmark, bench_workspace, flags
):
    _graded_baseline(store, graded_benchmark)
    with pytest.raises(InputError, match="drop"):
        _bench(
            store,
            bench_workspace,
            "create",
            "models",
            "--case",
            "graded",
            "--variant",
            SONNET,
            "--budget-from-baseline",
            *flags,
        )
    assert not (bench_workspace.benches_dir / "models.json").exists()


@pytest.mark.integration
def test_bench_without_follow_ups_runs_against_a_baseline_that_ran_with_them(
    store, graded_benchmark, bench_workspace, launched, monkeypatch
):
    case_id = store.resolve(graded_benchmark.cases[0])
    store.set_alias("graded", case_id)
    real_draft = bench_cli.bench_draft
    monkeypatch.setattr(
        bench_cli,
        "bench_draft",
        lambda *args, **kwargs: real_draft(*args, **kwargs).model_copy(
            update={
                "simulated_user": graded_benchmark.simulated_user,
                "scoring": graded_benchmark.scoring,
            }
        ),
    )
    run_id = baseline_run(
        store,
        graded_benchmark,
        case_id,
        options=RunOptions(mode="offline-fixture", follow_ups=True),
    )
    _bench(
        store,
        bench_workspace,
        "create",
        "models",
        "--case",
        "graded",
        "--variant",
        SONNET,
        "--no-follow-ups",
    )
    assert _bench_file(bench_workspace)["cases"] == [{"case": "graded", "baseline": run_id}]
    result = _bench(store, bench_workspace, "run", "models", "--check-only")
    assert result["launch_check"] == "ready"
    with pytest.raises(Executed):
        _bench(store, bench_workspace, "run", "models")
    ((_, _, options),) = launched["executed"]
    assert (options.follow_ups, options.baseline_runs) == (False, {case_id: run_id})


@pytest.mark.integration
def test_bench_run_refuses_a_baseline_for_an_older_version_of_the_case_until_it_is_rerun(
    store, graded_benchmark, bench_workspace, launched, monkeypatch
):
    from conftest import put_changed

    real_draft = bench_cli.bench_draft
    monkeypatch.setattr(
        bench_cli,
        "bench_draft",
        lambda *args, **kwargs: real_draft(*args, **kwargs).model_copy(
            update={
                "simulated_user": graded_benchmark.simulated_user,
                "scoring": graded_benchmark.scoring,
            }
        ),
    )
    case_id, _ = _graded_baseline(store, graded_benchmark)
    _bench(store, bench_workspace, "create", "models", "--case", "graded", "--variant", SONNET)
    newer = put_changed(
        store, case_id, lambda case: case.model_copy(update={"title": "Greeting, again"})
    )
    store.set_alias("graded", newer, replace=True)
    with pytest.raises(
        InputError,
        match=r"the baseline is for an older version of graded; run "
        r"`dryheave baseline graded --agent AGENT` again, then recreate the bench with "
        r"`dryheave bench create models \.\.\. --replace`",
    ):
        _bench(store, bench_workspace, "run", "models")
    assert launched["executed"] == []
    rerun = baseline_run(store, graded_benchmark.model_copy(update={"cases": (newer,)}), newer)
    _bench(
        store,
        bench_workspace,
        "create",
        "models",
        "--case",
        "graded",
        "--variant",
        SONNET,
        "--replace",
    )
    assert _bench_file(bench_workspace)["cases"] == [{"case": "graded", "baseline": rerun}]
    assert (
        _bench(store, bench_workspace, "run", "models", "--check-only")["launch_check"] == "ready"
    )


def test_bench_run_refuses_a_case_folder_edited_since_its_freeze(
    store, benchmark, bench_workspace, launched
):
    folder = case_folder(store, store.resolve("task"), bench_workspace.cases_dir / "task")
    _bench(store, bench_workspace, "create", "models", "--case", "task", "--variant", SONNET)
    result = _bench(store, bench_workspace, "run", "models", "--check-only")
    assert result["launch_check"] == "ready"
    toml = folder / "case.toml"
    toml.write_text(toml.read_text().replace("title = ", 'title = "Edited"\n# ', 1))
    with pytest.raises(InputError, match="cases/task changed since it was frozen; freeze task"):
        _bench(store, bench_workspace, "run", "models")
    assert launched["executed"] == []


def test_bench_run_refuses_a_case_named_by_object_id(store, benchmark, bench_workspace):
    case_id = store.resolve("task")
    with pytest.raises(InputError, match=f"not by object ID {case_id}"):
        bench_cli.current_case(store, bench_workspace, case_id)


def test_bench_create_refuses_a_case_named_by_object_id_and_accepts_its_name(
    store, benchmark, bench_workspace
):
    case_id = store.resolve("task")
    create = ("create", "models", "--variant", SONNET, "--case")
    with pytest.raises(InputError, match=f"not by object ID {case_id}"):
        _bench(store, bench_workspace, *create, case_id)
    _bench(store, bench_workspace, *create, "task")
    assert _bench_file(bench_workspace)["cases"] == [{"case": "task", "baseline": "skipped"}]


@pytest.mark.parametrize(
    ("recorded", "told"),
    [(None, []), ("/opt/old", ["tui_test in dryheave.toml is no longer used"])],
)
def test_bench_run_says_when_a_recorded_tui_test_is_unused(
    bench_workspace, monkeypatch, recorded, told
):
    def stop(_settings):
        raise InputError("stop here")

    monkeypatch.setattr(bench_cli, "_native_runtime", stop)
    config = bench_workspace.config.model_copy(update={"tui_test": recorded})
    workspace = Workspace(bench_workspace.root, config)
    said = []
    with pytest.raises(InputError, match="stop here"):
        bench_cli.run_request(
            bench_cli.RunSettings(workspace, progress=said.append), None, None, HOST
        )
    assert [line.partition(":")[0] for line in said] == told


def test_bench_run_resumes_its_unfinished_run_and_refuses_a_changed_bench_without_new_run(
    store, benchmark, bench_workspace, launched, monkeypatch
):
    runs = RunStore(store.root)

    def execute(_store, bench_id, resume, options, *, host, cases_dir, progress):
        launched["executed"].append((bench_id, resume, options))
        if resume is None:
            run_id = runs.create(bench_id)
            with runs.open(run_id) as journal:
                ExecutionJournal(journal).configure(options)
        raise Executed

    monkeypatch.setattr(bench_cli, "_execute", execute)
    create = ("create", "models", "--case", "task", "--variant", SONNET)
    _bench(store, bench_workspace, *create)
    with pytest.raises(Executed):
        _bench(store, bench_workspace, "run", "models")
    (unfinished,) = runs.list_runs()
    with pytest.raises(Executed):
        _bench(store, bench_workspace, "run", "models")
    assert launched["executed"][1][1:] == (unfinished, launched["executed"][0][2])
    _bench(
        store,
        bench_workspace,
        *create,
        "--repetitions",
        "2",
        "--variant",
        "haiku=claude-haiku-4-5",
        "--replace",
    )
    with pytest.raises(InputError) as refused:
        _bench(store, bench_workspace, "run", "models")
    assert str(refused.value).startswith(
        f"Bench models changed since its unfinished run {unfinished}: repetitions, "
        "variant haiku added. Restore benches/models.json to resume that run, or pass --new-run"
    )
    with pytest.raises(Executed):
        _bench(store, bench_workspace, "run", "models", "--new-run")
    assert len(launched["executed"]) == 3
    assert launched["executed"][2][1] is None


def test_bench_run_refuses_a_same_bench_whose_budget_differs_from_the_unfinished_run(
    store, benchmark, bench_workspace, launched, monkeypatch
):
    runs = RunStore(store.root)

    def execute(_store, bench_id, resume, options, *, host, cases_dir, progress):
        launched["executed"].append((bench_id, resume, options))
        if resume is None:
            run_id = runs.create(bench_id)
            with runs.open(run_id) as journal:
                ExecutionJournal(journal).configure(options)
        raise Executed

    monkeypatch.setattr(bench_cli, "_execute", execute)
    create = ("create", "models", "--case", "task", "--variant", SONNET)
    _bench(store, bench_workspace, *create)
    with pytest.raises(Executed):
        _bench(store, bench_workspace, "run", "models")
    (unfinished,) = runs.list_runs()
    _bench(store, bench_workspace, *create, "--max-turns", "30", "--replace")
    with pytest.raises(InputError) as refused:
        _bench(store, bench_workspace, "run", "models")
    assert str(refused.value).startswith(
        f"Bench models changed since its unfinished run {unfinished}: budget. "
        "Restore benches/models.json to resume that run, or pass --new-run"
    )
    with pytest.raises(Executed):
        _bench(store, bench_workspace, "run", "models", "--new-run")
    assert launched["executed"][-1][2].budget.max_turns == 30


def test_bench_run_names_a_price_table_change_and_offers_new_run(
    store, benchmark, bench_workspace, launched, monkeypatch
):
    runs = RunStore(store.root)

    def execute(_store, bench_id, resume, options, *, host, cases_dir, progress):
        launched["executed"].append((bench_id, resume, options))
        if resume is None:
            run_id = runs.create(bench_id)
            with runs.open(run_id) as journal:
                ExecutionJournal(journal).configure(options)
        raise Executed

    monkeypatch.setattr(bench_cli, "_execute", execute)
    _bench(store, bench_workspace, "create", "models", "--case", "task", "--variant", SONNET)
    with pytest.raises(Executed):
        _bench(store, bench_workspace, "run", "models")
    (unfinished,) = runs.list_runs()
    monkeypatch.setattr(bench_run, "builtin_price_table", lambda: None)
    with pytest.raises(InputError) as refused:
        _bench(store, bench_workspace, "run", "models")
    assert str(refused.value).startswith(
        f"Bench models has the same file but its inputs changed since its unfinished run "
        f"{unfinished}: price table. Resuming that run would mix them; pass --new-run to "
        "start a fresh run"
    )
    with pytest.raises(Executed):
        _bench(store, bench_workspace, "run", "models", "--new-run")


def test_bench_run_reuses_a_finished_run_unless_new_run_is_passed(
    store, benchmark, bench_workspace, launched, monkeypatch
):
    reported = []

    class Reported(Exception):
        pass

    def run_status(_store, run_id):
        reported.append(run_id)
        raise Reported

    monkeypatch.setattr(bench_cli, "run_status", run_status)
    monkeypatch.setattr(
        bench_cli, "resumable_run", lambda *_a, **_k: PreviousRun("1" * 32, finished=True)
    )
    _bench(store, bench_workspace, "create", "models", "--case", "task", "--variant", SONNET)
    with pytest.raises(Reported):
        _bench(store, bench_workspace, "run", "models")
    assert (launched["executed"], reported) == ([], ["1" * 32])
    with pytest.raises(Executed):
        _bench(store, bench_workspace, "run", "models", "--new-run")
    assert [resume for _, resume, _ in launched["executed"]] == [None]


def test_bench_run_check_only_routes_claude_and_codex_variants_to_their_own_agents(
    store, benchmark, bench_workspace, launched, tmp_path, monkeypatch
):
    monkeypatch.delenv("CODEX_AUTH_FILE", raising=False)
    monkeypatch.setenv("CODEX_HOME", str(live_codex_home(tmp_path)))
    variants = ("--variant", "luna=codex:gpt-5.6-luna@high", "--variant", SONNET)
    _bench(store, bench_workspace, "create", "models", "--case", "task", *variants)
    result = _bench(store, bench_workspace, "run", "models", "--check-only")
    assert {
        name: load_profile(store, profile).recipe.agent
        for name, profile in result["profiles"].items()
    } == {"luna": AgentKind.CODEX, "sonnet": AgentKind.CLAUDE}
    assert (len(launched["launch_checks"]), launched["executed"]) == (1, [])


def test_bench_run_names_every_missing_credential_before_launching(
    store, benchmark, bench_workspace, launched, tmp_path, monkeypatch
):
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
    monkeypatch.delenv("CODEX_AUTH_FILE", raising=False)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    _bench(
        store,
        bench_workspace,
        "create",
        "models",
        "--case",
        "task",
        "--variant",
        "luna=codex:gpt-5.6-luna@high",
    )
    with pytest.raises(InputError) as caught:
        _bench(store, bench_workspace, "run", "models")
    message = str(caught.value)
    assert message.startswith("Missing credentials; nothing was launched.\n")
    assert "- Claude for the simulated user and judges: CLAUDE_CODE_OAUTH_TOKEN" in message
    assert "- Codex for the agent under test: credential not visible to this process" in message
    assert launched == {"launch_checks": [], "executed": []}


def test_bench_commands_run_only_inside_a_workspace(store, benchmark):
    for argv in (("create", "models", "--case", "task", "--variant", SONNET), ("run", "models")):
        with pytest.raises(InputError, match="inside a dryheave init workspace"):
            _bench(store, None, *argv)


def test_bench_run_without_a_bench_file_says_how_to_create_it(store, bench_workspace):
    from dryheave.errors import NotFoundError

    with pytest.raises(NotFoundError, match="dryheave bench create models"):
        _bench(store, bench_workspace, "run", "models")


@pytest.mark.integration
def test_a_bench_run_report_is_named_after_the_bench(store, graded_benchmark, bench_workspace):
    bench_id = create_bench(store, graded_benchmark, bench_file=True)
    report = report_run(store, run_bench(store, bench_id, options=FIRST_SHOT, host=HOST).run_id)
    stem = (
        f"{graded_benchmark.name}-{report.created_at.astimezone(UTC):%Y-%m-%d}-{report.run_id[:6]}"
    )
    result = bench_cli._checkpoint_report(store, bench_workspace, report, "bench Greeting")
    assert result["commit_paths"] == [f"reports/{stem}.json", f"reports/{stem}.html"]
    assert result["message"] == f"bench Greeting: {report.run_id}"


def _run_launch_checks(store, variants, profiles, *, follow_ups=True, plan=NO_FOLLOW_UPS):
    bench_cli._launch_checks(
        store,
        variants,
        profiles,
        store.root / "rt",
        follow_ups=follow_ups,
        plan=plan,
        host=HostContext({"HOME": str(store.root)}, store.root),
        progress=bench_cli._progress,
    )


def _launch_checks(store, monkeypatch, check):
    roots = []

    def snapshots(root, variants, plan, *, environment, home):
        roots.append(root)
        return {}

    monkeypatch.setattr(bench_cli, "check_snapshots", snapshots)
    monkeypatch.setattr(bench_cli, "launch_check", check)
    with pytest.raises(InputError) as raised:
        _run_launch_checks(
            store, (parse_variant("sonnet=claude-sonnet-4-6@low"),), {"sonnet": "a" * 64}
        )
    return str(raised.value), roots[0]


def test_launch_check_failure_names_its_reason_and_retained_evidence(store, monkeypatch):
    def unsupported(*args, **kwargs):
        return Observation(
            state="unsupported",
            reason="The typing probe lost its terminal acknowledgement: lost.",
            text="> ",
        )

    message, root = _launch_checks(store, monkeypatch, unsupported)
    assert message.startswith(
        "Variant sonnet did not reach an empty prompt (unsupported: The typing probe lost its "
        f"terminal acknowledgement: lost.). Nothing was sent to a model. Evidence: {root}\n"
    )


def test_launch_check_transport_failure_names_its_retained_evidence(store, monkeypatch):
    def uncertain(*args, **kwargs):
        raise DeliveryUncertain("Terminal command ended without a delivery acknowledgement.")

    message, root = _launch_checks(store, monkeypatch, uncertain)
    assert message == (
        "Variant sonnet launch check lost its terminal transport (Terminal command ended without "
        f"a delivery acknowledgement.). Nothing was sent to a model. Evidence: {root}"
    )


def test_launch_checks_hold_the_native_lock_so_clean_cannot_prune_their_evidence(
    store, monkeypatch
):
    pruned = []

    def ready(store, profile, root, **kwargs):
        pruned.append(prune_failed_launches(store))
        return Observation(state="ready", reason="Composer is empty.", text="> ")

    monkeypatch.setattr(bench_cli, "check_snapshots", lambda *args, **kwargs: {})
    monkeypatch.setattr(bench_cli, "launch_check", ready)
    _run_launch_checks(
        store, (parse_variant("sonnet=claude-sonnet-4-6@low"),), {"sonnet": "a" * 64}
    )
    assert [item.status for item in pruned] == ["busy"]


@pytest.mark.parametrize("follow_ups", [True, False])
def test_launch_checks_probe_the_case_slash_prompts_with_the_snapshot_manifests(
    store, monkeypatch, follow_ups
):
    gated, seen = [], []
    manifests = {AgentKind.CODEX: codex_manifest("code-review")}

    def snapshots(root, variants, plan, *, environment, home):
        gated.append(([item.name for item in variants], plan, environment, home))
        return manifests

    def ready(store, profile, root, **kwargs):
        seen.append(
            (
                profile,
                kwargs["environment"],
                kwargs["manifests"],
                kwargs["follow_ups"],
                kwargs["commands"],
            )
        )
        return Observation(state="ready", reason="Composer is empty.", text="> ")

    monkeypatch.setattr(bench_cli, "check_snapshots", snapshots)
    monkeypatch.setattr(bench_cli, "launch_check", ready)
    _run_launch_checks(
        store,
        (parse_variant("a=codex:gpt-5.6-terra@low"), parse_variant("b=claude-haiku-4-5")),
        {"a": "a" * 64, "b": "b" * 64},
        follow_ups=follow_ups,
        plan=REVIEW,
    )
    environment = {"HOME": str(store.root)}
    assert gated == [(["a", "b"], REVIEW, environment, store.root)]
    assert seen == [
        (profile, environment, manifests, follow_ups, ("/code-review --quick",))
        for profile in ("a" * 64, "b" * 64)
    ]


def test_a_resumed_bench_run_missing_a_codex_skill_suggests_a_new_run(store, monkeypatch):
    def refuse(*args, **kwargs):
        raise MissingSkillError("Variant terra cannot run follow-up skill 'code-review'.")

    monkeypatch.setattr(bench_cli, "run_bench", refuse)
    options = RunOptions(follow_ups=True)
    with pytest.raises(MissingSkillError) as resumed:
        bench_cli._execute(
            store, "exp", "run-1", options, host=HOST, cases_dir=None, progress=bench_cli._progress
        )
    assert str(resumed.value) == (
        "Variant terra cannot run follow-up skill 'code-review'. If the skill was added to the "
        "live Codex config after run run-1 started, pass --new-run instead of resuming it."
    )
    assert (resumed.value.code, resumed.value.exit_code) == ("missing_skill", 2)
    with pytest.raises(MissingSkillError) as fresh:
        bench_cli._execute(
            store, "exp", None, options, host=HOST, cases_dir=None, progress=bench_cli._progress
        )
    assert str(fresh.value) == "Variant terra cannot run follow-up skill 'code-review'."


def test_a_resumed_bench_run_with_a_changed_snapshot_suggests_a_new_run(store, monkeypatch):
    hosts = []

    def refuse(*args, host, **kwargs):
        hosts.append(host)
        raise SnapshotChangedError("Live config snapshot changed after it was taken: /run")

    monkeypatch.setattr(bench_cli, "run_bench", refuse)
    options = RunOptions()
    with pytest.raises(SnapshotChangedError) as resumed:
        bench_cli._execute(
            store, "exp", "run-1", options, host=HOST, cases_dir=None, progress=bench_cli._progress
        )
    assert hosts == [HOST]
    assert str(resumed.value) == (
        "Live config snapshot changed after it was taken: /run Run run-1 cannot reuse its live "
        "config snapshot; pass --new-run to take a fresh one."
    )
    assert (resumed.value.code, resumed.value.exit_code) == ("snapshot_changed", 1)
    with pytest.raises(SnapshotChangedError) as fresh:
        bench_cli._execute(
            store, "exp", None, options, host=HOST, cases_dir=None, progress=bench_cli._progress
        )
    assert str(fresh.value) == "Live config snapshot changed after it was taken: /run"


def test_bench_completion_reports_the_run_files_as_commit_paths(
    tmp_path, short_runtime, monkeypatch
):
    bench_workspace = initialize_workspace(tmp_path / "ws", runtime_root=short_runtime)

    def write(_store, target, reports, setups, *, include_reasoning):
        assert (setups, include_reasoning) == ((None,), False)
        paths = tuple(
            target.reports_dir / f"{reports[0].run_id}.{kind}" for kind in ("json", "html")
        )
        for path in paths:
            path.parent.mkdir(exist_ok=True)
            path.write_text("{}")
        return paths

    monkeypatch.setattr(bench_cli, "write_workspace_report", write)
    result = bench_cli._checkpoint_report(None, bench_workspace, SimpleNamespace(run_id="r1"))
    assert result == {
        "commit_paths": ["reports/r1.json", "reports/r1.html"],
        "git_commit": "ask",
        "message": "bench: r1",
        "reports": [
            str(bench_workspace.reports_dir / "r1.json"),
            str(bench_workspace.reports_dir / "r1.html"),
        ],
    }


def test_bench_completion_survives_a_failed_report_write(tmp_path, short_runtime, monkeypatch):
    bench_workspace = initialize_workspace(tmp_path / "ws", runtime_root=short_runtime)

    def fail(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(bench_cli, "write_workspace_report", fail)
    result = bench_cli._checkpoint_report(None, bench_workspace, SimpleNamespace(run_id="r1"))
    assert result == {
        "commit_paths": [],
        "git_commit": "ask",
        "message": "bench: r1",
        "report_error": "disk full",
    }


def test_bench_outside_a_workspace_adds_nothing_to_its_result():
    assert bench_cli._checkpoint_report(None, None, SimpleNamespace(run_id="r1")) == {"reports": []}


def test_bench_next_hint_points_at_reports_only_inside_a_workspace(tmp_path, short_runtime):
    bench_workspace = initialize_workspace(tmp_path / "ws", runtime_root=short_runtime)
    assert bench_cli._next_hint("r1", bench_workspace) == (
        "dryheave view --open   # reports are in the workspace's reports/ folder"
    )
    assert bench_cli._next_hint("r1", None) == (
        "dryheave view --open   # or: dryheave report r1 --html report.html"
    )
