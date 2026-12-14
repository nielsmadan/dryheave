import re
from typing import Literal

InjectionReason = Literal[
    "agents_instructions",
    "environment_context",
    "skill_wrapper",
    "command_wrapper",
    "system_reminder",
    "harness_event",
    "unrecognized_wrapper",
]
HARNESS_WRAPPERS: tuple[tuple[InjectionReason, re.Pattern[str]], ...] = (
    ("system_reminder", re.compile(r"<system-reminder>.*?(?:</system-reminder>|\Z)", re.DOTALL)),
    (
        "agents_instructions",
        re.compile(r"<user_instructions>.*?(?:</user_instructions>|\Z)", re.DOTALL),
    ),
    (
        "environment_context",
        re.compile(r"<environment_context>.*?(?:</environment_context>|\Z)", re.DOTALL),
    ),
    ("skill_wrapper", re.compile(r"<skill(?:\s[^>]*)?>.*?(?:</skill>|\Z)", re.DOTALL)),
    (
        "command_wrapper",
        re.compile(
            r"<(command-name|command-message|command-args|local-command-stdout"
            r"|local-command-stderr)>.*?(?:</\1>|\Z)",
            re.DOTALL,
        ),
    ),
    ("harness_event", re.compile(r"<harness-event>.*?(?:</harness-event>|\Z)", re.DOTALL)),
)
INSTRUCTION_BLOCK = re.compile(
    r"^(?:Contents of \S*(?:AGENTS|CLAUDE)\.md|# (?:AGENTS|CLAUDE)\.md)", re.MULTILINE
)
SKILL_BODY = re.compile(
    r"^(?:Base directory for this skill: \S"
    r"|<system-notification>\s*Skills provide specialized capabilities)",
    re.MULTILINE,
)
UNRECOGNIZED_WRAPPER = re.compile(r"<([a-zA-Z][\w.-]*)(?:\s[^>]*)?>.*</\1>", re.DOTALL)
Classification = Literal["genuine", "harness_injected", "unclassified"]


def classify_user_event(text: str) -> tuple[Classification, tuple[InjectionReason, ...], str]:
    reasons: list[InjectionReason] = []
    residue = text
    for reason, pattern in HARNESS_WRAPPERS:
        stripped, count = pattern.subn("", residue)
        if count:
            reasons.append(reason)
            residue = stripped
    instructions = INSTRUCTION_BLOCK.search(residue)
    if instructions is not None:
        residue = residue[: instructions.start()]
        if "agents_instructions" not in reasons:
            reasons.append("agents_instructions")
    skill_body = SKILL_BODY.search(residue)
    if skill_body is not None:
        residue = residue[: skill_body.start()]
        if "skill_wrapper" not in reasons:
            reasons.append("skill_wrapper")
    remainder = residue.strip()
    if remainder and UNRECOGNIZED_WRAPPER.fullmatch(remainder):
        return "unclassified", (*reasons, "unrecognized_wrapper"), ""
    if remainder:
        return "genuine", (), remainder
    if reasons:
        return "harness_injected", tuple(reasons), ""
    return "unclassified", (), ""
