import re
from dataclasses import dataclass

from pydantic import ValidationError

from dryheave.codex_policy import CODEX_SANDBOX_ARGUMENTS
from dryheave.constants import CLAUDE_AUTH_VARIABLE
from dryheave.errors import InputError
from dryheave.models import (
    EFFORTS,
    ROLE,
    AgentKind,
    CommandSpec,
    EnvironmentReference,
    role_problem,
)
from dryheave.pi_policy import PI_EFFORTS
from dryheave.profile_models import NativeRecipe, codex_auth_reference
from dryheave.role_models import ClaudeRoleRuntime, RoleBudget, RoleRecipe
from dryheave.skill_names import ALL_SKILL_NAMES

VARIANT_AGENTS = {"claude": AgentKind.CLAUDE, "codex": AgentKind.CODEX, "pi": AgentKind.PI}
AGENT_PREFIX = re.compile(r"[A-Za-z]+")
VARIANT = re.compile(r"^([a-zA-Z0-9][a-zA-Z0-9_.-]{0,127})=([^,]+)((?:,[^,]+)*)$")
SIMULATED_USER_CALL_SECONDS = 180
SIMULATED_USER_BUDGET = RoleBudget(
    max_calls=100, call_seconds=SIMULATED_USER_CALL_SECONDS, total_seconds=3600
)
JUDGE_BUDGET = RoleBudget(
    max_calls=6, call_seconds=300, total_seconds=1200, max_input_bytes=256 * 1024
)


@dataclass(frozen=True)
class RoleChoice:
    model: str
    effort: str | None


@dataclass(frozen=True)
class VariantChoice:
    name: str
    agent: AgentKind
    role: RoleChoice
    removed_mcp_servers: tuple[str, ...]


def parse_role(text: str, *, efforts: tuple[str, ...] = EFFORTS) -> RoleChoice:
    problem = role_problem(text, efforts)
    match = ROLE.fullmatch(text.strip())
    if problem is not None or match is None:
        raise InputError(f"Role {text!r}: {problem}.")
    return RoleChoice(model=match[1], effort=match[2])


def parse_variant(text: str) -> VariantChoice:
    match = VARIANT.fullmatch(text.strip())
    if match is None:
        raise InputError(f"Expected NAME=[AGENT:]MODEL[@EFFORT][,-mcp:SERVER...], got {text!r}.")
    name = match[1]
    prefix, sep, rest = match[2].partition(":")
    if sep and prefix in VARIANT_AGENTS:
        agent, model = VARIANT_AGENTS[prefix], rest
    elif sep and AGENT_PREFIX.fullmatch(prefix):
        names = list(VARIANT_AGENTS)
        expected = ", ".join(names[:-1]) + " or " + names[-1]
        raise InputError(f"Variant {name}: unknown agent {prefix!r}; AGENT is {expected}.")
    else:
        agent, model = AgentKind.CLAUDE, match[2]
    removed = []
    for change in filter(None, match[3].split(",")):
        kind, _, value = change.partition(":")
        if kind != "-mcp" or not value:
            raise InputError(f"Unsupported variant change {change!r}; supported: -mcp:SERVER.")
        removed.append(value)
    return checked_variant(
        VariantChoice(
            name=name,
            agent=agent,
            role=parse_role(model, efforts=PI_EFFORTS if agent == AgentKind.PI else EFFORTS),
            removed_mcp_servers=tuple(removed),
        )
    )


def checked_variant(choice: VariantChoice) -> VariantChoice:
    try:
        variant_recipe(choice, choice.agent.value)
    except ValidationError as error:
        raise InputError(f"Variant {choice.name}: {_recipe_refusal(error)}.") from error
    return choice


def _recipe_refusal(error: ValidationError) -> str:
    return "; ".join(str(item.get("ctx", {}).get("error", item["msg"])) for item in error.errors())


def variant_recipe(choice: VariantChoice, executable: str) -> NativeRecipe:
    codex = choice.agent == AgentKind.CODEX
    claude = choice.agent == AgentKind.CLAUDE
    return NativeRecipe(
        agent=choice.agent,
        executable=executable,
        model=choice.role.model,
        effort=choice.role.effort,
        config_source="live",
        workspace_trust="trusted",
        disabled_skill_names=ALL_SKILL_NAMES,
        removed_mcp_servers=choice.removed_mcp_servers,
        arguments=CODEX_SANDBOX_ARGUMENTS if codex else (),
        runtime_files=(codex_auth_reference(),) if codex else (),
        environment=(EnvironmentReference(name=CLAUDE_AUTH_VARIABLE),) if claude else (),
    )


def claude_role_recipe(
    choice: RoleChoice,
    executable: str,
    budget: RoleBudget,
    *,
    conversation_policy: str | None = None,
) -> RoleRecipe:
    return RoleRecipe.model_validate(
        {
            "kind": "claude",
            "model": choice.model,
            "effort": choice.effort,
            "isolation": "trusted-native",
            "conversation_policy": conversation_policy,
            "command": CommandSpec(
                argv=(executable,),
                timeout_seconds=budget.call_seconds,
                environment=(EnvironmentReference(name=CLAUDE_AUTH_VARIABLE),),
            ),
            "runtime": ClaudeRoleRuntime(),
            "budget": budget,
        }
    )
