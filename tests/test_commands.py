import argparse

import pytest

from dryheave.commands import (
    SKILLS,
    Audience,
    CommandRegistry,
    Skill,
    agent_commands,
    render_agent_commands,
)


def _registry() -> CommandRegistry:
    return CommandRegistry(argparse.ArgumentParser(prog="dryheave"))


@pytest.mark.parametrize(
    "audiences,skills,scenario",
    [
        ((), (), None),
        (("user", "user"), (), None),
        (("advanced", "user"), (), None),
        (("agent",), ("run-bench",), None),
        (("agent",), (), "When a run finished."),
        (("user",), ("run-bench",), None),
        (("advanced",), (), "When a run finished."),
        (("agent",), ("run-bench", "run-bench"), "When a run finished."),
        (("agent",), ("run-bench",), " "),
        (("agent",), ("run-bench",), "When a run finished.\nAnd more."),
        (("agent",), ("run-bench",), "When a run finished.\u2028And more."),
    ],
)
def test_add_refuses_inconsistent_metadata(
    audiences: tuple[Audience, ...], skills: tuple[Skill, ...], scenario: str | None
) -> None:
    with pytest.raises(ValueError, match="extension"):
        _registry().add(
            "extension",
            help_text="Extension.",
            audiences=audiences,
            skills=skills,
            scenario=scenario,
        )


def test_advanced_commands_register_under_the_advanced_group() -> None:
    parser = argparse.ArgumentParser(prog="dryheave")
    registry = CommandRegistry(parser)
    registry.add("inspect-things", help_text="Inspect.", audiences=("advanced",))
    assert parser.parse_args(["advanced", "inspect-things"]).advanced_command == "inspect-things"
    with pytest.raises(SystemExit):
        parser.parse_args(["inspect-things"])


def test_agent_commands_group_by_skill_in_skill_order() -> None:
    registry = _registry()
    registry.add(
        "first",
        help_text="First command.",
        audiences=("user", "agent"),
        skills=("run-bench", "create-voice"),
        scenario="A user names variants.",
    )
    registry.add("plain", help_text="Plain.", audiences=("user",))
    groups = agent_commands(registry.entries())
    assert list(groups) == list(SKILLS)
    assert [command.name for command in groups["create-voice"]] == ["first"]
    assert [command.name for command in groups["run-bench"]] == ["first"]
    assert groups["explain-results"] == ()
    assert render_agent_commands(groups).splitlines()[3:7] == [
        "create-voice:",
        "  dryheave first",
        "      First command.",
        "      When: A user names variants.",
    ]


def test_group_subcommands_carry_their_own_metadata() -> None:
    parser = argparse.ArgumentParser(prog="dryheave")
    registry = CommandRegistry(parser)
    bench = registry.group("bench", help_text="Benches.", audiences=("user", "agent"))
    bench.add(
        "create",
        help_text="Create a bench.",
        audiences=("agent",),
        skills=("create-bench",),
        scenario="A case passed its baseline run.",
    )
    run = bench.add(
        "run",
        help_text="Run a bench.",
        audiences=("user", "agent"),
        skills=("run-bench",),
        scenario="A bench exists.",
    )
    run.add_argument("name")
    assert vars(parser.parse_args(["bench", "run", "demo"])) == {
        "command": "bench",
        "bench_command": "run",
        "name": "demo",
    }
    groups = agent_commands(registry.entries())
    assert [command.name for command in groups["create-bench"]] == ["bench create"]
    assert [command.name for command in groups["run-bench"]] == ["bench run"]
    assert "  dryheave bench run\n      Run a bench.\n      When: A bench exists." in (
        render_agent_commands(groups)
    )


def test_group_level_metadata_lists_the_group_itself() -> None:
    registry = _registry()
    registry.group(
        "logs",
        help_text="Find logs.",
        audiences=("agent",),
        skills=("create-voice",),
        scenario="The user wants a voice.",
    )
    assert [command.name for command in registry.entries()] == ["logs"]


@pytest.mark.parametrize(
    "audiences,skills,scenario",
    [
        (("user",), ("run-bench",), "When a run finished."),
        (("agent",), ("run-bench",), None),
        (("agent",), (), "When a run finished."),
        (("agent",), ("run-bench",), "Two\nlines."),
        (("advanced", "agent"), (), None),
    ],
)
def test_group_refuses_inconsistent_metadata(
    audiences: tuple[Audience, ...], skills: tuple[Skill, ...], scenario: str | None
) -> None:
    with pytest.raises(ValueError, match="extension"):
        _registry().group(
            "extension",
            help_text="Extension.",
            audiences=audiences,
            skills=skills,
            scenario=scenario,
        )


@pytest.mark.parametrize(
    "audiences,skills,scenario",
    [
        (("user",), (), None),
        (("agent",), ("run-bench",), ""),
        (("agent",), ("run-bench", "run-bench"), "When a run finished."),
    ],
)
def test_group_subcommand_refuses_bad_metadata_or_a_wider_audience(
    audiences: tuple[Audience, ...], skills: tuple[Skill, ...], scenario: str | None
) -> None:
    group = _registry().group("extension", help_text="Extension.", audiences=("agent",))
    with pytest.raises(ValueError, match="extension sub"):
        group.add("sub", help_text="Sub.", audiences=audiences, skills=skills, scenario=scenario)
