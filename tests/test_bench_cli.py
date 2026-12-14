from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import codex_manifest, live_codex_home
from dryheave import bench_cli
from dryheave.bench_run import parse_variant
from dryheave.cases import FollowUpStep
from dryheave.cli import build_parser
from dryheave.drivers.base import DeliveryUncertain
from dryheave.drivers.models import Observation
from dryheave.errors import InputError, MissingSkillError, SnapshotChangedError
from dryheave.host import HostContext
from dryheave.models import AgentKind
from dryheave.profiles import load_profile
from dryheave.runner import FollowUpPlan
from dryheave.runner_models import RunBudget, RunOptions
from dryheave.workspaces import initialize_workspace

REVIEW = FollowUpPlan(
    {"case": (FollowUpStep("fix-follow-up-1", "fix", "/code-review --quick", None),)},
    (),
)
NO_FOLLOW_UPS = FollowUpPlan({}, ())
HOST = HostContext({}, Path("/nonexistent-home"))


def _parse_bench(*extra):
    return build_parser().parse_args(
        ["bench", "a-case", "--variant", "sonnet=claude-sonnet-4-6@low", *extra]
    )


def test_bench_follow_ups_defaults_on_and_no_follow_ups_turns_it_off():
    assert _parse_bench().follow_ups is True
    assert _parse_bench("--no-follow-ups").follow_ups is False


def test_bench_accepts_zero_done_checks():
    assert _parse_bench("--max-done-checks", "0").max_done_checks == 0


def test_bench_done_check_judge_defaults_to_none_and_parses_model_effort():
    assert _parse_bench().done_check_judge is None
    assert (
        _parse_bench("--done-check-judge", "claude-haiku-4-5@low").done_check_judge
        == "claude-haiku-4-5@low"
    )


def test_bench_budget_flags_default_to_the_run_budget_and_parse_overrides(store):
    assert bench_cli._budget(_parse_bench(), store) == RunBudget()
    chosen = _parse_bench("--max-turns", "12", "--max-user-replies", "8", "--max-done-checks", "5")
    assert bench_cli._budget(chosen, store) == RunBudget(
        max_turns=12, max_user_replies=8, max_done_checks=5
    )
    assert _parse_bench("--budget-from-baseline", "a" * 32).budget_from_baseline == "a" * 32


def test_bench_budget_from_refuses_explicit_budget_flags(store):
    args = _parse_bench("--budget-from-baseline", "a" * 32, "--max-turns", "12")
    with pytest.raises(InputError, match="drop --max-turns"):
        bench_cli._budget(args, store)


def test_bench_budget_from_prints_and_returns_the_derived_budget(store, monkeypatch, capsys):
    from dryheave.bench_run import BaselineBudget

    derived = BaselineBudget(
        run_id="a" * 32,
        turns=4,
        user_replies=2,
        done_checks=3,
        budget=RunBudget(max_turns=11, max_user_replies=8, max_done_checks=10),
    )
    monkeypatch.setattr(bench_cli, "baseline_budget", lambda _store, run_id: derived)
    assert (
        bench_cli._budget(_parse_bench("--budget-from-baseline", "a" * 32), store) == derived.budget
    )
    assert (
        "budget from baseline " + "a" * 32 + ": it used 4 turns, 2 simulated user replies and 3 "
        "done checks; this run allows 11 turns, 8 simulated user replies and 10 done checks"
    ) in capsys.readouterr().err


def test_bench_freezes_its_budget_in_the_run_options(store, benchmark, tmp_path, monkeypatch):
    executed = []

    class Executed(Exception):
        pass

    def execute(store, bench_id, resume, options, *, host):
        executed.append(options)
        raise Executed

    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "reference-only")
    monkeypatch.setattr(
        bench_cli, "_native_paths", lambda args: (store.root / "rt", store.root / "tui-test")
    )
    monkeypatch.setattr(bench_cli, "_execute", execute)
    args = _bench_args(benchmark.cases[0], "sonnet=claude-sonnet-4-6@low")
    args.check_only, args.max_turns, args.max_user_replies = False, 12, 8
    with pytest.raises(Executed):
        bench_cli._bench(args, store)
    (options,) = executed
    assert (options.follow_ups, options.budget) == (
        True,
        RunBudget(max_turns=12, max_user_replies=8, max_done_checks=20),
    )


def test_bench_freezes_its_options_when_resuming_a_run_that_saved_none(
    store, benchmark, monkeypatch
):
    from dryheave.journals import RunStore
    from dryheave.runner_state import ExecutionJournal

    executed = []

    class Executed(Exception):
        pass

    def execute(store, bench_id, resume, options, *, host):
        executed.append((bench_id, resume, options))
        raise Executed

    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "reference-only")
    monkeypatch.setattr(
        bench_cli, "_native_paths", lambda args: (store.root / "rt", store.root / "tui-test")
    )
    monkeypatch.setattr(bench_cli, "_execute", execute)
    args = _bench_args(benchmark.cases[0], "sonnet=claude-sonnet-4-6@low")
    args.check_only, args.max_turns = False, 12
    with pytest.raises(Executed):
        bench_cli._bench(args, store)
    bench_id, _, fresh = executed[0]
    runs = RunStore(store.root)
    unconfigured = runs.create(bench_id)
    with pytest.raises(Executed):
        bench_cli._bench(args, store)
    assert executed[1] == (bench_id, unconfigured, fresh)
    with runs.open(unconfigured) as journal:
        ExecutionJournal(journal).configure(fresh)
    with pytest.raises(Executed):
        bench_cli._bench(args, store)
    assert executed[2] == (bench_id, unconfigured, None)


def test_bench_records_a_baseline_derived_budget_and_the_baseline_run(
    store, benchmark, monkeypatch
):
    from dryheave.bench_run import BaselineBudget

    executed = []

    class Executed(Exception):
        pass

    def execute(store, bench_id, resume, options, *, host):
        executed.append(options)
        raise Executed

    derived = RunBudget(max_turns=11, max_user_replies=8, max_done_checks=6)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "reference-only")
    monkeypatch.setattr(
        bench_cli, "_native_paths", lambda args: (store.root / "rt", store.root / "tui-test")
    )
    monkeypatch.setattr(bench_cli, "_execute", execute)
    monkeypatch.setattr(
        bench_cli,
        "baseline_budget",
        lambda _store, run_id: BaselineBudget(run_id, 4, 2, 1, derived),
    )
    monkeypatch.setattr(bench_cli, "check_baseline_matches", lambda *_args, **_kwargs: None)
    args = _bench_args(benchmark.cases[0], "sonnet=claude-sonnet-4-6@low")
    args.check_only, args.budget_from_baseline = False, "f" * 32
    with pytest.raises(Executed):
        bench_cli._bench(args, store)
    (options,) = executed
    assert (options.budget, options.baseline_run) == (derived, "f" * 32)


def test_bench_refuses_a_baseline_that_does_not_match_the_benchmark(store, benchmark, monkeypatch):
    from dryheave.bench_run import BaselineBudget

    def mismatched(_store, run_id, bench_id, *, follow_ups):
        raise InputError(f"Baseline run {run_id} used a different case.")

    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "reference-only")
    monkeypatch.setattr(
        bench_cli,
        "baseline_budget",
        lambda _store, run_id: BaselineBudget(run_id, 4, 2, 1, RunBudget()),
    )
    monkeypatch.setattr(
        bench_cli, "_native_paths", lambda args: (store.root / "rt", store.root / "tui-test")
    )
    monkeypatch.setattr(bench_cli, "check_baseline_matches", mismatched)
    monkeypatch.setattr(
        bench_cli, "_execute", lambda *_a, **_k: pytest.fail("A mismatched baseline must not run.")
    )
    args = _bench_args(benchmark.cases[0], "sonnet=claude-sonnet-4-6@low")
    args.check_only, args.budget_from_baseline = False, "f" * 32
    with pytest.raises(InputError, match="different case"):
        bench_cli._bench(args, store)


def _run_launch_checks(store, variants, profiles, *, follow_ups=True, plan=NO_FOLLOW_UPS):
    bench_cli._launch_checks(
        store,
        variants,
        profiles,
        (store.root / "rt", store.root / "tui-test"),
        follow_ups=follow_ups,
        plan=plan,
        host=HostContext({"HOME": str(store.root)}, store.root),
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


def test_bench_with_a_codex_variant_refuses_a_missing_codex_auth_file(
    store, tmp_path, monkeypatch, capsys
):
    from dryheave.cli import main

    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "reference-only")
    monkeypatch.delenv("CODEX_AUTH_FILE", raising=False)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.setattr(bench_cli, "check_case", lambda store, reference, judged: "case")
    code = main(
        [
            "--store",
            str(store.root),
            "bench",
            "a-case",
            "--variant",
            "luna=codex:gpt-5.6-luna@high",
        ]
    )
    assert code == 2
    assert f"Codex auth file {tmp_path / 'codex-home' / 'auth.json'} does not exist" in (
        capsys.readouterr().err
    )


def test_bench_parses_the_codex_executable():
    assert _parse_bench().codex == "codex"
    assert _parse_bench("--codex", "/opt/codex").codex == "/opt/codex"


def _bench_args(case, *variants, codex="codex"):
    return Namespace(
        case=case,
        variant=list(variants),
        judge=None,
        done_check_judge=None,
        follow_ups=True,
        simulated_user="claude-sonnet-4-6@low",
        max_turns=None,
        max_user_replies=None,
        max_done_checks=None,
        budget_from_baseline=None,
        repetitions=1,
        seed=0,
        claude="/opt/claude",
        codex=codex,
        check_only=True,
        skip_launch_check=True,
        new_run=False,
    )


def test_bench_routes_claude_and_codex_variants_to_their_own_executables(
    store, benchmark, tmp_path, monkeypatch
):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "reference-only")
    monkeypatch.delenv("CODEX_AUTH_FILE", raising=False)
    monkeypatch.setenv("CODEX_HOME", str(live_codex_home(tmp_path)))
    monkeypatch.setattr(
        bench_cli, "_native_paths", lambda args: (store.root / "rt", store.root / "tui-test")
    )
    result = bench_cli._bench(
        _bench_args(
            benchmark.cases[0],
            "luna=codex:gpt-5.6-luna@high",
            "sonnet=claude-sonnet-4-6@low",
            codex="/opt/codex",
        ),
        store,
    )
    assert {
        name: load_profile(store, profile).recipe.executable
        for name, profile in result["profiles"].items()
    } == {"luna": "/opt/codex", "sonnet": "/opt/claude"}


def test_a_claude_only_bench_needs_no_codex_auth_file(store, benchmark, tmp_path, monkeypatch):
    empty = tmp_path / "no-codex"
    empty.mkdir()
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "reference-only")
    monkeypatch.delenv("CODEX_AUTH_FILE", raising=False)
    monkeypatch.setenv("CODEX_HOME", str(empty))
    monkeypatch.setattr(
        bench_cli, "_native_paths", lambda args: (store.root / "rt", store.root / "tui-test")
    )
    result = bench_cli._bench(
        _bench_args(benchmark.cases[0], "sonnet=claude-sonnet-4-6@low"), store
    )
    assert list(result["profiles"]) == ["sonnet"]
    assert load_profile(store, result["profiles"]["sonnet"]).recipe.agent == AgentKind.CLAUDE


def test_a_resumed_bench_run_missing_a_codex_skill_suggests_a_new_run(store, monkeypatch):
    def refuse(*args, **kwargs):
        raise MissingSkillError("Variant terra cannot run follow-up skill 'code-review'.")

    monkeypatch.setattr(bench_cli, "run_bench", refuse)
    options = RunOptions(follow_ups=True)
    with pytest.raises(MissingSkillError) as resumed:
        bench_cli._execute(store, "exp", "run-1", options, host=HOST)
    assert str(resumed.value) == (
        "Variant terra cannot run follow-up skill 'code-review'. If the skill was added to the "
        "live Codex config after run run-1 started, pass --new-run instead of resuming it."
    )
    assert (resumed.value.code, resumed.value.exit_code) == ("missing_skill", 2)
    with pytest.raises(MissingSkillError) as fresh:
        bench_cli._execute(store, "exp", None, options, host=HOST)
    assert str(fresh.value) == "Variant terra cannot run follow-up skill 'code-review'."


def test_a_resumed_bench_run_with_a_changed_snapshot_suggests_a_new_run(store, monkeypatch):
    hosts = []

    def refuse(*args, host, **kwargs):
        hosts.append(host)
        raise SnapshotChangedError("Live config snapshot changed after it was taken: /run")

    monkeypatch.setattr(bench_cli, "run_bench", refuse)
    options = RunOptions()
    with pytest.raises(SnapshotChangedError) as resumed:
        bench_cli._execute(store, "exp", "run-1", options, host=HOST)
    assert hosts == [HOST]
    assert str(resumed.value) == (
        "Live config snapshot changed after it was taken: /run Run run-1 cannot reuse its live "
        "config snapshot; pass --new-run to take a fresh one."
    )
    assert (resumed.value.code, resumed.value.exit_code) == ("snapshot_changed", 1)
    with pytest.raises(SnapshotChangedError) as fresh:
        bench_cli._execute(store, "exp", None, options, host=HOST)
    assert str(fresh.value) == "Live config snapshot changed after it was taken: /run"


def test_bench_completion_reports_the_run_files_as_commit_paths(
    tmp_path, short_runtime, monkeypatch
):
    workspace = initialize_workspace(tmp_path / "ws", runtime_root=short_runtime)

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
    result = bench_cli._checkpoint_report(None, workspace, SimpleNamespace(run_id="r1"))
    assert result == {
        "commit_paths": ["reports/r1.json", "reports/r1.html"],
        "git_commit": "ask",
        "message": "bench: r1",
        "reports": [str(workspace.reports_dir / "r1.json"), str(workspace.reports_dir / "r1.html")],
    }


def test_bench_completion_survives_a_failed_report_write(tmp_path, short_runtime, monkeypatch):
    workspace = initialize_workspace(tmp_path / "ws", runtime_root=short_runtime)

    def fail(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(bench_cli, "write_workspace_report", fail)
    result = bench_cli._checkpoint_report(None, workspace, SimpleNamespace(run_id="r1"))
    assert result == {
        "commit_paths": [],
        "git_commit": "ask",
        "message": "bench: r1",
        "report_error": "disk full",
    }


def test_bench_outside_a_workspace_adds_nothing_to_its_result():
    assert bench_cli._checkpoint_report(None, None, SimpleNamespace(run_id="r1")) == {"reports": []}


def test_bench_next_hint_points_at_reports_only_inside_a_workspace(tmp_path, short_runtime):
    workspace = initialize_workspace(tmp_path / "ws", runtime_root=short_runtime)
    assert bench_cli._next_hint("r1", workspace) == (
        "dryheave view --open   # reports are in the workspace's reports/ folder"
    )
    assert bench_cli._next_hint("r1", None) == (
        "dryheave view --open   # or: dryheave report r1 --html report.html"
    )
