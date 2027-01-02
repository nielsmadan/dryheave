import json
import re
from contextlib import suppress
from dataclasses import dataclass

from pydantic import JsonValue

from dryheave.drivers.models import COMMAND_DISPLAY_CHARS, NativeEvent, StalledCall
from dryheave.errors import DryheaveError
from dryheave.logs.base import nonempty_string, string
from dryheave.profile_security import redact_text, relative_paths
from dryheave.serialization import digest, parse_json

STALL_SECONDS = 600.0
OPEN_TOOL_TYPES = frozenset({"tool_use", "function_call", "custom_tool_call", "toolCall"})
CLOSE_TOOL_TYPES = frozenset(
    {"tool_result", "function_call_output", "custom_tool_call_output", "toolResult"}
)
SUBAGENT_WAIT_TOOLS = frozenset({"Agent", "wait", "spawn_agent"})
USER_WAIT_TOOLS = frozenset({"AskUserQuestion", "request_user_input"})
PATH_KEYS = ("file_path", "path", "notebook_path", "file", "filename")
CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]+")
WHITESPACE = re.compile(r"\s+")


def _truncate(text: str, max_chars: int = COMMAND_DISPLAY_CHARS) -> str:
    if len(text) > max_chars:
        return text[: max(0, max_chars - 1)].rstrip() + "\u2026"
    return text


def sanitize_command(
    text: str, *, roots: tuple[str, ...] = (), max_chars: int = COMMAND_DISPLAY_CHARS
) -> str:
    collapsed = WHITESPACE.sub(" ", CONTROL_CHARS.sub(" ", text)).strip()
    return _truncate(relative_paths(redact_text(collapsed), roots), max_chars)


def _command_text(value: JsonValue) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, list) and value and all(isinstance(item, str) for item in value):
        joined = " ".join(item for item in value if isinstance(item, str)).strip()
        return joined or None
    return None


def _parsed_object(raw: JsonValue) -> dict[str, JsonValue]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        with suppress(DryheaveError):
            return parse_json(raw.encode())
    return {}


def command_preview(
    tool_name: str, data: dict[str, JsonValue], *, roots: tuple[str, ...] = ()
) -> str:
    raw = data.get("input")
    if raw is None:
        raw = data.get("arguments")
    parsed = _parsed_object(raw)
    shell = _command_text(parsed.get("command")) or _command_text(parsed.get("cmd"))
    if shell is not None:
        return sanitize_command(shell, roots=roots)
    if tool_name in SUBAGENT_WAIT_TOOLS:
        label = nonempty_string(parsed.get("description")) or nonempty_string(parsed.get("name"))
        if label is not None:
            return sanitize_command(f"{tool_name}: {label}", roots=roots)
    path = next((value for key in PATH_KEYS if (value := nonempty_string(parsed.get(key)))), None)
    if path is not None:
        return sanitize_command(f"{tool_name} {path}", roots=roots)
    if isinstance(raw, str) and raw.strip():
        return sanitize_command(raw, roots=roots)
    if parsed:
        return sanitize_command(json.dumps(parsed, ensure_ascii=False), roots=roots)
    return sanitize_command(tool_name, roots=roots)


def format_duration(seconds: float) -> str:
    minutes, secs = divmod(max(0, round(seconds)), 60)
    return f"{minutes}m {secs:02d}s" if minutes else f"{secs}s"


def format_actor(call: StalledCall) -> str:
    if call.agent_kind == "main":
        return "main agent"
    details = ", ".join(part for part in (call.agent_type, call.thread_id) if part)
    if call.agent_name is not None:
        return f"subagent {call.agent_name} ({details})"
    if call.agent_type is not None:
        return f"subagent {call.agent_type} ({call.thread_id})"
    return f"subagent {call.thread_id}"


def format_command(call: StalledCall) -> str:
    if call.command == call.tool_name or call.command.startswith(
        (call.tool_name + " ", call.tool_name + ":")
    ):
        return call.command
    return f"{call.tool_name}: {call.command}"


def format_stall_message(call: StalledCall, *, idle_seconds: float | None = None) -> str:
    elapsed = format_duration(
        call.reported_after_seconds
        if call.reported_after_seconds is not None
        else call.duration_seconds
    )
    idle_text = ""
    if idle_seconds is not None:
        idle_text = f" (no new events in thread for {format_duration(idle_seconds)})"
    return (
        f"still running after {elapsed}{idle_text}: "
        f"{format_actor(call)} running {format_command(call)}"
    )


@dataclass
class _OpenCall:
    tool_call_id: str
    tool_name: str
    command: str
    thread_id: str
    turn_id: str | None
    opened_at: float
    wait_targets: tuple[str, ...] = ()
    reported_after_seconds: float | None = None
    reported_command: str | None = None
    background_task_id: str | None = None
    agent_prompt_hash: str | None = None
    agent_name: str | None = None
    agent_type: str | None = None


@dataclass
class _FinishedCall:
    tool_call_id: str
    tool_name: str
    command: str
    thread_id: str
    reported_after_seconds: float
    duration_seconds: float


class StallTracker:
    def __init__(
        self,
        *,
        stall_seconds: float = STALL_SECONDS,
        roots: tuple[str, ...] = (),
    ) -> None:
        self.stall_seconds = stall_seconds
        self.roots = roots
        self.root_session_id: str | None = None
        self.graph: dict[str, str | None] = {}
        self.labels: dict[str, tuple[str | None, str | None]] = {}
        self.last_event_at: dict[str, float] = {}
        self.finished_threads: set[str] = set()
        self._open: dict[tuple[str, str], _OpenCall] = {}
        self._finished: dict[tuple[str, str], _FinishedCall] = {}
        self._moved_calls: dict[str, tuple[str, str]] = {}
        self._unmatched_prompts: dict[str, str] = {}
        self._ambiguous_threads: set[str] = set()
        self._turn_completed_threads: set[str] = set()
        self._paused_at: float | None = None

    def set_root_session(self, root_session_id: str | None) -> None:
        if root_session_id is not None:
            self.root_session_id = root_session_id

    def pause(self, now: float) -> None:
        if self._paused_at is None:
            self._paused_at = now

    def resume(self, now: float) -> None:
        if self._paused_at is None:
            return
        paused = max(0.0, now - self._paused_at)
        self._paused_at = None
        if paused <= 0.0:
            return
        for thread_id in self.last_event_at:
            self.last_event_at[thread_id] += paused
        for call in self._open.values():
            call.opened_at += paused

    def _effective_now(self, now: float) -> float:
        return self._paused_at if self._paused_at is not None else now

    def record(self, event: NativeEvent, now: float) -> None:
        stamp = self._effective_now(now)
        thread_id = event.thread_id or event.session_id
        if thread_id is not None and event.session_id is not None:
            if event.kind == "metadata" and event.parent_session_id is not None:
                self.graph[thread_id] = event.parent_session_id
            elif thread_id != event.session_id:
                self.graph.setdefault(thread_id, event.session_id)
            else:
                self.graph.setdefault(thread_id, None)
        if event.kind == "metadata" and thread_id is not None:
            raw_name = nonempty_string(event.data.get("agent_name"))
            raw_type = nonempty_string(event.data.get("agent_type"))
            name = (
                sanitize_command(raw_name, roots=self.roots) or None
                if raw_name is not None
                else None
            )
            agent_type = (
                sanitize_command(raw_type, roots=self.roots) or None
                if raw_type is not None
                else None
            )
            if name is not None or agent_type is not None:
                prev_name, prev_type = self.labels.get(thread_id, (None, None))
                self.labels[thread_id] = (prev_name or name, prev_type or agent_type)
                self._unmatched_prompts.pop(thread_id, None)
            self._record_background_metadata(thread_id, event, stamp)
            prompt_hash = nonempty_string(event.data.get("agent_prompt_sha256"))
            if (
                prompt_hash is not None
                and thread_id not in self.labels
                and thread_id not in self._ambiguous_threads
            ):
                self._unmatched_prompts.setdefault(thread_id, prompt_hash)
                matches = self._matching_agent_calls(thread_id, prompt_hash)
                if len(matches) > 1:
                    self._ambiguous_threads.add(thread_id)
                    self._unmatched_prompts.pop(thread_id, None)
        if thread_id is None:
            return
        self.last_event_at[thread_id] = max(self.last_event_at.get(thread_id, stamp), stamp)
        if event.kind == "tool":
            self.finished_threads.discard(thread_id)
            self._turn_completed_threads.discard(thread_id)
            self._record_tool(thread_id, event, stamp)
        elif event.kind == "aborted" or (event.kind == "completed" and event.turn_id is not None):
            self._close_turn(thread_id, event.turn_id, stamp)
            if any(call.thread_id == thread_id for call in self._open.values()):
                self._turn_completed_threads.add(thread_id)
            else:
                self._turn_completed_threads.discard(thread_id)
                self.finished_threads.add(thread_id)
        elif event.kind in {"started", "accepted", "assistant"}:
            self.finished_threads.discard(thread_id)
            self._turn_completed_threads.discard(thread_id)

    def _record_background_metadata(self, thread_id: str, event: NativeEvent, stamp: float) -> None:
        task_id = nonempty_string(event.data.get("background_task_id"))
        state = event.data.get("background_task_state")
        if task_id is None:
            return
        if state == "started":
            raw_uses = event.data.get("tool_use_ids")
            if isinstance(raw_uses, list):
                for item in raw_uses:
                    use_id = nonempty_string(item)
                    if use_id is None:
                        continue
                    key = (thread_id, use_id)
                    call = self._open.get(key)
                    if call is not None:
                        call.background_task_id = task_id
                        self._moved_calls[task_id] = key
        elif state == "finished":
            moved_key = self._moved_calls.pop(task_id, None)
            if moved_key is not None:
                self._close_call(moved_key, stamp)
                owner_thread = moved_key[0]
                if owner_thread in self._turn_completed_threads and not any(
                    call.thread_id == owner_thread for call in self._open.values()
                ):
                    self._turn_completed_threads.discard(owner_thread)
                    self.finished_threads.add(owner_thread)

    def _agent_call_details(
        self, tool_name: str, data: dict[str, JsonValue]
    ) -> tuple[str | None, str | None, str | None]:
        if tool_name != "Agent":
            return None, None, None
        raw = data.get("input")
        if raw is None:
            raw = data.get("arguments")
        parsed = _parsed_object(raw)
        if nonempty_string(parsed.get("resume")) is not None:
            return None, None, None
        prompt = string(parsed.get("prompt"))
        prompt_hash = digest(prompt.encode()) if prompt else None
        raw_name = nonempty_string(parsed.get("name")) or nonempty_string(parsed.get("description"))
        raw_type = nonempty_string(parsed.get("subagent_type"))
        name = (
            sanitize_command(raw_name, roots=self.roots) or None if raw_name is not None else None
        )
        agent_type = (
            sanitize_command(raw_type, roots=self.roots) or None if raw_type is not None else None
        )
        return prompt_hash, name, agent_type

    def _matching_agent_calls(self, thread_id: str, prompt_hash: str) -> list[_OpenCall]:
        parent = self.graph.get(thread_id)
        if parent is None:
            return []
        return [
            call
            for call in self._open.values()
            if call.thread_id == parent
            and call.tool_name == "Agent"
            and call.agent_prompt_hash == prompt_hash
        ]

    def _resolve_pending_prompts(self) -> None:
        for thread_id, prompt_hash in list(self._unmatched_prompts.items()):
            if thread_id in self.labels or thread_id in self._ambiguous_threads:
                self._unmatched_prompts.pop(thread_id, None)
                continue
            matches = self._matching_agent_calls(thread_id, prompt_hash)
            if len(matches) == 1:
                call = matches[0]
                if call.agent_name is not None or call.agent_type is not None:
                    self.labels[thread_id] = (call.agent_name, call.agent_type)
                self._unmatched_prompts.pop(thread_id, None)
            elif len(matches) > 1:
                self._ambiguous_threads.add(thread_id)
                self._unmatched_prompts.pop(thread_id, None)

    def _wait_targets(self, tool_name: str, data: dict[str, JsonValue]) -> tuple[str, ...]:
        if tool_name not in SUBAGENT_WAIT_TOOLS:
            return ()
        raw = data.get("input")
        if raw is None:
            raw = data.get("arguments")
        ids = _parsed_object(raw).get("ids")
        if not isinstance(ids, list):
            return ()
        return tuple(item for item in ids if isinstance(item, str) and item.strip())

    def _record_tool(self, thread_id: str, event: NativeEvent, stamp: float) -> None:
        data = event.data
        kind = string(data.get("type"))
        if kind in OPEN_TOOL_TYPES:
            call_id = nonempty_string(
                data.get("id") if kind in {"tool_use", "toolCall"} else data.get("call_id")
            )
            if call_id is None:
                return
            tool_name = nonempty_string(data.get("name")) or kind
            if tool_name in USER_WAIT_TOOLS:
                return
            key = (thread_id, call_id)
            if key in self._open:
                return
            prompt_hash, agent_name, agent_type = self._agent_call_details(tool_name, data)
            self._open[key] = _OpenCall(
                tool_call_id=call_id,
                tool_name=tool_name,
                command=command_preview(tool_name, data, roots=self.roots),
                thread_id=thread_id,
                turn_id=event.turn_id,
                opened_at=stamp,
                wait_targets=self._wait_targets(tool_name, data),
                agent_prompt_hash=prompt_hash,
                agent_name=agent_name,
                agent_type=agent_type,
            )
            if tool_name == "Agent" and prompt_hash is not None:
                for waiting_thread, waiting_hash in list(self._unmatched_prompts.items()):
                    if (
                        waiting_hash == prompt_hash
                        and len(self._matching_agent_calls(waiting_thread, waiting_hash)) > 1
                    ):
                        self._ambiguous_threads.add(waiting_thread)
                        self._unmatched_prompts.pop(waiting_thread, None)
            return
        if kind in CLOSE_TOOL_TYPES:
            if kind == "tool_result":
                raw_id = data.get("tool_use_id")
            elif kind == "toolResult":
                raw_id = data.get("toolCallId")
            else:
                raw_id = data.get("call_id")
            call_id = nonempty_string(raw_id)
            if call_id is None:
                return
            key = (thread_id, call_id)
            open_call = self._open.get(key)
            if open_call is not None and open_call.background_task_id is not None:
                return
            self._close_call(key, stamp)

    def _close_turn(self, thread_id: str, turn_id: str | None, stamp: float) -> None:
        keys = [
            key
            for key, call in self._open.items()
            if call.thread_id == thread_id
            and call.background_task_id is None
            and (turn_id is None or call.turn_id == turn_id)
        ]
        for key in keys:
            self._close_call(key, stamp)

    def _close_call(self, key: tuple[str, str], stamp: float) -> None:
        call = self._open.pop(key, None)
        if call is None or call.reported_after_seconds is None:
            return
        self._finished[key] = _FinishedCall(
            tool_call_id=call.tool_call_id,
            tool_name=call.tool_name,
            command=call.reported_command or call.command,
            thread_id=call.thread_id,
            reported_after_seconds=call.reported_after_seconds,
            duration_seconds=max(0.0, stamp - call.opened_at),
        )

    def _descendants(self, thread_id: str) -> set[str]:
        found: set[str] = set()
        frontier = {thread_id}
        while frontier:
            children = {
                child
                for child, parent in self.graph.items()
                if parent in frontier and child not in found and child != thread_id
            }
            if not children:
                break
            found.update(children)
            frontier = children
        return found

    def _wait_command(self, call: _OpenCall, now: float) -> str | None:
        if call.tool_name not in SUBAGENT_WAIT_TOOLS:
            return call.command
        scoped = (
            set(call.wait_targets)
            if call.wait_targets
            else {
                child
                for child in self._descendants(call.thread_id)
                if (last := self.last_event_at.get(child)) is not None and last >= call.opened_at
            }
        )
        descendants = scoped - self.finished_threads
        if not descendants:
            return call.command
        open_threads = {item.thread_id for item in self._open.values()}
        if descendants & open_threads:
            return None
        if any(
            now - self.last_event_at.get(child, call.opened_at) < self.stall_seconds
            for child in descendants
        ):
            return None
        names = []
        for child in sorted(descendants):
            name, agent_type = self.labels.get(child, (None, None))
            label = name or agent_type or sanitize_command(child, roots=self.roots)
            if label not in call.command:
                names.append(label)
        if not names:
            return call.command
        suffix = f" (subagent {', '.join(names)})"
        if len(suffix) >= COMMAND_DISPLAY_CHARS:
            return _truncate(suffix.lstrip())
        return _truncate(call.command, COMMAND_DISPLAY_CHARS - len(suffix)) + suffix

    def check(self, now: float) -> tuple[tuple[StalledCall, float], ...]:
        if self._paused_at is not None:
            return ()
        self._resolve_pending_prompts()
        reported: list[tuple[StalledCall, float]] = []
        for call in self._open.values():
            if call.reported_after_seconds is not None:
                continue
            elapsed = max(0.0, now - call.opened_at)
            idle = max(0.0, now - self.last_event_at.get(call.thread_id, call.opened_at))
            if elapsed < self.stall_seconds or idle < self.stall_seconds:
                continue
            command = self._wait_command(call, now)
            if command is None:
                continue
            call.reported_after_seconds = elapsed
            call.reported_command = command
            reported.append(
                (self._to_model(call, command=command, duration=elapsed, at_timeout=False), idle)
            )
        return tuple(reported)

    def snapshot(self, now: float, *, at_timeout: bool = False) -> tuple[StalledCall, ...]:
        self._resolve_pending_prompts()
        stamp = self._effective_now(now)
        items: list[tuple[float, str, str, StalledCall]] = []
        for finished in self._finished.values():
            items.append(
                (
                    finished.reported_after_seconds,
                    finished.thread_id,
                    finished.tool_call_id,
                    self._finished_model(finished),
                )
            )
        for call in self._open.values():
            elapsed = max(0.0, stamp - call.opened_at)
            if call.reported_after_seconds is None:
                if not at_timeout:
                    continue
                command = self._wait_command(call, stamp)
                if command is None:
                    continue
            else:
                command = call.reported_command or call.command
            items.append(
                (
                    call.reported_after_seconds
                    if call.reported_after_seconds is not None
                    else elapsed,
                    call.thread_id,
                    call.tool_call_id,
                    self._to_model(call, command=command, duration=elapsed, at_timeout=at_timeout),
                )
            )
        items.sort(key=lambda item: (item[0], item[1], item[2]))
        return tuple(item[3] for item in items)

    def _actor_fields(self, thread_id: str) -> tuple[str, str | None, str | None, str | None]:
        is_main = self.root_session_id is not None and thread_id == self.root_session_id
        if is_main:
            return "main", None, None, None
        if (
            self.root_session_id is None
            and self.graph.get(thread_id) is None
            and thread_id not in self.labels
        ):
            return "main", None, None, None
        name, agent_type = self.labels.get(thread_id, (None, None))
        return "subagent", self.graph.get(thread_id), name, agent_type

    def _to_model(
        self, call: _OpenCall, *, command: str, duration: float, at_timeout: bool
    ) -> StalledCall:
        kind, parent_id, name, agent_type = self._actor_fields(call.thread_id)
        return StalledCall(
            tool_call_id=call.tool_call_id,
            tool_name=call.tool_name,
            command=command,
            thread_id=call.thread_id,
            parent_thread_id=parent_id,
            agent_kind="main" if kind == "main" else "subagent",
            agent_name=name,
            agent_type=agent_type,
            status="open",
            reported_after_seconds=call.reported_after_seconds,
            duration_seconds=duration,
            at_timeout=at_timeout,
        )

    def _finished_model(self, call: _FinishedCall) -> StalledCall:
        kind, parent_id, name, agent_type = self._actor_fields(call.thread_id)
        return StalledCall(
            tool_call_id=call.tool_call_id,
            tool_name=call.tool_name,
            command=call.command,
            thread_id=call.thread_id,
            parent_thread_id=parent_id,
            agent_kind="main" if kind == "main" else "subagent",
            agent_name=name,
            agent_type=agent_type,
            status="finished",
            reported_after_seconds=call.reported_after_seconds,
            duration_seconds=call.duration_seconds,
            at_timeout=False,
        )
