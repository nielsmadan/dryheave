import argparse
import os
from pathlib import Path

from pydantic import JsonValue

from dryheave.baseline import (
    BASELINE_VARIANT,
    case_complexity,
    missing_credentials,
    suggested_model,
)
from dryheave.baseline_tiers import tier_table
from dryheave.bench_cli import (
    BenchRequest,
    RunSettings,
    current_case,
    progress_to,
    require_credentials,
    run_request,
)
from dryheave.bench_file import DEFAULT_JUDGE, DEFAULT_SIMULATED_USER
from dryheave.cases import load_frozen_case
from dryheave.commands import CommandRegistry
from dryheave.errors import InputError
from dryheave.host import HostContext
from dryheave.models import EFFORTS, AgentKind
from dryheave.pi_policy import PI_EFFORTS
from dryheave.role_choices import VARIANT_AGENTS, parse_role, parse_variant
from dryheave.runner_models import RunBudget
from dryheave.storage import ObjectStore

_progress = progress_to("baseline")


def _checked_model(text: str, agent: AgentKind) -> str:
    stripped = text.strip()
    if "," in stripped or stripped.partition(":")[0] in VARIANT_AGENTS:
        raise InputError(
            f"--model takes MODEL or MODEL@EFFORT for {agent.value}; got {text!r}. "
            "Variant changes (',-mcp:SERVER') and agent prefixes ('codex:') are not accepted; "
            "choose the agent with --agent."
        )
    choice = parse_role(stripped, efforts=PI_EFFORTS if agent == AgentKind.PI else EFFORTS)
    return stripped if choice.effort is None else f"{choice.model}@{choice.effort}"


def _baseline(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    if args.benchmark_workspace is None:
        raise InputError(
            "Run baseline inside a dryheave init workspace; it uses the workspace's runtime folder."
        )
    table = tier_table()
    agent = AgentKind(args.agent)
    case_id = current_case(store, args.benchmark_workspace, args.case)
    frozen = load_frozen_case(store, case_id)
    measured = case_complexity(store, case_id, frozen, table)
    for line in measured.reasons(table):
        _progress(line)
    if agent == AgentKind.PI:
        if not args.model:
            raise InputError(
                "Baseline with --agent pi requires an explicit --model MODEL[@EFFORT]."
            )
        suggested: str | None = None
        model = _checked_model(args.model, agent)
        _progress(f"using {model} from --model on pi")
    else:
        suggested = suggested_model(table, agent, measured.tier)
        model = _checked_model(args.model, agent) if args.model else suggested
        _progress(
            f"suggested model for a {measured.tier} case on {agent.value}: {suggested}"
            + (f"; using {model} from --model" if args.model else "")
        )
    variant = parse_variant(f"{BASELINE_VARIANT}={agent.value}:{model}")
    simulated_user = parse_role(args.simulated_user)
    judge = parse_role(args.judge)
    host = HostContext(os.environ, Path.home())
    require_credentials(missing_credentials(agent, host.environment))
    request = BenchRequest(
        case_ids=(case_id,),
        variants=(variant,),
        simulated_user=simulated_user,
        judge=judge,
        done_check_judge=None,
        budget=RunBudget(),
        follow_ups=True,
        repetitions=1,
        seed=0,
        case_names={case_id: args.case},
        baseline_of=case_id,
        reuse_finished=False,
        label=f"baseline {args.case}",
    )
    settings = RunSettings(
        args.benchmark_workspace,
        new_run=args.new_run,
        check_only=args.check_only,
        progress=_progress,
    )
    result = run_request(settings, store, request, host)
    run_id = result.get("run_id")
    return result | {
        "case_id": case_id,
        "tier": measured.tier,
        "reasons": list(measured.reasons(table)),
        "suggested_model": suggested,
        "model": model,
        **({"next": f"dryheave transcript {run_id}"} if isinstance(run_id, str) else {}),
    }


def register_baseline(registry: CommandRegistry) -> None:
    parser = registry.add(
        "baseline",
        help_text="Run a frozen case once on a model sized to the case (one variant named "
        "baseline, follow-ups on) and record it as the case's baseline run.",
        audiences=("agent",),
        skills=("run-baseline",),
        scenario="A case was just frozen and needs one cheap run to check its criteria and "
        "wording before any bench spends on it.",
    )
    parser.add_argument("case", metavar="CASE", help="Frozen case name: its cases/NAME folder.")
    parser.add_argument(
        "--agent",
        choices=[AgentKind.CLAUDE.value, AgentKind.CODEX.value, AgentKind.PI.value],
        required=True,
        help="The agent under test: the one the skill runs in.",
    )
    parser.add_argument(
        "--model",
        metavar="MODEL[@EFFORT]",
        help="Override the model suggested for the case's tier (required for --agent pi).",
    )
    parser.add_argument(
        "--judge",
        default=DEFAULT_JUDGE,
        metavar="MODEL[@EFFORT]",
        help="Judges the criteria and every done check (default %(default)s).",
    )
    parser.add_argument(
        "--simulated-user",
        default=DEFAULT_SIMULATED_USER,
        metavar="MODEL[@EFFORT]",
        help="Default %(default)s.",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Freeze inputs and run the launch check without sending anything to a model.",
    )
    parser.add_argument(
        "--new-run",
        action="store_true",
        help="Start a fresh baseline run instead of resuming an unfinished one with the same "
        "options.",
    )
    registry.handler(parser, _baseline)
