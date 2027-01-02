import pytest

from conftest import Executed, case_folder
from dryheave import baseline_cli, bench_cli
from dryheave.bench_run import PreviousRun
from dryheave.benches import load_bench
from dryheave.cli import build_parser
from dryheave.errors import InputError
from dryheave.profiles import load_profile
from dryheave.runner_models import RunBudget


def _args(bench_workspace, *extra):
    args = build_parser().parse_args(["baseline", "task", *extra])
    args.benchmark_workspace = bench_workspace
    return args


def _variant_recipe(store, bench_id):
    (variant,) = load_bench(store, bench_id).variants
    return variant.name, load_profile(store, variant.profile_id).recipe


def test_baseline_requires_the_agent_and_defaults_its_roles():
    with pytest.raises(InputError, match="--agent"):
        build_parser().parse_args(["baseline", "task"])
    args = build_parser().parse_args(["baseline", "task", "--agent", "codex"])
    assert (args.judge, args.simulated_user, args.model) == (
        "claude-sonnet-4-6@medium",
        "claude-sonnet-4-6@low",
        None,
    )


def test_baseline_runs_the_suggested_model_once_with_follow_ups_as_the_case_baseline(
    store, benchmark, bench_workspace, launched, capsys
):
    case_id = store.resolve("task")
    with pytest.raises(Executed):
        baseline_cli._baseline(_args(bench_workspace, "--agent", "claude"), store)
    ((bench_id, resume, options),) = launched["executed"]
    assert resume is None
    assert (options.baseline_of, options.follow_ups, options.budget) == (
        case_id,
        True,
        RunBudget(),
    )
    bench = load_bench(store, bench_id)
    assert (bench.case_ids, bench.repetitions) == ((case_id,), 1)
    name, recipe = _variant_recipe(store, bench_id)
    assert (name, recipe.model, recipe.effort) == ("baseline", "claude-haiku-5-5", "low")
    assert len(launched["launch_checks"]) == 1
    lines = capsys.readouterr().err.splitlines()
    assert [line.split(":")[1].strip() for line in lines[:5]] == [
        "turns",
        "minutes",
        "patch_lines",
        "must_criteria",
        "phases",
    ]
    assert lines[5].startswith("dryheave baseline: tier small: ")
    assert lines[6] == (
        "dryheave baseline: suggested model for a small case on claude: claude-haiku-5-5@low"
    )


def test_baseline_check_only_records_the_model_override_without_a_run(
    store, benchmark, bench_workspace, launched, capsys
):
    result = baseline_cli._baseline(
        _args(
            bench_workspace,
            "--agent",
            "claude",
            "--model",
            "claude-sonnet-5-5@high",
            "--check-only",
        ),
        store,
    )
    assert launched["executed"] == []
    assert (result["tier"], result["suggested_model"], result["model"]) == (
        "small",
        "claude-haiku-5-5@low",
        "claude-sonnet-5-5@high",
    )
    assert result["launch_check"] == "ready"
    assert len(result["reasons"]) == 6
    _, recipe = _variant_recipe(store, result["bench_id"])
    assert (recipe.model, recipe.effort) == ("claude-sonnet-5-5", "high")
    assert (
        capsys.readouterr()
        .err.splitlines()[-1]
        .endswith("claude-haiku-5-5@low; using claude-sonnet-5-5@high from --model")
    )


def test_baseline_starts_a_new_run_after_a_finished_one_and_resumes_an_unfinished_one(
    store, benchmark, bench_workspace, launched, monkeypatch
):
    previous = [PreviousRun("1" * 32, finished=True)]
    monkeypatch.setattr(bench_cli, "resumable_run", lambda *_args, **_kwargs: previous[0])
    with pytest.raises(Executed):
        baseline_cli._baseline(_args(bench_workspace, "--agent", "claude"), store)
    previous[0] = PreviousRun("2" * 32, finished=False)
    with pytest.raises(Executed):
        baseline_cli._baseline(_args(bench_workspace, "--agent", "claude"), store)
    assert [resume for _, resume, _ in launched["executed"]] == [None, "2" * 32]


def test_baseline_new_run_starts_fresh_instead_of_resuming_an_unfinished_run(
    store, benchmark, bench_workspace, launched, monkeypatch
):
    monkeypatch.setattr(
        bench_cli, "resumable_run", lambda *_args, **_kwargs: PreviousRun("2" * 32, finished=False)
    )
    with pytest.raises(Executed):
        baseline_cli._baseline(_args(bench_workspace, "--agent", "claude", "--new-run"), store)
    assert [resume for _, resume, _ in launched["executed"]] == [None]


def test_baseline_reports_launch_checks_and_capture_under_its_own_prefix(
    store, benchmark, bench_workspace, launched, monkeypatch, capsys
):
    def launch_checks(*_args, progress, **_kwargs):
        progress("launch check baseline: starting the agent without a prompt")

    def execute(*_args, progress, **_kwargs):
        progress("run 1 captured; grading")
        raise Executed

    monkeypatch.setattr(bench_cli, "_launch_checks", launch_checks)
    monkeypatch.setattr(bench_cli, "_execute", execute)
    with pytest.raises(Executed):
        baseline_cli._baseline(_args(bench_workspace, "--agent", "claude"), store)
    assert capsys.readouterr().err.splitlines()[-2:] == [
        "dryheave baseline: launch check baseline: starting the agent without a prompt",
        "dryheave baseline: run 1 captured; grading",
    ]


def test_baseline_names_every_missing_credential_before_launching(
    store, benchmark, bench_workspace, launched, monkeypatch, tmp_path
):
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
    monkeypatch.delenv("CODEX_AUTH_FILE", raising=False)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    with pytest.raises(InputError) as caught:
        baseline_cli._baseline(_args(bench_workspace, "--agent", "codex"), store)
    message = str(caught.value)
    assert message.startswith("Missing credentials; nothing was launched.\n")
    assert "- Claude for the simulated user and judges: CLAUDE_CODE_OAUTH_TOKEN" in message
    assert "- Codex for the agent under test: credential not visible to this process" in message
    assert launched == {"launch_checks": [], "executed": []}


def test_baseline_refuses_a_haiku_4_5_effort_override(store, benchmark, bench_workspace, launched):
    with pytest.raises(InputError, match=r"Haiku 4\.5 has no effort setting"):
        baseline_cli._baseline(
            _args(bench_workspace, "--agent", "claude", "--model", "claude-haiku-4-5@low"), store
        )


def test_baseline_runs_only_inside_a_workspace(store, benchmark):
    with pytest.raises(InputError, match="inside a dryheave init workspace"):
        baseline_cli._baseline(_args(None, "--agent", "claude"), store)


@pytest.mark.parametrize(
    "model",
    ["claude-sonnet-5-5@low,-mcp:github", "codex:gpt-5.6-terra", "claude-sonnet-5-5,-mcp:x"],
)
def test_baseline_refuses_a_model_override_that_changes_the_variant_or_agent(
    store, benchmark, bench_workspace, launched, model
):
    with pytest.raises(InputError, match="MODEL or MODEL@EFFORT"):
        baseline_cli._baseline(_args(bench_workspace, "--agent", "claude", "--model", model), store)
    assert launched == {"launch_checks": [], "executed": []}


@pytest.mark.parametrize("model", ["gpt-oss:20b", "anthropic.claude-sonnet-5-5-v1:0@high"])
def test_baseline_accepts_a_model_id_containing_a_colon(
    store, benchmark, bench_workspace, launched, model
):
    result = baseline_cli._baseline(
        _args(bench_workspace, "--agent", "claude", "--model", model, "--check-only"), store
    )
    _, recipe = _variant_recipe(store, result["bench_id"])
    assert f"{recipe.model}@{recipe.effort}".removesuffix("@None") == model


def test_baseline_refuses_a_case_folder_edited_since_its_freeze(
    store, benchmark, bench_workspace, launched
):
    folder = case_folder(store, store.resolve("task"), bench_workspace.cases_dir / "task")
    toml = folder / "case.toml"
    toml.write_text(toml.read_text().replace("title = ", 'title = "Edited"\n# ', 1))
    with pytest.raises(InputError, match="cases/task changed since it was frozen; freeze task"):
        baseline_cli._baseline(_args(bench_workspace, "--agent", "claude"), store)
    assert launched["executed"] == []


def test_baseline_pi_requires_explicit_model_and_records_no_suggestion(
    store, benchmark, bench_workspace, launched, monkeypatch, capsys
):
    pi_home = bench_workspace.root.parent / "pi-home"
    pi_home.mkdir()
    (pi_home / "models.json").write_text("{}")
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    with pytest.raises(InputError, match="--agent pi requires an explicit --model"):
        baseline_cli._baseline(_args(bench_workspace, "--agent", "pi"), store)
    result = baseline_cli._baseline(
        _args(
            bench_workspace,
            "--agent",
            "pi",
            "--model",
            "localstub/stub-local@off",
            "--check-only",
        ),
        store,
    )
    assert launched["executed"] == []
    assert result["suggested_model"] is None
    assert result["model"] == "localstub/stub-local@off"
    _, recipe = _variant_recipe(store, result["bench_id"])
    assert (recipe.agent.value, recipe.model, recipe.effort) == (
        "pi",
        "localstub/stub-local",
        "off",
    )
    assert "using localstub/stub-local@off from --model on pi" in capsys.readouterr().err
