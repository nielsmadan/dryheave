import re

import pytest

from dryheave.claude_policy import haiku_takes_effort, validate_effort


@pytest.mark.parametrize(
    ("model", "effort"),
    [
        ("claude-haiku-5-5", "low"),
        ("claude-haiku-5-5", "max"),
        ("claude-haiku-6", "medium"),
        ("claude-sonnet-4-6", "high"),
        ("claude-opus-5", "max"),
        ("claude-haiku-4-5", None),
    ],
)
def test_supported_efforts_are_accepted(model, effort):
    validate_effort(model, effort)


@pytest.mark.parametrize(
    ("model", "effort", "message"),
    [
        ("claude-haiku-4-5-20251001", "low", "Haiku 4.5 has no effort setting"),
        ("haiku", "low", "Haiku 5.5 or later, named with its version"),
        ("claude-sonnet-4-6", "max", "Maximum Claude effort requires an Opus or Haiku 5.5+ model"),
        (None, "low", "requires a supported Sonnet, Opus or Haiku 5.5+ model"),
        ("claude-sonnet-4-6", "extreme", "Claude effort must be low, medium, high or max"),
    ],
)
def test_unsupported_efforts_are_refused(model, effort, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        validate_effort(model, effort)


def test_haiku_takes_effort_from_version_5_5():
    assert [
        haiku_takes_effort(model)
        for model in ("claude-haiku-5-5", "claude-haiku-5.5", "claude-haiku-5-4", "claude-haiku")
    ] == [True, True, False, False]
