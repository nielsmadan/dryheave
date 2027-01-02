import pytest

from dryheave.errors import InputError
from dryheave.models import AgentKind
from dryheave.role_choices import (
    JUDGE_BUDGET,
    SIMULATED_USER_BUDGET,
    RoleChoice,
    VariantChoice,
    claude_role_recipe,
    parse_role,
    parse_variant,
)


def test_roles_and_variants_parse_model_effort_and_changes():
    assert parse_role("claude-opus-5-5@high") == RoleChoice("claude-opus-5-5", "high")
    assert parse_role("claude-haiku-4-5") == RoleChoice("claude-haiku-4-5", None)
    assert parse_variant("no-jina=claude-sonnet-4-6@low,-mcp:jina,-mcp:context7") == VariantChoice(
        "no-jina", AgentKind.CLAUDE, RoleChoice("claude-sonnet-4-6", "low"), ("jina", "context7")
    )


def test_variants_take_an_optional_agent_prefix():
    assert parse_variant("luna-high=codex:gpt-5.6-luna@high") == VariantChoice(
        "luna-high", AgentKind.CODEX, RoleChoice("gpt-5.6-luna", "high"), ()
    )
    assert parse_variant("sonnet=claude:claude-sonnet-4-6@low") == VariantChoice(
        "sonnet", AgentKind.CLAUDE, RoleChoice("claude-sonnet-4-6", "low"), ()
    )
    assert parse_variant("local=pi:localstub/stub-local@off") == VariantChoice(
        "local", AgentKind.PI, RoleChoice("localstub/stub-local", "off"), ()
    )
    with pytest.raises(InputError, match="effort 'off'"):
        parse_variant("luna-off=codex:gpt-5.6-luna@off")
    with pytest.raises(InputError, match="effort 'ultra'"):
        parse_variant("local-ultra=pi:localstub/stub-local@ultra")
    with pytest.raises(InputError, match="MCP server removal applies only to live Claude configs"):
        parse_variant("local-mcp=pi:localstub/stub-local,-mcp:jina")


def test_codex_variants_refuse_mcp_removal():
    with pytest.raises(InputError) as raised:
        parse_variant("terra=codex:gpt-5.6-terra@high,-mcp:jina")
    assert str(raised.value) == (
        "Variant terra: MCP server removal applies only to live Claude configs."
    )


def test_a_colon_in_the_model_name_is_not_mistaken_for_an_agent_prefix():
    assert parse_variant("oss=codex:gpt-oss:20b") == VariantChoice(
        "oss", AgentKind.CODEX, RoleChoice("gpt-oss:20b", None), ()
    )
    bedrock = "us.anthropic.claude-sonnet-4-5-20250929-v1:0"
    assert parse_variant(f"br={bedrock}") == VariantChoice(
        "br", AgentKind.CLAUDE, RoleChoice(bedrock, None), ()
    )


@pytest.mark.parametrize(
    ("text", "agent"),
    [
        ("luna=codx:gpt-5.6-luna", "codx"),
        ("luna=Codex:gpt-5.6-luna", "Codex"),
        ("a=droid:m", "droid"),
    ],
)
def test_an_unknown_agent_prefix_is_refused_rather_than_read_as_a_claude_model(text, agent):
    with pytest.raises(InputError) as raised:
        parse_variant(text)
    assert str(raised.value) == (
        f"Variant {text.split('=')[0]}: unknown agent {agent!r}; AGENT is claude, codex or pi."
    )


def test_variants_are_refused_with_their_name_when_the_profile_contract_rejects_them():
    with pytest.raises(InputError) as raised:
        parse_variant("haiku=claude-haiku-4-5@low")
    assert str(raised.value).startswith(
        "Variant haiku: Explicit Claude effort on Haiku needs Haiku 5.5 or later"
    )


def test_a_haiku_5_5_variant_parses_with_an_effort():
    assert parse_variant("haiku=claude-haiku-5-5@low").role == RoleChoice("claude-haiku-5-5", "low")


@pytest.mark.parametrize(
    "text",
    [
        "sonnet",
        "=claude-sonnet-4-6",
        "a=b@c@d",
        "a=claude-sonnet-4-6,+skill:x",
        "a=m,-mcp:",
        "a=codex:",
    ],
)
def test_malformed_variants_are_rejected(text):
    with pytest.raises(InputError):
        parse_variant(text)


def test_role_command_timeout_follows_the_per_call_budget():
    judge = claude_role_recipe(RoleChoice("claude-opus-5-5", "high"), "claude", JUDGE_BUDGET)
    assert judge.command is not None
    assert judge.command.timeout_seconds == JUDGE_BUDGET.call_seconds == 300
    assert judge.version is None
    simulated_user = claude_role_recipe(
        RoleChoice("claude-sonnet-4-6", "low"),
        "claude",
        SIMULATED_USER_BUDGET,
        conversation_policy="design-approval",
    )
    assert simulated_user.conversation_policy == "design-approval"
    assert (simulated_user.budget.max_calls, simulated_user.budget.total_seconds) == (100, 3600)
    assert simulated_user.command.timeout_seconds == 180
