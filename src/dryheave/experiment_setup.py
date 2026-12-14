import argparse
from pathlib import Path

from pydantic import JsonValue

from dryheave.claude_policy import CLAUDE_EFFORT_TEXT
from dryheave.codex_policy import CODEX_ROLE_VERSION
from dryheave.commands import CommandRegistry
from dryheave.errors import InputError
from dryheave.experiment_models import ExperimentDraft, VariantSpec
from dryheave.experiments import create_experiment, load_experiment
from dryheave.models import EFFORTS, CommandSpec, EnvironmentReference
from dryheave.role_models import (
    ClaudeRoleRuntime,
    RoleBudget,
    RoleRecipe,
    RoleRuntime,
)
from dryheave.setup_helpers import runtime_references
from dryheave.storage import ObjectStore


def _simulated_user(args: argparse.Namespace) -> RoleRecipe:
    if args.simulated_user == "none":
        if (
            args.simulated_user_auth_file_env
            or args.simulated_user_acknowledge_auth_source_writes
            or args.simulated_user_environment
            or args.design_approval
            or args.simulated_user_sandbox is not None
            or args.simulated_user_model
            or args.simulated_user_executable
            or args.simulated_user_effort
            or args.simulated_user_max_calls is not None
            or args.simulated_user_call_seconds is not None
            or args.simulated_user_total_seconds is not None
        ):
            raise InputError("Simulated user options require --simulated-user codex or claude.")
        return RoleRecipe(budget=RoleBudget(max_calls=0))
    claude = args.simulated_user == "claude"
    if claude and (
        args.simulated_user_auth_file_env
        or args.simulated_user_acknowledge_auth_source_writes
        or args.simulated_user_sandbox is not None
    ):
        raise InputError(
            "Claude simulated user does not accept Codex sandbox or auth-file options."
        )
    if claude and not args.simulated_user_model:
        raise InputError("Claude simulated user requires an explicit --simulated-user-model.")
    environment = list(args.simulated_user_environment)
    if claude and "CLAUDE_CODE_OAUTH_TOKEN" not in environment:
        environment.append("CLAUDE_CODE_OAUTH_TOKEN")
    executable = args.simulated_user_executable or args.simulated_user
    if "/" in executable:
        executable = str(Path(executable).absolute())
    return RoleRecipe(
        kind=args.simulated_user,
        version=None if claude else CODEX_ROLE_VERSION,
        model=args.simulated_user_model or "gpt-5.6-terra",
        effort=args.simulated_user_effort if claude else args.simulated_user_effort or "low",
        isolation="trusted-native",
        conversation_policy="design-approval" if args.design_approval else "user-knows-only",
        command=CommandSpec(
            argv=(executable,),
            timeout_seconds=args.simulated_user_call_seconds or 30,
            environment=tuple(EnvironmentReference(name=name) for name in environment),
        ),
        runtime=ClaudeRoleRuntime()
        if claude
        else RoleRuntime(
            sandbox=args.simulated_user_sandbox or "read-only",
            runtime_files=runtime_references(
                args.simulated_user_auth_file_env,
                acknowledge=args.simulated_user_acknowledge_auth_source_writes,
            ),
        ),
        budget=RoleBudget(
            max_calls=args.simulated_user_max_calls
            if args.simulated_user_max_calls is not None
            else 3,
            call_seconds=args.simulated_user_call_seconds
            if args.simulated_user_call_seconds is not None
            else 30,
            total_seconds=args.simulated_user_total_seconds
            if args.simulated_user_total_seconds is not None
            else 90,
        ),
    )


def _setup(args: argparse.Namespace, store: ObjectStore) -> dict[str, JsonValue]:
    variants = []
    for selected in args.profile:
        name, separator, reference = selected.partition("=")
        if not separator or not name or not reference:
            raise InputError("Each --profile must be VARIANT=PROFILE_NAME_OR_ID.")
        variants.append(VariantSpec(name=name, profile=reference))
    draft = ExperimentDraft(
        name=args.name,
        cases=tuple(args.case),
        variants=tuple(variants),
        repetitions=args.repetitions,
        seed=args.seed,
        simulated_user=_simulated_user(args),
    )
    identifier = create_experiment(store, draft)
    store.set_alias(args.name, identifier, replace=args.replace_alias)
    return {
        "id": identifier,
        "name": args.name,
        "experiment": load_experiment(store, identifier).model_dump(mode="json"),
        "simulated_user": draft.simulated_user.model_dump(mode="json"),
        "next": f"Run dryheave run {args.name} --follow-ups --grade (without --follow-ups the run skips the case's follow-up prompts; done checks still run). Retain the returned run ID for dryheave grade RUN_ID or dryheave run --resume RUN_ID.",
    }


def register_experiment_setup(
    commands: "argparse._SubParsersAction[argparse.ArgumentParser]", registry: CommandRegistry
) -> None:
    parser = commands.add_parser(
        "setup",
        help="Freeze a named experiment using profiles and a bounded simulated user, without a JSON draft.",
    )
    parser.add_argument("name")
    parser.add_argument("--case", action="append", required=True, metavar="CASE")
    parser.add_argument("--profile", action="append", required=True, metavar="VARIANT=PROFILE")
    parser.add_argument("--repetitions", type=int, default=1)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument(
        "--simulated-user",
        choices=["none", "codex", "claude"],
        required=True,
        help=f"Explicitly select no replies, Codex {CODEX_ROLE_VERSION} or tool-disabled Claude.",
    )
    parser.add_argument("--simulated-user-executable")
    parser.add_argument("--simulated-user-model")
    parser.add_argument(
        "--simulated-user-effort",
        choices=EFFORTS,
        help=f"Simulated user effort; Claude accepts {CLAUDE_EFFORT_TEXT}.",
    )
    parser.add_argument("--simulated-user-max-calls", type=int)
    parser.add_argument("--simulated-user-call-seconds", type=int)
    parser.add_argument("--simulated-user-total-seconds", type=int)
    parser.add_argument(
        "--simulated-user-sandbox", choices=["read-only", "workspace-write", "danger-full-access"]
    )
    parser.add_argument("--simulated-user-environment", action="append", default=[], metavar="NAME")
    parser.add_argument("--simulated-user-auth-file-env", metavar="NAME")
    parser.add_argument("--simulated-user-acknowledge-auth-source-writes", action="store_true")
    parser.add_argument(
        "--design-approval",
        action="store_true",
        help="Freeze authority for ordinary in-scope conversational design approval; never native permission/auth/trust approval.",
    )
    parser.add_argument("--replace-alias", action="store_true")
    registry.handler(parser, _setup)
