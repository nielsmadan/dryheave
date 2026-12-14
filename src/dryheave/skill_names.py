from typing import Literal, get_args

SkillName = Literal[
    "dryheave-create-voice",
    "dryheave-create-case",
    "dryheave-run-baseline",
    "dryheave-create-bench",
    "dryheave-run-bench",
    "dryheave-explain-results",
]
RetiredSkillName = Literal[
    "dryheave-collect",
    "dryheave-case",
    "dryheave-results",
    "dryheave-voice-profile",
    "dryheave-generate-problem",
    "dryheave-agent-profile",
]
SKILL_NAMES: tuple[SkillName, ...] = get_args(SkillName)
RETIRED_SKILL_NAMES: tuple[RetiredSkillName, ...] = get_args(RetiredSkillName)
ALL_SKILL_NAMES: tuple[SkillName | RetiredSkillName, ...] = (*SKILL_NAMES, *RETIRED_SKILL_NAMES)
