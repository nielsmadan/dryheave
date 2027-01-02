import pytest

from dryheave.pi_policy import PI_EFFORT_TEXT, validate_pi_effort


def test_validate_pi_effort_accepts_off_through_max_and_rejects_ultra():
    for effort in (None, "off", "minimal", "low", "medium", "high", "xhigh", "max"):
        validate_pi_effort(effort)
    with pytest.raises(ValueError, match="Pi effort must be one of " + PI_EFFORT_TEXT):
        validate_pi_effort("ultra")
    assert PI_EFFORT_TEXT.endswith("xhigh or max")
