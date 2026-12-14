import re

CLAUDE_EFFORTS = ("low", "medium", "high", "max")
CLAUDE_EFFORT_TEXT = ", ".join(CLAUDE_EFFORTS[:-1]) + " or " + CLAUDE_EFFORTS[-1]
HAIKU_EFFORT_VERSION = (5, 5)
HAIKU_VERSION = re.compile(r"haiku-(\d+)(?:[-.](\d{1,2}))?(?!\d)")


def haiku_takes_effort(model: str) -> bool:
    match = HAIKU_VERSION.search(model.lower())
    if match is None:
        return False
    return (int(match[1]), int(match[2] or 0)) >= HAIKU_EFFORT_VERSION


def validate_effort(model: str | None, effort: str | None) -> None:
    if effort is None:
        return
    if effort not in CLAUDE_EFFORTS:
        raise ValueError("Claude effort must be " + CLAUDE_EFFORT_TEXT)
    name = (model or "").lower()
    if "haiku" in name:
        if not haiku_takes_effort(name):
            raise ValueError(
                "Explicit Claude effort on Haiku needs Haiku 5.5 or later, named with its "
                "version (for example claude-haiku-5-5); Haiku 4.5 has no effort setting"
            )
        return
    if not any(family in name for family in ("sonnet", "opus")):
        raise ValueError(
            "Explicit Claude effort requires a supported Sonnet, Opus or Haiku 5.5+ model"
        )
    if effort == "max" and "opus" not in name:
        raise ValueError("Maximum Claude effort requires an Opus or Haiku 5.5+ model")
