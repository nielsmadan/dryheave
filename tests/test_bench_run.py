import os
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

import pytest
from pydantic import ValidationError

from conftest import (
    codex_manifest,
    live_codex_home,
    put_changed,
    with_follow_ups,
)
from dryheave.attempt_layout import WORKSPACE
from dryheave.bench_models import ScoringConfig
from dryheave.bench_run import (
    attempt_progress_lines,
    bench_draft,
    capture_variants,
    resumable_run,
    summarize,
    summary_live_config,
)
from dryheave.benches import create_bench, load_bench, load_role
from dryheave.codex_policy import CODEX_SANDBOX_ARGUMENTS
from dryheave.drivers.base import DeliveryUncertain
from dryheave.errors import InputError
from dryheave.journals import RunStore
from dryheave.live_config import live_source, snapshot_directory, snapshot_live_config
from dryheave.models import AgentKind, EnvironmentReference, JournalEvent, ObjectKind
from dryheave.pricing import builtin_price_table
from dryheave.profile_launch import LiveSnapshots
from dryheave.profile_models import LiveConfigManifest, RuntimeFileReference
from dryheave.profiles import load_profile
from dryheave.report_models import (
    AttemptReport,
    AttemptTopline,
    Distribution,
    GroupMetrics,
    MetricSummary,
    RunReport,
)
from dryheave.repositories import Git, SnapshotLimits, create_empty_repository
from dryheave.result_models import (
    CriterionResult,
    Grading,
    RoleMetrics,
    UsageCharge,
)
from dryheave.role_choices import (
    JUDGE_BUDGET,
    RoleChoice,
    VariantChoice,
    claude_role_recipe,
    parse_variant,
    variant_recipe,
)
from dryheave.runner_models import RunBudget, RunOptions
from dryheave.serialization import canonical_json

EXECUTABLES = {AgentKind.CLAUDE: "claude", AgentKind.CODEX: "codex"}


def test_variant_profiles_are_live_trusted_and_validate_effort(store):
    haiku = VariantChoice("haiku", AgentKind.CLAUDE, RoleChoice("claude-haiku-4-5", None), ())
    sonnet = VariantChoice(
        "sonnet", AgentKind.CLAUDE, RoleChoice("claude-sonnet-4-6", "low"), ("jina",)
    )
    profiles = capture_variants(store, (haiku, sonnet), EXECUTABLES)
    recipe = load_profile(store, profiles["sonnet"]).recipe
    assert (recipe.config_source, recipe.workspace_trust, recipe.removed_mcp_servers) == (
        "live",
        "trusted",
        ("jina",),
    )
    assert capture_variants(store, (haiku,), EXECUTABLES)["haiku"] == profiles["haiku"]
    with pytest.raises(ValidationError):
        variant_recipe(
            VariantChoice("bad", AgentKind.CLAUDE, RoleChoice("claude-haiku-4-5", "low"), ()),
            "claude",
        )
    with pytest.raises(InputError, match="unique"):
        capture_variants(store, (haiku, haiku), EXECUTABLES)


def test_codex_variant_profiles_run_live_codex_with_full_access_and_bound_auth(store):
    terra = parse_variant("terra-high=codex:gpt-5.6-terra@high")
    sonnet = parse_variant("sonnet=claude-sonnet-4-6@low")
    profiles = capture_variants(
        store, (terra, sonnet), {AgentKind.CLAUDE: "claude", AgentKind.CODEX: "/opt/codex"}
    )
    recipe = load_profile(store, profiles["terra-high"]).recipe
    assert (
        recipe.agent,
        recipe.executable,
        recipe.model,
        recipe.effort,
        recipe.config_source,
        recipe.workspace_trust,
        recipe.arguments,
        recipe.environment,
    ) == (
        AgentKind.CODEX,
        "/opt/codex",
        "gpt-5.6-terra",
        "high",
        "live",
        "trusted",
        CODEX_SANDBOX_ARGUMENTS,
        (),
    )
    assert recipe.runtime_files == (
        RuntimeFileReference(
            name="codex-auth",
            source_path_environment=EnvironmentReference(name="CODEX_AUTH_FILE"),
            acknowledge_source_writes=True,
            default_source="codex-home",
        ),
    )
    assert load_profile(store, profiles["sonnet"]).recipe.environment == (
        EnvironmentReference(name="CLAUDE_CODE_OAUTH_TOKEN"),
    )
    with pytest.raises(ValidationError):
        variant_recipe(
            VariantChoice("bad", AgentKind.CODEX, RoleChoice("gpt-5.6-luna", "extreme"), ()),
            "codex",
        )


def _live_config_event(sequence: int, manifest: LiveConfigManifest) -> JournalEvent:
    return JournalEvent(
        sequence=sequence,
        previous_hash=None,
        timestamp=datetime.now(UTC),
        event="live-config",
        data=manifest.model_dump(mode="json"),
    )


MANIFEST_KEYS = {
    "schema_version",
    "source",
    "entries",
    "files",
    "bytes",
    "tree_sha256",
    "settings_sha256",
    "instructions_sha256",
    "skills",
    "enabled_plugins",
    "mcp_servers",
    "hook_events",
}


@pytest.mark.parametrize("agents", [("codex",), ("claude",), ("claude", "codex")])
def test_summary_live_config_keys_each_journaled_manifest_by_its_agent(tmp_path, agents):
    run = tmp_path / "run"
    run.mkdir()
    claude_home = tmp_path / "claude"
    claude_home.mkdir()
    (claude_home / "CLAUDE.md").write_text("Be terse.")
    environment = {
        "CLAUDE_CONFIG_DIR": str(claude_home),
        "CODEX_HOME": str(live_codex_home(tmp_path)),
    }
    events = [
        _live_config_event(
            sequence,
            snapshot_live_config(
                live_source(agent, environment, tmp_path), run / snapshot_directory(agent)
            ),
        )
        for sequence, agent in enumerate(map(AgentKind, agents), start=1)
    ]
    summary = summary_live_config(events)
    assert list(summary) == list(agents)
    keys = {"claude": MANIFEST_KEYS | {"state_sha256"}, "codex": MANIFEST_KEYS}
    sources = {"claude": str(claude_home), "codex": environment["CODEX_HOME"]}
    assert {agent: set(manifest) for agent, manifest in summary.items()} == {
        agent: keys[agent] for agent in agents
    }
    assert {agent: manifest["source"] for agent, manifest in summary.items()} == {
        agent: sources[agent] for agent in agents
    }


def test_summary_live_config_reports_the_journal_not_the_snapshot_manifest_file(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    snapshot = run / snapshot_directory(AgentKind.CODEX)
    source = live_source(AgentKind.CODEX, {"CODEX_HOME": str(live_codex_home(tmp_path))}, tmp_path)
    recorded = snapshot_live_config(source, snapshot)
    forged = recorded.model_copy(update={"skills": ("forged",)})
    (snapshot / "manifest.json").write_bytes(canonical_json(forged))
    summary = summary_live_config([_live_config_event(1, recorded), _live_config_event(2, forged)])
    assert summary["codex"]["skills"] == ["review"]


def test_snapshot_for_check_writes_each_agent_to_its_own_snapshot_directory(tmp_path):
    from dryheave.bench_run import snapshot_for_check

    codex_home = live_codex_home(tmp_path)
    claude_home = tmp_path / "claude"
    claude_home.mkdir()
    (claude_home / "CLAUDE.md").write_text("Be terse.")
    environment = {"CODEX_HOME": str(codex_home), "CLAUDE_CONFIG_DIR": str(claude_home)}
    root = tmp_path / "check"
    codex = snapshot_for_check(AgentKind.CODEX, root, environment=environment, home=tmp_path)
    claude = snapshot_for_check(AgentKind.CLAUDE, root, environment=environment, home=tmp_path)
    assert (codex.agent, codex.source) == (AgentKind.CODEX, str(codex_home))
    assert (claude.agent, claude.source) == (AgentKind.CLAUDE, str(claude_home))
    assert (root / "live-config-codex/AGENTS.md").read_text() == "Be brief."
    assert (root / "live-config/CLAUDE.md").read_text() == "Be terse."


def _skill_plan(variants, skills):
    from dryheave.runner import FollowUpPlan, SlashTrial

    return FollowUpPlan(
        {},
        tuple(
            SlashTrial(variant.name, variant_recipe(variant, variant.agent.value), skills)
            for variant in variants
            if skills
        ),
    )


def _check_snapshots(tmp_path, variants, *, skills=()):
    from dryheave import bench_run

    claude_home = tmp_path / "claude"
    claude_home.mkdir(exist_ok=True)
    (claude_home / ".claude.json").write_text('{"mcpServers": {"jina": {}}}')
    chosen = tuple(map(parse_variant, variants))
    return bench_run.check_snapshots(
        tmp_path / "check",
        chosen,
        _skill_plan(chosen, skills),
        environment={
            "CODEX_HOME": str(live_codex_home(tmp_path)),
            "CLAUDE_CONFIG_DIR": str(claude_home),
        },
        home=tmp_path,
    )


def test_check_snapshots_snapshot_each_agent_its_variants_use(tmp_path):
    manifests = _check_snapshots(
        tmp_path,
        ("terra=codex:gpt-5.6-terra@low", "no-jina=claude-sonnet-4-6@low,-mcp:jina"),
        skills=("review",),
    )
    assert {agent: manifest.source for agent, manifest in manifests.items()} == {
        AgentKind.CLAUDE: str(tmp_path / "claude"),
        AgentKind.CODEX: str(tmp_path / "codex"),
    }
    assert manifests[AgentKind.CLAUDE].mcp_servers == ("jina",)
    assert manifests[AgentKind.CODEX].skills == ("review",)


def test_check_snapshots_refuse_a_codex_variant_missing_a_follow_up_skill(tmp_path):
    from dryheave.errors import MissingSkillError

    with pytest.raises(MissingSkillError) as raised:
        _check_snapshots(
            tmp_path,
            ("terra=codex:gpt-5.6-terra@low", "luna=codex:gpt-5.6-luna@high"),
            skills=("review", "release-notes"),
        )
    assert str(raised.value) == (
        "Variants terra, luna cannot run follow-up skill 'release-notes': "
        "the Codex config has no skills/release-notes/SKILL.md."
    )


def test_check_snapshots_refuse_a_claude_variant_removing_an_unknown_mcp_server(tmp_path):
    with pytest.raises(InputError, match="not user-scoped in the live config: context7"):
        _check_snapshots(tmp_path, ("no-c7=claude-sonnet-4-6@low,-mcp:context7",))
    assert sorted(path.name for path in tmp_path.iterdir()) == ["claude", "codex"]


def test_a_refused_snapshot_check_removes_its_config_copy(tmp_path):
    from dryheave.errors import MissingSkillError

    with pytest.raises(MissingSkillError, match="no skills/code-review"):
        _check_snapshots(tmp_path, ("terra=codex:gpt-5.6-terra@low",), skills=("code-review",))
    assert sorted(path.name for path in tmp_path.iterdir()) == ["claude", "codex"]


def test_bench_bench_is_content_addressed_and_resumable(store, benchmark):
    case_id = store.resolve(benchmark.cases[0])
    profiles = capture_variants(
        store, (parse_variant("sonnet=claude-sonnet-4-6@low"),), EXECUTABLES
    )

    def draft():
        return bench_draft(
            (case_id,),
            profiles,
            simulated_user=benchmark.simulated_user,
            judge=None,
            repetitions=2,
            seed=17,
        )

    identifier = create_bench(store, draft())
    assert create_bench(store, draft()) == identifier
    assert [trial.variant for trial in load_bench(store, identifier).trials] == [
        "sonnet",
        "sonnet",
    ]
    assert resumable_run(store, identifier, RunOptions(follow_ups=True)) is None
    run_id = RunStore(store.root).create(identifier)
    previous = resumable_run(store, identifier, RunOptions(follow_ups=True))
    assert previous is not None
    assert (previous.run_id, previous.finished) == (run_id, False)
    scoring = load_role(
        store, load_bench(store, identifier).scoring_id, ScoringConfig, ObjectKind.SCORING
    )
    assert scoring.prices == builtin_price_table()


DEFAULT_BUDGET = RunBudget()


def test_bench_resumes_only_a_run_with_the_same_follow_up_setting_and_budget(store, benchmark):
    from dryheave.runner_models import RunOptions
    from dryheave.runner_state import ExecutionJournal

    case_id = store.resolve(benchmark.cases[0])
    profiles = capture_variants(
        store, (parse_variant("sonnet=claude-sonnet-4-6@low"),), EXECUTABLES
    )
    identifier = create_bench(
        store,
        bench_draft(
            (case_id,),
            profiles,
            simulated_user=benchmark.simulated_user,
            judge=None,
            repetitions=1,
            seed=1,
        ),
    )
    runs = RunStore(store.root)

    def options(follow_ups, budget=DEFAULT_BUDGET, baseline_run=None, baseline_of=None):
        return RunOptions(
            mode="offline-fixture",
            follow_ups=follow_ups,
            budget=budget,
            budgets={case_id: budget} if baseline_run else {},
            baseline_runs={case_id: baseline_run} if baseline_run else {},
            baseline_of=baseline_of,
        )

    def frozen_run(*args, **kwargs):
        run_id = runs.create(identifier)
        with runs.open(run_id) as journal:
            ExecutionJournal(journal).configure(options(*args, **kwargs))
        return run_id

    def resumable(*args, **kwargs):
        return resumable_run(store, identifier, options(*args, **kwargs))

    tight = RunBudget(max_turns=12, max_user_replies=8, max_done_checks=5)
    with_follow_ups = frozen_run(True)
    assert resumable(False) is None
    assert resumable(True).run_id == with_follow_ups
    assert resumable(True, tight) is None
    without_follow_ups = frozen_run(False)
    assert resumable(False).run_id == without_follow_ups
    assert resumable(True).run_id == with_follow_ups
    tightened = frozen_run(True, tight)
    assert resumable(True, tight).run_id == tightened
    assert resumable(True).run_id == with_follow_ups
    baseline = "a" * 32
    baselined = frozen_run(True, tight, baseline_run=baseline)
    assert resumable(True, tight, baseline).run_id == baselined
    assert resumable(True, tight, "b" * 32) is None
    assert resumable(True, tight).run_id == tightened
    assert resumable(True, baseline_of=case_id) is None
    case_baseline = frozen_run(True, baseline_of=case_id)
    assert resumable(True, baseline_of=case_id).run_id == case_baseline
    assert resumable(True).run_id == with_follow_ups


def criterion(identifier, outcome, verdict=None):
    return CriterionResult.model_construct(
        criterion_id=identifier, outcome=outcome, verdict=verdict
    )


def test_summary_counts_outcomes_per_variant_and_criterion():
    feedback_topline = AttemptTopline.model_construct(
        right_first_time="passed", nudge_rounds=1, unaided_score=0.75, follow_ups="2/2"
    )

    def attempt(identifier, variant, outcomes, topline=None):
        return AttemptReport.model_construct(
            attempt_id=identifier,
            variant=variant,
            result=Grading.model_construct(
                outcome="pass",
                outcome_reason="all_met",
                not_counted_reasons=(),
                criteria=(
                    *(criterion(name, value) for name, value in outcomes),
                    criterion("comma", "pass", "met"),
                ),
            ),
            topline=topline,
        )

    report = RunReport.model_construct(
        attempts=(
            attempt("a1", "haiku", [("correctness", "fail"), ("tests", "pass")], feedback_topline),
            attempt("a2", "haiku", [("correctness", "pass"), ("tests", "pass")]),
            AttemptReport.model_construct(attempt_id="a3", variant="sonnet", result=None),
        ),
        groups=(),
    )
    summary = summarize(report, {"a1": "completed", "a2": "completed", "a3": "needs_input"})
    assert summary["haiku"]["criteria"] == {
        "comma": {"pass": 2},
        "correctness": {"fail": 1, "pass": 1},
        "tests": {"pass": 2},
    }
    assert summary["haiku"]["verdicts"] == {"comma": {"met": 2}}
    assert summary["haiku"]["measures"] == {}
    assert summary["haiku"]["attempts"][0] == {
        "attempt_id": "a1",
        "stop_reason": "completed",
        "outcome": "pass",
        "outcome_reason": "all_met",
        "unaided_score": 0.75,
        "nudge_rounds": 1,
        "exclusions": [],
        "right_first_time": "passed",
        "follow_ups": "2/2",
    }
    assert summary["haiku"]["attempts"][1]["follow_ups"] is None
    assert summary["sonnet"] == {
        "attempts": [
            {
                "attempt_id": "a3",
                "stop_reason": "needs_input",
                "outcome": None,
                "outcome_reason": None,
                "unaided_score": None,
                "nudge_rounds": None,
                "exclusions": [],
                "right_first_time": None,
                "follow_ups": None,
            }
        ],
        "verdicts": {},
        "criteria": {},
        "measures": {},
    }


def test_summary_includes_cost_tokens_metrics_and_the_baseline_row():
    def whole(value):
        return Distribution(
            count=1, unknown=0, minimum=value, maximum=value, mean=value, median=value, stdev=0.0
        )

    role_records = (
        UsageCharge.model_construct(
            identity="agent",
            usage=None,
            cost=0.5,
            price_version="anthropic-2026-10-07",
            raw_evidence_sha256="a" * 64,
            reason="observed",
        ),
    )
    attempt = AttemptReport.model_construct(
        attempt_id="a1",
        trial_id="t1",
        variant="haiku",
        current_exclusions=(),
        roles=(RoleMetrics.model_construct(role="agent", records=role_records),),
        result=Grading.model_construct(
            outcome="pass", counted=True, not_counted_reasons=(), criteria=()
        ),
    )
    group = GroupMetrics.model_construct(
        variant="haiku",
        costs=whole(0.5),
        cost_by_role={"agent": whole(0.5)},
        accepted_turns=whole(3),
        durations=whole(42.0),
        cache_read_tokens=whole(10),
        cache_write_tokens=whole(5),
        total_input_tokens=whole(100),
        metrics=(
            MetricSummary(
                case_id="b" * 64,
                metric_id="tests_passed",
                label="Tests passed",
                unit="tests",
                values=whole(12),
            ),
        ),
    )
    from dryheave.report_models import BaselineVariant

    baseline = BaselineVariant.model_construct(
        case_id="c" * 64, run_id="f" * 32, label="baseline (n=1)", budget=RunBudget(), group=group
    )
    report = RunReport.model_construct(attempts=(attempt,), groups=(group,), baselines=(baseline,))
    summary = summarize(report, {"a1": "completed"})
    measures = summary["haiku"]["measures"]
    assert measures["price_versions"] == ["anthropic-2026-10-07"]
    assert measures["metrics"][0]["label"] == "Tests passed"
    assert measures["cost_by_role"]["agent"]["mean"] == 0.5
    baseline = summary["baseline (n=1) for case " + "c" * 12]
    assert (baseline["baseline"], baseline["case_id"], baseline["run_id"], baseline["budget"]) == (
        True,
        "c" * 64,
        "f" * 32,
        {"max_turns": 60, "max_user_replies": 40, "max_done_checks": 20},
    )


class _ProbeTerminal:
    def __init__(self, runtime, *, limits, fail_on):
        self.limits = limits
        self.fail_on = fail_on

    def paste(self, text):
        if self.fail_on == "paste":
            raise DeliveryUncertain("Terminal command ended without a delivery acknowledgement.")

    def clear_line(self):
        if self.fail_on == "clear":
            raise DeliveryUncertain("Terminal command ended without a delivery acknowledgement.")

    def state(self):
        from dryheave.drivers.models import Screen

        return Screen(text="> dryheave launch check", exited=None, ready=True)


class _MenuTerminal:
    def __init__(self, runtime, *, limits, commands):
        self.limits = limits
        self.commands = commands
        self.typed = ""
        self.pastes = []
        self.clears = 0
        self.enters = 0

    def paste(self, text):
        self.pastes.append(text)
        self.typed = text

    def clear_line(self):
        self.clears += 1
        self.typed = ""

    def enter(self):
        self.enters += 1

    def state(self):
        from dryheave.drivers.models import Screen

        rule = "\u2500" * 60
        offered = [name for name in self.commands if name.startswith(self.typed)]
        menu = (
            [f"  \u276f {offered[0]:<30}Skill.", *(f"    {name:<30}Skill." for name in offered[1:])]
            if self.typed.startswith("/") and " " not in self.typed and offered
            else [f'  No commands match "{self.typed}"']
            if self.typed.startswith("/") and " " not in self.typed
            else []
        )
        return Screen(
            text="\n".join([*menu, rule, f"\u276f {self.typed}", rule]),
            exited=None,
            cursor={"x": 2 + len(self.typed), "y": len(menu) + 1},
        )


class _CodexTerminal(_MenuTerminal):
    def state(self):
        from dryheave.drivers.models import Screen

        shown = self.typed or "Ask Codex to do anything"
        return Screen(
            text=f"\u203a {shown}\n\n  gpt-5.6-terra high",
            exited=None,
            cursor={"x": 2 + len(self.typed), "y": 0},
        )


def _launch_check(  # noqa: PLR0913
    store,
    tmp_path,
    monkeypatch,
    terminal,
    *,
    commands=(),
    follow_ups=True,
    agent=None,
    environment=None,
    runtime_files=(),
    linked=None,
    real_repository=False,
):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from dryheave import bench_run
    from dryheave.drivers.models import Observation
    from dryheave.models import AgentKind

    agent = agent or AgentKind.CLAUDE
    terminals = []

    def build(*args, **kwargs):
        terminals.append(terminal(*args, **kwargs))
        return terminals[-1]

    class Session:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def start(self, plan, environment):
            if linked is not None:
                linked.append(os.readlink(Path(plan.config_roots["config"]) / "auth.json"))
            return Observation(state="ready", reason="Composer is empty.", text="> ")

    plan = SimpleNamespace(
        launchable=True,
        issues=(),
        config_roots={"config": str(tmp_path)},
        agent=agent,
        runtime_files=runtime_files,
    )
    options = []

    def materialize(*args):
        options.append(args[-1])
        return plan

    monkeypatch.setattr(bench_run, "materialize_profile", materialize)
    if not real_repository:
        monkeypatch.setattr(
            bench_run, "create_empty_repository", lambda root: root.mkdir(parents=True)
        )
    if not runtime_files:
        monkeypatch.setattr(bench_run, "RuntimeBindings", lambda *args: nullcontext())
    monkeypatch.setattr(bench_run, "launch_environment", lambda *args: {})
    monkeypatch.setattr(bench_run, "NativeLogSource", lambda *args, **kwargs: None)
    monkeypatch.setattr(bench_run, "DriverSession", Session)
    monkeypatch.setattr(bench_run, "TuiTestTerminal", build)
    monkeypatch.setattr(
        bench_run, "_settles", lambda terminal, condition: condition(terminal.state())
    )
    observation = bench_run.launch_check(
        store,
        "a" * 64,
        tmp_path / "checks",
        runtime_root=tmp_path / "rt",
        environment=environment or {},
        manifests={AgentKind.CODEX: codex_manifest("code-review")},
        follow_ups=follow_ups,
        commands=commands,
    )
    assert options[0].live == LiveSnapshots(
        tmp_path / "checks", {AgentKind.CODEX: codex_manifest("code-review")}
    )
    return observation, terminals[0]


def test_launch_check_binds_the_default_codex_auth_file_under_the_inherited_home(
    store, tmp_path, monkeypatch
):

    from dryheave.profile_models import codex_auth_reference

    auth = tmp_path / "user/.codex/auth.json"
    auth.parent.mkdir(parents=True)
    auth.write_text("{}")
    environment = {"HOME": str(tmp_path / "user")}
    linked: list[str] = []
    observation, _terminal = _launch_check(
        store,
        tmp_path,
        monkeypatch,
        partial(_CodexTerminal, commands=()),
        agent=AgentKind.CODEX,
        environment=environment,
        runtime_files=(codex_auth_reference("CODEX_AUTH_FILE"),),
        linked=linked,
    )
    assert observation.state == "ready"
    assert linked == [str(auth)]
    assert environment == {"HOME": str(tmp_path / "user")}


class _CodexPopupTerminal(_CodexTerminal):
    def state(self):
        from dryheave.drivers.models import Screen

        if not self.typed.startswith("$"):
            return super().state()
        return Screen(
            text="\u203a $\n\n  code-review  Review the change.",
            exited=None,
            cursor={"x": 3, "y": 0},
        )


def test_launch_check_fails_a_codex_skill_mention_the_input_box_changes(
    store, tmp_path, monkeypatch
):

    observation, terminal = _launch_check(
        store,
        tmp_path,
        monkeypatch,
        partial(_CodexPopupTerminal, commands=()),
        commands=("/code-review --quick",),
        agent=AgentKind.CODEX,
    )
    assert (observation.state, observation.reason) == (
        "unsupported",
        (
            "Follow-up command '$code-review' was not ready to submit as typed; "
            "check that the input box shows it unchanged."
        ),
    )
    assert (terminal.pastes, terminal.enters) == (["dryheave launch check", "$code-review"], 0)


@pytest.mark.parametrize("fail_on", ["paste", "clear"])
def test_launch_check_reports_a_lost_probe_acknowledgement_as_unsupported(
    store, tmp_path, monkeypatch, fail_on
):

    from dryheave import bench_run

    monkeypatch.setattr(bench_run, "submittable", lambda agent, screen, text: True)
    observation, terminal = _launch_check(
        store, tmp_path, monkeypatch, partial(_ProbeTerminal, fail_on=fail_on)
    )
    assert terminal.limits.duration_seconds == bench_run.LAUNCH_CHECK_SECONDS == 180
    assert (observation.state, observation.reason, observation.text) == (
        "unsupported",
        (
            "The typing probe lost its terminal acknowledgement: "
            "Terminal command ended without a delivery acknowledgement."
        ),
        "> ",
    )


def test_launch_check_types_each_follow_up_command_through_the_menu_without_submitting(
    store, tmp_path, monkeypatch
):

    offered = ("/code-review", "/review-plan")
    observation, terminal = _launch_check(
        store,
        tmp_path,
        monkeypatch,
        partial(_MenuTerminal, commands=offered),
        commands=("/code-review --quick", "/review-plan"),
    )
    assert observation.state == "ready"
    assert terminal.pastes == [
        "dryheave launch check",
        "/code-review",
        "/code-review --quick",
        "/review-plan",
    ]
    assert (terminal.clears, terminal.enters, terminal.typed) == (4, 0, "")


def test_launch_check_types_follow_up_commands_into_codex_as_skill_mentions(
    store, tmp_path, monkeypatch
):

    observation, terminal = _launch_check(
        store,
        tmp_path,
        monkeypatch,
        partial(_CodexTerminal, commands=()),
        commands=("/code-review --quick", " \n/release-notes"),
        agent=AgentKind.CODEX,
    )
    assert observation.state == "ready"
    assert terminal.pastes == [
        "dryheave launch check",
        "$code-review",
        "$code-review --quick",
        "$release-notes",
    ]
    assert (terminal.clears, terminal.enters, terminal.typed) == (4, 0, "")


@pytest.mark.integration
def test_launch_check_workspace_is_a_repository_apart_from_the_one_around_it(
    store, tmp_path, monkeypatch
):
    create_empty_repository(tmp_path)
    _launch_check(
        store,
        tmp_path,
        monkeypatch,
        partial(_MenuTerminal, commands=()),
        real_repository=True,
    )
    workspace = tmp_path / "checks" / ("a" * 12) / WORKSPACE
    top = Git(workspace, SnapshotLimits()).run("rev-parse", "--show-toplevel").stdout
    assert Path(top.decode().strip()) == workspace.resolve()


def test_launch_check_skips_slash_probing_when_follow_ups_are_off(store, tmp_path, monkeypatch):

    observation, terminal = _launch_check(
        store,
        tmp_path,
        monkeypatch,
        partial(_MenuTerminal, commands=()),
        commands=("/code-review --quick",),
        follow_ups=False,
    )
    assert observation.state == "ready"
    assert terminal.pastes == ["dryheave launch check"]
    assert (terminal.clears, terminal.enters) == (1, 0)


@pytest.mark.parametrize(
    ("offered", "command"),
    [(("/code-review",), "/simplify"), (("/review-plan", "/review"), "/review")],
)
def test_launch_check_fails_a_follow_up_command_the_menu_does_not_highlight(
    store, tmp_path, monkeypatch, offered, command
):

    observation, terminal = _launch_check(
        store,
        tmp_path,
        monkeypatch,
        partial(_MenuTerminal, commands=offered),
        commands=(command,),
    )
    assert (observation.state, observation.reason) == (
        "unsupported",
        (
            f"Follow-up command {command!r} was not ready to submit as typed; "
            "check that Claude's command menu offers it."
        ),
    )
    assert (terminal.pastes[-1], terminal.enters) == (command, 0)


@pytest.mark.parametrize("follow_ups", [True, False])
def test_bench_follow_ups_derives_slash_commands_and_codex_skills_from_the_bench(
    store, benchmark, follow_ups
):
    from dryheave.bench_run import bench_follow_ups, slash_commands
    from dryheave.runner import codex_follow_up_skills

    case_id = store.resolve(benchmark.cases[0])
    changed = put_changed(
        store,
        case_id,
        lambda case: with_follow_ups(
            case,
            "fix",
            {"prompt": "/code-review --quick"},
            {"prompt": "Update the docs."},
            {"prompt": " \n/release-notes"},
        ),
    )
    profiles = capture_variants(
        store,
        (
            parse_variant("terra=codex:gpt-5.6-terra@low"),
            parse_variant("sonnet=claude-sonnet-4-6@low"),
        ),
        EXECUTABLES,
    )
    bench_id = create_bench(
        store,
        bench_draft(
            (changed,),
            profiles,
            simulated_user=benchmark.simulated_user,
            judge=None,
            repetitions=1,
            seed=0,
        ),
    )
    plan = bench_follow_ups(store, bench_id, RunOptions(follow_ups=follow_ups))
    assert (slash_commands(plan), codex_follow_up_skills(plan)) == (
        (("/code-review --quick", " \n/release-notes"), {"terra": ("code-review", "release-notes")})
        if follow_ups
        else ((), {})
    )


def test_attempt_progress_lines_name_stop_reason_and_follow_up_fields():
    feedback_topline = AttemptTopline.model_construct(
        right_first_time="failed",
        nudge_rounds=2,
        follow_ups="1/2",
        outcome="indeterminate",
        outcome_reason="disputed",
    )
    report = RunReport.model_construct(
        attempts=(
            AttemptReport.model_construct(
                attempt_id="a1", variant="haiku", result=None, topline=feedback_topline
            ),
            AttemptReport.model_construct(attempt_id="a2", variant="haiku", result=None),
        ),
        groups=(),
    )
    lines = attempt_progress_lines(report, {"a1": "done_check_passed", "a2": "needs_input"})
    assert lines == (
        (
            "attempt a1 stopped (done_check_passed); outcome no verdict (conflicting); "
            "follow-ups 1/2; nudge rounds 2; right first time failed"
        ),
        "attempt a2 stopped (needs_input)",
    )


def test_bench_draft_sets_the_done_check_judge_scoring_recipe(store, benchmark):
    case_id = store.resolve(benchmark.cases[0])
    profiles = capture_variants(
        store, (parse_variant("sonnet=claude-sonnet-4-6@low"),), EXECUTABLES
    )
    done_check_judge = claude_role_recipe(
        RoleChoice("claude-haiku-4-5", None), "claude", JUDGE_BUDGET
    )
    draft = bench_draft(
        (case_id,),
        profiles,
        simulated_user=benchmark.simulated_user,
        judge=None,
        done_check_judge=done_check_judge,
        repetitions=1,
        seed=0,
    )
    assert draft.scoring.done_check_judge == done_check_judge
