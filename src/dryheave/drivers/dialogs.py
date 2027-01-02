import re
import textwrap
import unicodedata
from dataclasses import dataclass
from itertools import takewhile

from pydantic import JsonValue

from dryheave.drivers.models import DialogRow, Observation, QuestionDialog, Screen
from dryheave.models import AgentKind

CODEX_LARGE_PASTE_THRESHOLD = 1000
CODEX_EMPTY_PLACEHOLDERS = {"Ask Codex to do anything", "Ask a follow-up question"}

CODEX_APPROVALS = (
    "Do you trust the contents of this directory?",
    "Trust this folder?",
    "Would you like to run the following command?",
    "Would you like to make the following edits?",
    "Do you want to approve network access",
    "Would you like to grant these permissions?",
    "Hooks need review",
)
RULE = re.compile("\u2500+")
MENU_HIGHLIGHT = re.compile(r"\s+\u276f (/\S+)(?:\s{2,}|$)")
MENU_ROW = re.compile(r"\s+(?:[/\u2026]\S|No commands match \")")
MENU_NO_MATCH = re.compile(r'\s+No commands match "')
MENU_GAP_LINES = 3
DETACHED_HIGHLIGHT = re.compile(r"\s+\u276f (/[\w.:-]+)(?:\s{2,}|$)")
PI_SCROLL_RULE = re.compile(r"^\u2500+\s*\u2191\s*(\d+)\s+more\s*\u2500+$")
PI_BUSY_RULE = re.compile(r"^\u2500+\s*[^\s\u2500].*\u2500$")
PI_STATUS_LINE = re.compile(r"(?:(?:\d+(?:\.\d+)?)%|\?)/\d+(?:\.\d+)?[kKmMbB]?\b")
PI_NO_MODELS = "Warning: No models available. Use /login to log into a provider"
PI_PRETURN_ERRORS = (
    "Error: No API key found for ",
    "Error: Authentication failed",
    "Error: No model selected.",
    "Error: Failed to resolve ",
)
PI_PASTE_LINES = re.compile(r"\[paste #\d+ \+(\d+) lines\]")
PI_PASTE_CHARS = re.compile(r"\[paste #\d+ (\d+) chars\]")
PI_PASTE_MAX_LINES = 10
PI_PASTE_MAX_CHARS = 1000
PI_TRUST_TITLE = "Trust project folder?"
PI_SELECT_FOOTER = re.compile(
    r"\u2191\u2193 navigate\s+enter select(?:\s+escape/ctrl\+c cancel)?", re.IGNORECASE
)
PI_CANCEL_FOOTER = re.compile(r"escape/ctrl\+c cancel", re.IGNORECASE)
PI_MENU_ROW = re.compile(r"^(?:\u2192 |  )\S")
PI_RULE_MIN = 20
PI_MENU_MAX_ROWS = 10
PI_MIN_EDITOR_LINES = 4


@dataclass(frozen=True)
class CommandMenu:
    highlighted: str | None


CLAUDE_APPROVALS = (
    "Do you trust the files in this folder?",
    "Do you want to proceed?",
    "Allow this command?",
    "Do you want to make this edit",
)
CLAUDE_STARTUP = (
    "Accessing workspace:",
    "Quick safety check:",
    "Trust this repository?",
    "Allow external CLAUDE.md file imports?",
)
CONFIRM_FOOTER = re.compile(
    r"(?:press )?enter (?:to )?(?:confirm|continue)"
    r"(?:(?: or | \u00b7 )esc (?:to )?(?:cancel|go back|skip))?"
    r"|(?:tab to amend \u00b7 )?esc to cancel"
)
QUESTION_FOOTER = re.compile(r"\S+ to select(?: \u00b7 .+)? \u00b7 \S+ to cancel", re.IGNORECASE)
CHAT_ROW = re.compile(r"(?P<marker>\u276f)?\s*(?:(?P<number>\d+)\. )?Chat about this")
DIALOG_RULE = re.compile("[\u2500\u254c]+")
ROW_MARKERS = "\u276f\u2191\u2193"
NUMBERED_ROW = re.compile(r"(?P<number>\d+)\.\s+(?P<rest>\S.*)")
CHECKBOX_ROW = re.compile(r"\[(?P<mark>.)\]\s+(?P<label>\S.*)")
CHECKED_MARKS = {"\u2714", "\u2713", "\u221a", "\u00d7"}
SUBMIT_LABELS = {"Next", "Submit"}
TAB_MARKS = ("\u2610", "\u2612", "\u2190")
GUTTER = "\u2502\u258e\u2503 "
COMMITTED = " \u2714"
REVIEW_TITLE = "Review your answers"
REVIEW_PROMPT = "Ready to submit your answers?"
REVIEW_ROW = re.compile(r"(?P<marker>\u276f)?\s*(?:\d+\.\s+)?(?P<label>Submit answers|Cancel)")
UNANSWERED = "You have not answered all questions"
REVIEW_ROWS = 2
QUESTION_TAIL = 3
MIN_ROWS = 2
PREVIEW_COLUMN = 30
PREVIEW_GAP = 4
PREVIEW_FOOTER = " \u00b7 n to add notes \u00b7 "
UNRECOGNIZED = "Unrecognized native dialog requires input."
PERMISSION_PHRASES = re.compile(
    r"don'?t ask (?:me )?again|do not ask (?:me )?again|what to do differently|allow all edits"
    r"|grant (?:these )?permissions?|trust (?:this|the) (?:folder|files|contents|directory)"
    r"|^trust this .*\?|^do you want to (?:proceed|make|create|allow|run|execute|approve"
    r"|overwrite|delete|remove|fetch|edit|write|use|download|install)\b|^allow .*\?$"
    r"|^allow (?:and|for this session)\b|^approve .*\?$|would you like to proceed\?"
    r"|^ready to code\?|^(?:enter|exit) plan mode\?|^use (?:skill \".*\"|this skill)\?"
    r"|^run a dynamic workflow\?|^yes, .*(?:auto mode|auto-accept edits|bypass permissions)"
    r"|^select login method|^sign in with",
    re.IGNORECASE,
)
ESCALATION = re.compile(
    r"auto[ -]?mode|auto-accept|accept edits|bypass|don'?t ask (?:me )?again|always allow"
    r"|allow all|allow and|and allow|trust|dangerously|skip[ -]permissions|yolo"
    r"|\ballow\b|\bdeny\b|\bapprove\b",
    re.IGNORECASE,
)
QUOTES = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201a": "'",
        "\u201b": "'",
        "\u2032": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u201e": '"',
        "\u201f": '"',
        "\u2033": '"',
    }
)
INVISIBLE = re.compile("[\u00ad\u200b-\u200f\u2060\ufeff]")
ROW_PREFIX = re.compile(r"^[\u276f\u203a\u00bb>]?\s*(?:\d+\.\s+)?")
OPTION_LINE = re.compile(r"[\u276f\u203a\u00bb>]|\d+\.\s|\[.\]\s")
CHROME_PREFIX = re.compile(r"^[\u276f\u203a\u00bb>]?\s*(?:\d+\.\s+)?(?:\[.\]\s+)?")
CLAUDE_QUESTION_ROWS = {
    "Type something",
    "Type something.",
    "Type something...",
    "Type something else",
    "Chat about this",
}
CLAUDE_TABS_TITLE = "Ask  "
CLAUDE_MENU_TITLES = ("Ask \u00b7 ", CLAUDE_TABS_TITLE)
CLAUDE_MENU_FOOTER = re.compile(r"\benter to \S+.* esc to cancel$", re.IGNORECASE)
MENU_NAVIGATION = "\u2191/\u2193 to navigate \u00b7 "
CLAUDE_MENU_NAVIGATION = re.compile(rf"{MENU_NAVIGATION}.*\besc to cancel$", re.IGNORECASE)
MENU_TITLE = re.compile("  Ask \u00b7 (?P<header>\\S.*)")
MENU_TABS = re.compile(r"  Ask  (?P<tabs>\S.*)   Submit")
MENU_TAB_GAP = "   "
MENU_SEVERAL = re.compile("[\u2610\u2612\u2713\u2714\u2190\u2192\u00b7]|\\d\\s*(?:/|of)\\s*\\d")
MENU_GUTTER = "  \u2502"
MENU_OPTION = re.compile(r"  (?P<marker>[\u276f ]) (?P<number>[1-9]\d*)\. (?P<label>\S.*)")
MENU_CONTINUATION = " " * 7
MENU_BOXED = re.compile("  [\u276f ] 1\\. \\[.\\] ")
MENU_SUBMIT_ROW = re.compile("  (?P<marker>[\u276f ])    (?P<label>Next|Submit)")
MENU_BLANK_TICKED = "[\u2714]"
MENU_REVIEW_ROWS = ["  \u276f 1. Submit answers", "    2. Cancel"]
MENU_REVIEW_QUESTION = "Submit answers?"
MENU_PLAIN_QUESTION = re.compile("  [^\\s\u276f\u2502].*")
MENU_EDITOR = "(?: \u00b7 ctrl\\+g to edit in [^\u00b7]+)?"
MENU_FOOTERS = {
    form: re.compile(f"  {MENU_NAVIGATION}{keys} \u00b7 esc to cancel")
    for form, keys in {
        ("single", "option"): "enter to select",
        ("single", "text"): f"enter to submit{MENU_EDITOR}",
        ("tabs", "option"): "\u2190/\u2192 to switch \u00b7 enter to select",
        ("tabs", "text"): f"enter to submit{MENU_EDITOR}",
        ("boxes", "option"): "\u2190/\u2192 to switch \u00b7 space to toggle",
        ("boxes", "text"): f"enter to confirm{MENU_EDITOR}",
        ("boxes", "submit"): "enter to confirm",
        ("single-boxes", "option"): "space to toggle",
        ("single-boxes", "text"): f"enter to confirm{MENU_EDITOR}",
        ("single-boxes", "submit"): "enter to confirm",
    }.items()
}
MENU_BOX_FORMS = {"boxes", "single-boxes"}
MENU_CHECKBOX = re.compile(r"\[.\]\s|[\u2610\u2611\u2612\u25a1\u25a0\u25cb\u25cf\u25ef\u25c9]")
CODEX_QUESTION = re.compile(r"Question \d+/\d+(?:\s|$)")
CODEX_SUBMIT = re.compile(r"(?:^|\| )\S+ to submit (?:answer|all)(?: \||$)", re.IGNORECASE)
CLAUDE_CHROME_TAIL = 6
NUMBERED_OPTION = re.compile(r"^[\u276f\u203a\u00bb>]?\s*\d+\.\s")
CODEX_FOOTER_TAIL = 2


@dataclass(frozen=True)
class BodyLine:
    kind: str
    text: str
    focused: bool = False


def _pi_is_rule(line: str) -> bool:
    stripped = line.strip()
    return len(stripped) >= PI_RULE_MIN and RULE.fullmatch(stripped) is not None


def _pi_bottom_rule(lines: list[str], status: int) -> int | None:
    for index in range(status - 1, -1, -1):
        if _pi_is_rule(lines[index]):
            return index
        if status - index - 1 > PI_MENU_MAX_ROWS + 1:
            return None
        if index < status - 1 and lines[index].strip() and PI_MENU_ROW.match(lines[index]) is None:
            return None
    return None


@dataclass(frozen=True)
class PiEditor:
    top: int
    bottom: int
    status: int
    scrolled: bool


def _pi_editor(lines: list[str]) -> PiEditor | None:
    non_empty = [index for index, line in enumerate(lines) if line.strip()]
    if len(non_empty) < PI_MIN_EDITOR_LINES:
        return None
    status = non_empty[-1]
    if PI_STATUS_LINE.search(lines[status]) is None:
        return None
    bottom = _pi_bottom_rule(lines, status)
    if bottom is None:
        return None
    for index in range(bottom - 1, -1, -1):
        stripped = lines[index].strip()
        if _pi_is_rule(stripped):
            return PiEditor(index, bottom, status, scrolled=False)
        if PI_SCROLL_RULE.fullmatch(stripped) is not None:
            return PiEditor(index, bottom, status, scrolled=True)
        if PI_BUSY_RULE.fullmatch(stripped) is not None:
            return None
    return None


def pi_busy(screen: Screen) -> bool:
    lines = screen.text.splitlines()
    non_empty = [index for index, line in enumerate(lines) if line.strip()]
    if len(non_empty) < PI_MIN_EDITOR_LINES:
        return False
    status = non_empty[-1]
    if PI_STATUS_LINE.search(lines[status]) is None:
        return False
    bottom = _pi_bottom_rule(lines, status)
    if bottom is None:
        return False
    for index in range(bottom - 1, -1, -1):
        stripped = lines[index].strip()
        if _pi_is_rule(stripped) or PI_SCROLL_RULE.fullmatch(stripped) is not None:
            return False
        if PI_BUSY_RULE.fullmatch(stripped) is not None:
            return True
    return False


def pi_preturn_error_lines(screen: Screen) -> tuple[str, ...]:
    raw_lines = screen.text.splitlines()
    editor = _pi_editor(raw_lines)
    if editor is None:
        return ()
    return tuple(
        stripped
        for line in raw_lines[: editor.top]
        if (stripped := line.strip()) and stripped.startswith(PI_PRETURN_ERRORS)
    )


def pi_preturn_error(screen: Screen, *, prior: tuple[str, ...] = ()) -> Observation | None:
    raw_lines = screen.text.splitlines()
    editor = _pi_editor(raw_lines)
    if editor is None:
        return None
    content = "\n".join(line.rstrip() for line in raw_lines[editor.top + 1 : editor.bottom]).strip()
    if content:
        return None
    matching = tuple(
        stripped
        for line in raw_lines[: editor.top]
        if (stripped := line.strip()) and stripped.startswith(PI_PRETURN_ERRORS)
    )
    if not matching or len(matching) <= len(prior):
        return None
    matched = matching[-1]
    return Observation(state="error", reason=f"Pi turn failed: {matched}", text=matched)


def _pi_dialog(screen: Screen) -> Observation | None:
    text = screen.text
    raw_lines = text.splitlines()
    lines = [stripped for line in raw_lines if (stripped := line.strip())]
    if not lines:
        return None
    if PI_NO_MODELS in text:
        editor = _pi_editor(raw_lines)
        if editor is None or "no-model" in raw_lines[editor.status]:
            return Observation(
                state="unsupported",
                reason="Pi has no available model or credentials.",
                text=text,
            )
    content_lines = [line for line in lines if not _pi_is_rule(line)]
    if not content_lines:
        return None
    footer_line = content_lines[-1]
    has_select = PI_SELECT_FOOTER.search(footer_line) is not None
    if PI_TRUST_TITLE in content_lines and has_select:
        return Observation(
            state="approval",
            reason="Native approval or trust dialog requires explicit operator policy.",
            text=text,
        )
    has_cancel = PI_CANCEL_FOOTER.search(footer_line) is not None and any(
        line.startswith("\u2192 ") for line in content_lines[:-1]
    )
    if not (has_select or has_cancel):
        return None
    if _pi_editor(raw_lines) is not None:
        return None
    return unrecognized(text)


def dialog(agent: AgentKind, screen: Screen) -> Observation | None:
    if agent == AgentKind.PI:
        return _pi_dialog(screen)
    found = _known_dialog(agent, screen)
    if found is None and agent == AgentKind.CLAUDE and _claude_menu(screen.text) is not None:
        return unrecognized(screen.text)
    return found


def _known_dialog(agent: AgentKind, screen: Screen) -> Observation | None:
    text = screen.text
    lines = text.splitlines()
    special = claude_dialog(screen) if agent == AgentKind.CLAUDE else None
    markers = "\u203a»>" if agent == AgentKind.CODEX else "\u276f"
    positions = [i for i, line in enumerate(lines) if line.lstrip().startswith(tuple(markers))]
    if special is not None or not positions:
        return special
    position = positions[-1]
    indentation = len(lines[position]) - len(lines[position].lstrip())
    selected = lines[position].lstrip()[1:].strip()
    visible = [line.strip() for line in lines if line.strip()]
    footer = visible[-1].lower()
    if (
        agent == AgentKind.CODEX
        and lines[position].strip() == "\u203a Input disabled."
        and indentation == min(len(lines[i]) - len(lines[i].lstrip()) for i in positions)
        and all(
            not line.strip()
            or line.strip() == "? for shortcuts"
            or re.fullmatch("─+", line.strip())
            for line in lines[position + 1 :]
        )
    ):
        return Observation(state="unsupported", reason="Native input is disabled.", text=text)
    titles = [line.strip() for line in lines[:position]]
    if (
        re.fullmatch(r"(?:tab to add notes \| )?enter to submit answer \| esc to interrupt", footer)
        and any(re.fullmatch(r"Question \d+/\d+(?: \(\d+ unanswered\))?", line) for line in titles)
        and (re.match(r"\d+\. ", selected) or selected == "Type your answer (optional)")
    ):
        return Observation(
            state="structured_input",
            reason="Native structured question requires a dialog-specific response adapter.",
            text=text,
        )
    numbered = re.match(r"\d+\. ", selected) is not None
    confirmed = CONFIRM_FOOTER.fullmatch(footer) is not None
    if not numbered or not confirmed:
        listed = (numbered and selection_list(lines, position, screen.cursor)) or (
            agent == AgentKind.CLAUDE and confirmed
        )
        return unrecognized(text) if listed else None
    anchors = CODEX_APPROVALS if agent == AgentKind.CODEX else CLAUDE_APPROVALS
    if any(line in anchors for line in titles) or (
        agent == AgentKind.CODEX
        and any(
            line.startswith("Do you trust the contents of this directory? Working with untrusted")
            or re.fullmatch(r"Do you want to approve network access to .+\?", line)
            for line in titles
        )
    ):
        return Observation(
            state="approval",
            reason="Native approval or trust dialog requires explicit operator policy.",
            text=text,
        )
    if (
        "Choose how you want to use Codex." in titles
        or "Sign in with ChatGPT to use Codex as part of your paid plan" in titles
        or "Select login method" in titles
    ):
        return Observation(
            state="unsupported", reason="Native authentication requires input.", text=text
        )
    if "Submit with unanswered questions?" in titles:
        return Observation(
            state="unsupported",
            reason="Unanswered-question confirmation requires a dialog-specific policy.",
            text=text,
        )
    return unrecognized(text)


def unrecognized(text: str) -> Observation:
    return Observation(state="unsupported", reason=UNRECOGNIZED, text=text)


def normalized(text: str) -> str:
    return INVISIBLE.sub("", unicodedata.normalize("NFKC", text)).translate(QUOTES)


def screen_lines(text: str) -> tuple[str, ...]:
    lines = [normalized(line).rstrip() for line in text.splitlines()]
    kept = [index for index, line in enumerate(lines) if line]
    return tuple(lines[kept[0] : kept[-1] + 1]) if kept else ()


def screen_identity(text: str) -> tuple[str, ...]:
    lines = [line.strip() for line in screen_lines(text)]
    menu = _claude_menu(text)
    if menu is not None:
        title, *rest = menu
        rows = [line.removeprefix("\u276f").lstrip() for line in rest[:-1]]
        lines = [title.replace(COMMITTED, ""), *rows]
    kept: list[str] = []
    in_option = False
    for line in lines:
        in_option = bool(line) and (in_option or OPTION_LINE.match(line) is not None)
        if line and not in_option:
            kept.append(line)
    return tuple(kept)


def permission_like(text: str) -> bool:
    return any(
        PERMISSION_PHRASES.search(ROW_PREFIX.sub("", line.strip()))
        for line in normalized(text).splitlines()
    )


def option_rows(agent: AgentKind, screen: Screen, key: str) -> tuple[str, ...]:
    lines = [normalized(line).rstrip() for line in screen.text.splitlines()]
    markers = "\u203a\u00bb>" if agent == AgentKind.CODEX else "\u276f"
    if key.isdigit():
        number = re.compile(rf"[{markers}]?\s*{key}\.\s")
        starts = [index for index, line in enumerate(lines) if number.match(line.strip())][-1:]
    else:
        starts = [
            index for index, line in enumerate(lines) if line.lstrip().startswith(tuple(markers))
        ][-1:]
    if key == "Enter":
        starts += [
            index
            for index, line in enumerate(lines)
            if (box := CHECKBOX_ROW.search(line)) is not None and box["mark"] in CHECKED_MARKS
        ]
    return tuple(_option_text(lines, index) for index in starts)


def _option_text(lines: list[str], start: int) -> str:
    following = takewhile(
        lambda line: bool(line.strip()) and not OPTION_LINE.match(line.strip()), lines[start + 1 :]
    )
    return " ".join(
        [ROW_PREFIX.sub("", lines[start].strip()), *(line.strip() for line in following)]
    )


def escalation(agent: AgentKind, screen: Screen, key: str | None, target: str | None) -> str | None:
    if key is None or key not in {"Enter", "Space", *"123456789"}:
        return None
    chosen = (*option_rows(agent, screen, key), *(() if target is None else (target,)))
    return next((text for text in chosen if ESCALATION.search(normalized(text))), None)


def footer(screen: Screen) -> str | None:
    return next((line.strip() for line in reversed(screen.text.splitlines()) if line.strip()), None)


def awaits_screen(observation: Observation) -> bool:
    return observation.state == "structured_input" or (
        observation.state == "unsupported" and observation.reason == UNRECOGNIZED
    )


def composer_ready(agent: AgentKind, screen: Screen) -> bool:
    lines = screen.text.splitlines()
    if agent == AgentKind.PI:
        return _pi_editor(lines) is not None
    position = composer_row(agent, lines)
    if position is None:
        return False
    above = next((line.strip() for line in reversed(lines[:position]) if line.strip()), "")
    below = [line.strip() for line in lines[position + 1 :] if line.strip()]
    return RULE.fullmatch(above) is not None or any(
        line == "? for shortcuts" or "context left" in line for line in below
    )


def _claude_menu(text: str) -> list[str] | None:
    lines = [line.strip() for line in normalized(text).splitlines() if line.strip()]
    below = list(takewhile(lambda line: not RULE.fullmatch(line), reversed(lines)))[::-1]
    found = 0 < len(below) < len(lines) and below[0].startswith(CLAUDE_MENU_TITLES)
    return below if found else None


def _menu_chrome(text: str) -> bool:
    menu = _claude_menu(text)
    return (
        menu is not None
        and len(menu) >= QUESTION_TAIL
        and (
            CLAUDE_MENU_NAVIGATION.match(menu[-1]) is not None
            or (menu[1].startswith("\u2502") and CLAUDE_MENU_FOOTER.search(menu[-1]) is not None)
        )
    )


def question_chrome(agent: AgentKind, text: str) -> bool:
    lines = [line.strip() for line in normalized(text).splitlines() if line.strip()]
    if agent == AgentKind.CLAUDE:
        tail = lines[-CLAUDE_CHROME_TAIL:]
        rows = [CHROME_PREFIX.sub("", line) for line in tail]
        markers = [index for index, row in enumerate(rows) if row in CLAUDE_QUESTION_ROWS]
        options_after_marker = markers and any(
            NUMBERED_OPTION.match(line) and rows[index] not in CLAUDE_QUESTION_ROWS
            for index, line in enumerate(tail)
            if index > markers[-1]
        )
        return (
            (bool(markers) and not options_after_marker)
            or ("Submit answers" in rows and REVIEW_TITLE in lines)
            or _menu_chrome(text)
        )
    if agent == AgentKind.CODEX:
        return any(map(CODEX_SUBMIT.search, lines[-CODEX_FOOTER_TAIL:])) and any(
            CODEX_QUESTION.match(line) for line in lines[:-1]
        )
    return False


def answerable_screen(agent: AgentKind, screen: Screen) -> bool:
    found = dialog(agent, screen)
    if (
        found is None
        or not awaits_screen(found)
        or not question_chrome(agent, screen.text)
        or permission_like(screen.text)
    ):
        return False
    parsed = question_dialog(screen) if agent == AgentKind.CLAUDE else None
    return parsed is None or (parsed.kind == "review" and parsed.complete)


def claude_dialog(screen: Screen) -> Observation | None:
    if question_dialog(screen) is not None:
        return Observation(
            state="structured_input",
            reason="Native question dialog awaits a selection.",
            text=screen.text,
        )
    visible = [line.strip() for line in screen.text.splitlines() if line.strip()]
    if (
        visible
        and CONFIRM_FOOTER.fullmatch(visible[-1].lower())
        and any(line.startswith(CLAUDE_STARTUP) for line in visible)
        and any(line.startswith("\u276f") for line in visible)
    ):
        return Observation(
            state="approval",
            reason="Native startup trust or import dialog requires explicit operator policy.",
            text=screen.text,
        )
    return None


def question_dialog(screen: Screen) -> QuestionDialog | None:
    lines = [line.rstrip() for line in screen.text.splitlines()]
    visible = [index for index, line in enumerate(lines) if line.strip()]
    if not visible:
        return None
    return (
        _review(lines, visible)
        or _question(lines, visible)
        or _menu_review(lines, visible)
        or _menu(lines, visible)
    )


def _review(lines: list[str], visible: list[int]) -> QuestionDialog | None:
    stripped = [line.strip() for line in lines]
    if REVIEW_TITLE not in stripped or REVIEW_PROMPT not in stripped:
        return None
    prompt = max(index for index, line in enumerate(stripped) if line == REVIEW_PROMPT)
    if stripped.index(REVIEW_TITLE) > prompt:
        return None
    matches = [REVIEW_ROW.fullmatch(stripped[index]) for index in visible if index > prompt]
    if len(matches) != REVIEW_ROWS or None in matches:
        return None
    rows = tuple(DialogRow(kind="option", label=match["label"]) for match in matches if match)
    focused = [index for index, match in enumerate(matches) if match and match["marker"]]
    if {row.label for row in rows} != {"Submit answers", "Cancel"} or len(focused) > 1:
        return None
    return QuestionDialog(
        kind="review",
        question=REVIEW_PROMPT,
        rows=rows,
        focused=focused[0] if focused else None,
        complete=not any(UNANSWERED in line for line in stripped[:prompt]),
    )


def _question(lines: list[str], visible: list[int]) -> QuestionDialog | None:
    if len(visible) < QUESTION_TAIL or not QUESTION_FOOTER.fullmatch(lines[visible[-1]].strip()):
        return None
    chat_line = lines[visible[-2]]
    chat = CHAT_ROW.fullmatch(chat_line.strip())
    rule = visible[-3]
    if chat is None or not DIALOG_RULE.fullmatch(lines[rule].strip()):
        return None
    start = len(chat_line) - len(chat_line.lstrip())
    lead = start if chat["marker"] else start - 2
    top = next(
        (
            index
            for index in reversed(visible)
            if index < rule and DIALOG_RULE.fullmatch(lines[index].strip())
        ),
        None,
    )
    if lead < 0 or top is None:
        return None
    preview = chat["number"] is None
    source = [lines[index] for index in visible if top < index < rule]
    columns = _option_column(source, lead, lines[visible[-1]]) if preview else source
    body = None if columns is None else _body_lines(columns, lead)
    if body is None:
        return None
    headers = list(takewhile(lambda line: line.kind == "title", body))
    entries = body[len(headers) :]
    if not entries or any(line.kind == "title" for line in entries):
        return None
    titles = [line.text for line in headers]
    if titles and titles[0].startswith(TAB_MARKS):
        titles = titles[1:]
    question = " ".join(title.lstrip(GUTTER) for title in titles).strip()
    rows = _preview_rows(entries) if preview else _rows(entries)
    if not question or rows is None or len(rows) < MIN_ROWS:
        return None
    multi = rows[0][0].checked is not None
    count = sum(row.kind != "submit" for row, _ in rows)
    if (
        (not preview and int(chat["number"]) != count + 1)
        or any((row.checked is not None) != multi for row, _ in rows if row.kind != "submit")
        or any(row.kind == "submit" for row, _ in rows) != multi
    ):
        return None
    focused = [index for index, (_, focus) in enumerate(rows) if focus]
    return QuestionDialog(
        kind="question",
        question=question,
        rows=tuple(row for row, _ in rows),
        focused=focused[0] if len(focused) == 1 else None,
        multi_select=multi,
    )


def _menu_parts(lines: list[str], visible: list[int]) -> tuple[str, list[str], str] | None:
    top = next((index for index in reversed(visible) if RULE.fullmatch(lines[index])), None)
    if top is None:
        return None
    title, *body = lines[top + 1 : visible[-1]] or [""]
    return title, body, lines[visible[-1]]


def _menu_review(lines: list[str], visible: list[int]) -> QuestionDialog | None:
    parts = _menu_parts(lines, visible)
    if parts is None:
        return None
    title, body, keys = parts
    tabs = _menu_tabs(title)
    if tabs is None or not MENU_FOOTERS["tabs", "option"].fullmatch(keys):
        return None
    answers = body[1 : 1 + len(tabs)]
    if body != ["", *answers, "", *MENU_REVIEW_ROWS, ""]:
        return None
    found = [
        re.fullmatch(rf"  {re.escape(tab.removesuffix(COMMITTED))}: {{2,}}(?P<answer>\S.*)", line)
        for tab, line in zip(tabs, answers, strict=True)
    ]
    given = [match["answer"] for match in found if match]
    if len(given) != len(tabs) or permission_like("\n".join([title, *tabs, *answers, *given])):
        return None
    return QuestionDialog(
        kind="review",
        question=MENU_REVIEW_QUESTION,
        rows=tuple(DialogRow(kind="option", label=label) for label in ("Submit answers", "Cancel")),
        focused=0,
        tabbed=True,
        complete=all(tab.endswith(COMMITTED) for tab in tabs),
    )


def _menu(lines: list[str], visible: list[int]) -> QuestionDialog | None:
    parts = _menu_parts(lines, visible)
    if parts is None:
        return None
    title, body, keys = parts
    form = _menu_form(title, body)
    if form is None:
        return None
    boxed = form in MENU_BOX_FORMS
    asked, question = _menu_question(body[1:])
    entries = body[1 + len(asked) : -1]
    submit = MENU_SUBMIT_ROW.fullmatch(entries[-1]) if boxed else None
    numbered = _menu_rows(entries[:-1] if submit else entries)
    if not question or numbered is None or len(numbered) <= MIN_ROWS:
        return None
    if form == "single-boxes" and submit is not None and submit["label"] != "Submit":
        return None
    rows = _menu_dialog_rows(numbered, submit, blank_text=form == "single-boxes")
    focused = [index for index, (_, focus) in enumerate(numbered) if focus]
    if submit is not None and submit["marker"] == "\u276f":
        focused.append(len(numbered))
    if rows is None or len(focused) != 1 or boxed != (submit is not None):
        return None
    kind = rows[focused[0]].kind
    typed = kind == "text" or rows[len(numbered) - 1].checked is True
    shown = [words for words, _ in (numbered[:-1] if typed else numbered)]
    wording = [
        title,
        question,
        *(line.removeprefix(MENU_GUTTER) for line in asked),
        *(CHROME_PREFIX.sub("", text) for words in shown for text in (*words, " ".join(words))),
    ]
    if not MENU_FOOTERS[form, kind].fullmatch(keys) or permission_like("\n".join(wording)):
        return None
    return QuestionDialog(
        kind="question",
        question=question,
        rows=tuple(rows),
        focused=focused[0],
        multi_select=submit is not None,
        tabbed=form in {"tabs", "boxes"},
    )


def _menu_form(title: str, body: list[str]) -> str | None:
    if len(body) < QUESTION_TAIL or body[0] or body[-1]:
        return None
    boxed = any(map(MENU_BOXED.match, body))
    if _menu_tabs(title) is not None:
        return "boxes" if boxed else "tabs"
    heading = MENU_TITLE.fullmatch(title)
    if heading is None or MENU_SEVERAL.search(heading["header"]):
        return None
    return "single-boxes" if boxed else "single"


def _menu_tabs(title: str) -> list[str] | None:
    match = MENU_TABS.fullmatch(title)
    tabs = match["tabs"].split(MENU_TAB_GAP) if match else []
    names = [tab.removesuffix(COMMITTED) for tab in tabs]
    fits = all(name and name == name.strip() and not MENU_SEVERAL.search(name) for name in names)
    return tabs if tabs and fits else None


def _menu_question(lines: list[str]) -> tuple[list[str], str]:
    asked = list(takewhile(lambda line: line.startswith(MENU_GUTTER), lines))
    if not asked and lines and MENU_PLAIN_QUESTION.fullmatch(lines[0]):
        asked = lines[:1]
    return asked, " ".join(" ".join(line.removeprefix(MENU_GUTTER) for line in asked).split())


def _menu_below_rule(screen: Screen) -> list[str]:
    lines = [line.rstrip() for line in screen.text.splitlines()]
    below = list(takewhile(lambda line: not RULE.fullmatch(line), reversed(lines)))[::-1]
    return [line for line in below if line] if len(below) < len(lines) else []


def menu_asks(screen: Screen, question: str) -> bool:
    menu = _menu_below_rule(screen)
    return (
        bool(menu)
        and menu[0].strip().startswith(CLAUDE_MENU_TITLES)
        and _menu_question(menu[1:])[1] == question
    )


def review_may_follow(text: str) -> bool:
    menu = _claude_menu(text)
    return menu is not None and (
        menu[0].startswith(CLAUDE_TABS_TITLE)
        or any(CHECKBOX_ROW.match(ROW_PREFIX.sub("", line)) for line in menu)
    )


def menu_unsent(screen: Screen) -> bool:
    found = question_dialog(screen)
    return _claude_menu(screen.text) is not None and (found is None or found.kind == "review")


def _menu_dialog_rows(
    numbered: list[tuple[list[str], bool]],
    submit: re.Match[str] | None,
    *,
    blank_text: bool = False,
) -> list[DialogRow] | None:
    *options, (text, _) = numbered
    if submit is None:
        if any(MENU_CHECKBOX.match(words[0]) for words, _ in options):
            return None
        return [
            *(
                DialogRow(kind="option", label=words[0].removesuffix(COMMITTED).rstrip())
                for words, _ in options
            ),
            DialogRow(kind="text", label=" ".join(text)),
        ]
    last = (
        DialogRow(kind="text", label="", checked=True)
        if blank_text and text == [MENU_BLANK_TICKED]
        else _row(" ".join(text))
    )
    found = [*(_row(words[0]) for words, _ in options), last]
    rows = [row for row in found if row is not None and row.checked is not None]
    if len(rows) != len(numbered):
        return None
    return [
        *rows[:-1],
        rows[-1].model_copy(update={"kind": "text"}),
        DialogRow(kind="submit", label=submit["label"]),
    ]


def _menu_rows(lines: list[str]) -> list[tuple[list[str], bool]] | None:
    rows: list[tuple[list[str], bool]] = []
    for line in lines:
        match = MENU_OPTION.fullmatch(line)
        if match is not None and int(match["number"]) == len(rows) + 1:
            rows.append(([match["label"]], match["marker"] == "\u276f"))
        elif rows and line.startswith(MENU_CONTINUATION):
            rows[-1][0].append(line.strip())
        else:
            return None
    return rows


def _option_column(lines: list[str], lead: int, footer: str) -> list[str] | None:
    if PREVIEW_FOOTER not in footer:
        return None
    headers = list(takewhile(lambda line: line[lead : lead + 1] not in ROW_MARKERS + " ", lines))
    split = lead + PREVIEW_COLUMN
    rows = lines[len(headers) :]
    if any(line[split : split + PREVIEW_GAP].strip() for line in rows):
        return None
    pane = [line[split:].strip() for line in rows if line[split:].strip()]
    if not (
        pane
        and pane[0].startswith("\u250c")
        and any(line.startswith("\u2514") for line in pane)
        and pane[-1].startswith("Notes:")
    ):
        return None
    return [*headers, *(line[:split] for line in rows if line[:split].strip())]


def _body_lines(lines: list[str], lead: int) -> list[BodyLine] | None:
    parsed = []
    for line in lines:
        head, spacer = line[lead : lead + 1], line[lead + 1 : lead + 2]
        if line[:lead].strip():
            return None
        if head not in ROW_MARKERS + " ":
            parsed.append(BodyLine("title", line[lead:].strip()))
        elif spacer.strip():
            return None
        else:
            parsed.append(BodyLine("body", line[lead + 2 :], head == "\u276f"))
    return parsed


def _rows(entries: list[BodyLine]) -> list[tuple[DialogRow, bool]] | None:
    numbered = re.match(r"1\.\s", entries[0].text) is not None
    rows: list[tuple[DialogRow, bool]] = []
    continuations: list[list[str]] = []
    for position, entry in enumerate(entries):
        if entry.text[:1] == " ":
            if entry.text.strip() in SUBMIT_LABELS and position == len(entries) - 1 and rows:
                rows.append((DialogRow(kind="submit", label=entry.text.strip()), entry.focused))
                continuations.append([])
            elif not rows or entry.focused:
                return None
            else:
                continuations[-1].append(entry.text.strip())
            continue
        match = NUMBERED_ROW.fullmatch(entry.text) if numbered else None
        if numbered and (match is None or int(match["number"]) != len(rows) + 1):
            return None
        row = _row(match["rest"] if match else entry.text.strip())
        if row is None:
            return None
        rows.append((row, entry.focused))
        continuations.append([])
    texts = [index for index, (row, _) in enumerate(rows) if row.kind != "submit"]
    if not texts:
        return None
    last = texts[-1]
    wrapped = " ".join([rows[last][0].label, *continuations[last]])
    rows[last] = (
        rows[last][0].model_copy(update={"kind": "text", "label": wrapped}),
        rows[last][1],
    )
    return rows


def _preview_rows(entries: list[BodyLine]) -> list[tuple[DialogRow, bool]] | None:
    labels: list[tuple[list[str], bool]] = []
    for entry in entries:
        if entry.text[:1] == " ":
            if not labels or entry.focused:
                return None
            labels[-1][0].append(entry.text.strip())
            continue
        match = NUMBERED_ROW.fullmatch(entry.text.rstrip())
        if match is None or int(match["number"]) != len(labels) + 1:
            return None
        labels.append(([match["rest"].strip()], entry.focused))
    rows = [
        (DialogRow(kind="option", label=" ".join(words).removesuffix(COMMITTED).rstrip()), focus)
        for words, focus in labels
    ]
    return None if any(not row.label for row, _ in rows) else rows


def _row(text: str) -> DialogRow | None:
    box = CHECKBOX_ROW.fullmatch(text)
    if box is None:
        label = text.removesuffix(COMMITTED).rstrip()
        return DialogRow(kind="option", label=label) if label else None
    mark = box["mark"]
    if mark != " " and mark not in CHECKED_MARKS:
        return None
    return DialogRow(kind="option", label=box["label"].strip(), checked=mark != " ")


def selection_list(lines: list[str], position: int, cursor: dict[str, JsonValue]) -> bool:
    column = len(lines[position]) - len(lines[position].lstrip()[1:].lstrip())

    def option(line: str) -> bool:
        return not line[:column].strip() and re.match(r"\d+\. ", line[column:]) is not None

    above = takewhile(str.strip, reversed(lines[:position]))
    below = takewhile(str.strip, lines[position + 1 :])
    if any(map(option, above)):
        return True
    x, y = cursor.get("x"), cursor.get("y")
    return (
        type(x) is int
        and type(y) is int
        and (y < position or (y == position and x < column))
        and any(map(option, below))
    )


def composer_row(agent: AgentKind, lines: list[str]) -> int | None:
    markers = ("\u203a", "\u00bb") if agent == AgentKind.CODEX else ("\u276f",)
    positions = [i for i, line in enumerate(lines) if line.lstrip().startswith(markers)]
    if not positions:
        return None
    indentation = min(len(lines[i]) - len(lines[i].lstrip()) for i in positions)
    return next(
        i for i in reversed(positions) if len(lines[i]) - len(lines[i].lstrip()) == indentation
    )


def command_menu(screen: Screen) -> CommandMenu | None:
    lines = screen.text.splitlines()
    position = composer_row(AgentKind.CLAUDE, lines)
    if position is None:
        return None
    indentation = len(lines[position]) - len(lines[position].lstrip())
    rules = [i for i, line in enumerate(lines) if RULE.fullmatch(line.strip())]
    top = max((i for i in rules if i < position), default=position)
    bottom = min((i for i in rules if i > position), default=len(lines))
    nearby = [
        *takewhile(str.strip, reversed(lines[:top])),
        *takewhile(str.strip, lines[bottom + 1 :]),
    ]
    rows = [line for line in nearby if len(line) - len(line.lstrip()) > indentation]
    highlighted = [match[1] for line in rows if (match := MENU_HIGHLIGHT.match(line))]
    if not highlighted and not any(map(MENU_ROW.match, rows)):
        detached = _detached_menu(lines, top, indentation)
        highlighted = [match[1] for line in detached if (match := DETACHED_HIGHLIGHT.match(line))]
        if not highlighted and not any(map(MENU_NO_MATCH.match, detached)):
            return None
    return CommandMenu(highlighted=highlighted[0] if len(highlighted) == 1 else None)


def _detached_menu(lines: list[str], top: int, indentation: int) -> list[str]:
    def gap(line: str) -> bool:
        return not line.strip() or len(line) - len(line.lstrip()) <= indentation

    end = top
    while end > 0 and top - end < MENU_GAP_LINES and gap(lines[end - 1]):
        end -= 1
    block = takewhile(str.strip, reversed(lines[:end]))
    return [line for line in block if len(line) - len(line.lstrip()) > indentation]


def command_ready(screen: Screen, prompt: str) -> bool:
    name, *arguments = prompt.split(maxsplit=1)
    menu = command_menu(screen)
    if menu is None:
        return bool(arguments)
    return menu.highlighted == name


def delivered_prompt(agent: AgentKind, prompt: str) -> str:
    command = prompt.lstrip()
    if agent != AgentKind.CODEX or not command.startswith("/"):
        return prompt
    return f"{prompt[: len(prompt) - len(command)]}${command[1:]}"


def submittable(agent: AgentKind, screen: Screen, text: str) -> bool:
    if not composer_matches(agent, screen, text):
        return False
    if agent == AgentKind.CLAUDE and text.startswith("/"):
        return command_ready(screen, text)
    return True


def _pi_editor_value(lines: list[str], editor: PiEditor) -> str:
    return "\n".join(line.rstrip() for line in lines[editor.top + 1 : editor.bottom]).strip()


def composer(agent: AgentKind, screen: Screen) -> str | None:
    lines = screen.text.splitlines()
    if agent == AgentKind.PI:
        editor = _pi_editor(lines)
        return None if editor is None else _pi_editor_value(lines, editor)
    position = composer_row(agent, lines)
    if position is None:
        return None
    first = lines[position].lstrip()[1:].strip()
    prefix_width = len(lines[position]) - len(lines[position].lstrip()) + 2
    placeholder = agent == AgentKind.CLAUDE or first in CODEX_EMPTY_PLACEHOLDERS
    if (
        placeholder
        and screen.cursor.get("x") == prefix_width
        and screen.cursor.get("y") == position
    ):
        return ""
    content = [first]
    cursor_y = screen.cursor.get("y")
    cursor_bounded = False
    visible = lines[position + 1 :]
    if type(cursor_y) is int and position <= cursor_y < len(lines):
        cursor_bounded = True
        visible = lines[position + 1 : cursor_y + 1]
    for line in visible:
        stripped = line.strip()
        if not cursor_bounded and (
            stripped.startswith(("─", "╰", "? for", "ctrl+", "esc "))
            or "context left" in stripped
            or "shortcuts" in stripped
        ):
            break
        content.append(
            line[prefix_width:].rstrip() if line.startswith(" " * prefix_width) else line.rstrip()
        )
    return "\n".join(content).strip()


def _pi_paste_matches(value: str, text: str) -> bool:
    expanded = text.strip().replace("\t", "    ")
    line_count = len(expanded.split("\n"))
    if line_count > PI_PASTE_MAX_LINES:
        match = PI_PASTE_LINES.fullmatch(value)
        return match is not None and int(match[1]) == line_count
    char_count = len(expanded.encode("utf-16-le")) // 2
    if char_count > PI_PASTE_MAX_CHARS:
        match = PI_PASTE_CHARS.fullmatch(value)
        return match is not None and int(match[1]) == char_count
    return False


def composer_matches(agent: AgentKind, screen: Screen, text: str) -> bool:
    pi_editor: PiEditor | None = None
    if agent == AgentKind.PI:
        raw_lines = screen.text.splitlines()
        pi_editor = _pi_editor(raw_lines)
        value: str | None = None if pi_editor is None else _pi_editor_value(raw_lines, pi_editor)
    else:
        value = composer(agent, screen)
    if value is None:
        return False
    if len(text) > CODEX_LARGE_PASTE_THRESHOLD and agent == AgentKind.CODEX:
        return (
            re.fullmatch(rf"\[Pasted Content {len(text)} chars\](?: \+\d+ lines)?", value)
            is not None
        )
    if (
        (agent == AgentKind.PI and _pi_paste_matches(value, text))
        or value == text.strip()
        or value.split() == text.split()
    ):
        return True
    pasted = re.fullmatch(r"\[Pasted text #\d+ \+(\d+) lines\]", value)
    if agent == AgentKind.CLAUDE and pasted is not None:
        return int(pasted[1]) == text.strip().count("\n")
    width = screen.cols - 1 if agent == AgentKind.PI else screen.cols - 3
    if width <= 0:
        return False
    word_wrapped = []
    hard_wrapped = []
    for line in text.strip().split("\n"):
        word_wrapped.extend(
            textwrap.wrap(
                line,
                width=width,
                expand_tabs=False,
                replace_whitespace=False,
                break_on_hyphens=False,
            )
            or [""]
        )
        hard_wrapped.extend(
            [line[start : start + width] for start in range(0, len(line), width)] or [""]
        )
    candidates = ("\n".join(word_wrapped).strip(), "\n".join(hard_wrapped).strip())
    if value in candidates:
        return True
    if pi_editor is not None and pi_editor.scrolled:
        visible = [line.rstrip() for line in value.splitlines()]
        return bool(visible) and any(
            candidate.splitlines()[-len(visible) :] == visible for candidate in candidates
        )
    return False
