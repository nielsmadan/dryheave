from pydantic import JsonValue

from dryheave.drivers.models import NativeEvent
from dryheave.errors import InputError
from dryheave.logs.base import mapping, string
from dryheave.logs.pi import content_blocks, content_texts

TERMINAL_ABORT_REASONS = frozenset({"aborted", "length"})


class PiAdapter:
    def __init__(self) -> None:
        self.session_id: str | None = None
        self.parent_session_id: str | None = None
        self.turn_id: str | None = None

    def feed(self, record: dict[str, JsonValue]) -> tuple[NativeEvent, ...]:
        source = string(record.get("type"))
        if source == "session":
            return self._session(record)
        if source == "model_change":
            data: dict[str, JsonValue] = {}
            if (provider := string(record.get("provider"))) is not None:
                data["provider"] = provider
            if (model := string(record.get("modelId"))) is not None:
                data["model"] = model
            return (self._event("metadata", record, data=data),) if data else ()
        if source == "thinking_level_change":
            effort = string(record.get("thinkingLevel"))
            return (self._event("metadata", record, data={"effort": effort}),) if effort else ()
        if source == "message":
            return self._message(record)
        if source in {"usage", "compaction", "branch_summary"}:
            return self._usage_entry(record)
        return ()

    def _session(self, record: dict[str, JsonValue]) -> tuple[NativeEvent, ...]:
        incoming = string(record.get("id"))
        if self.session_id is not None and incoming != self.session_id:
            raise InputError("Native log changed its session identity.")
        self.session_id = incoming
        self.parent_session_id = string(record.get("parentSession"))
        data: dict[str, JsonValue] = {}
        if (cwd := string(record.get("cwd"))) is not None:
            data["cwd"] = cwd
        version = record.get("version")
        if version is not None:
            data["session_version"] = str(version) if type(version) is int else string(version)
        return (self._event("metadata", record, data=data),)

    def _usage_event(
        self,
        record: dict[str, JsonValue],
        raw: dict[str, JsonValue],
        response_id: str | None,
    ) -> NativeEvent:
        return self._event(
            "usage",
            record,
            data={
                "accounting": "response" if response_id else "unknown",
                "usage": raw,
                "response_id": response_id,
            },
        )

    def _usage_entry(self, record: dict[str, JsonValue]) -> tuple[NativeEvent, ...]:
        raw = mapping(record.get("usage"))
        if not raw:
            return ()
        return (self._usage_event(record, raw, string(record.get("id"))),)

    def _message(self, record: dict[str, JsonValue]) -> tuple[NativeEvent, ...]:
        message = mapping(record.get("message"))
        role = string(message.get("role"))
        if role == "user":
            text = content_texts(message.get("content"))
            if not text:
                return ()
            self.turn_id = string(record.get("id")) or self.turn_id
            return (
                self._event("accepted", record, text=text),
                self._event("started", record, text=text),
            )
        if role == "assistant":
            return self._assistant(record, message)
        if role == "toolResult":
            events = [
                self._event(
                    "tool",
                    record,
                    text=content_texts(message.get("content")),
                    data={
                        "type": "toolResult",
                        "toolCallId": message.get("toolCallId"),
                        "toolName": message.get("toolName"),
                        "isError": message.get("isError"),
                    },
                )
            ]
            raw_usage = mapping(message.get("usage"))
            if raw_usage:
                response_id = string(message.get("responseId")) or string(record.get("id"))
                events.append(self._usage_event(record, raw_usage, response_id))
            return tuple(events)
        if role == "bashExecution":
            return (
                self._event(
                    "tool",
                    record,
                    data={
                        "type": "toolCall",
                        "initiator": "user",
                        "name": "bash",
                        "arguments": {"command": message.get("command")},
                    },
                ),
                self._event(
                    "tool",
                    record,
                    text=string(message.get("output")) or "",
                    data={
                        "type": "toolResult",
                        "exitCode": message.get("exitCode"),
                        "cancelled": message.get("cancelled"),
                    },
                ),
            )
        return ()

    def _assistant(
        self, record: dict[str, JsonValue], message: dict[str, JsonValue]
    ) -> tuple[NativeEvent, ...]:
        events: list[NativeEvent] = []
        meta: dict[str, JsonValue] = {}
        if (provider := string(message.get("provider"))) is not None:
            meta["provider"] = provider
        if (
            model := string(message.get("responseModel")) or string(message.get("model"))
        ) is not None:
            meta["model"] = model
        if (effort := string(message.get("thinkingLevel"))) is not None:
            meta["effort"] = effort
        if meta:
            events.append(self._event("metadata", record, data=meta))
        raw_usage = mapping(message.get("usage"))
        if raw_usage:
            response_id = string(message.get("responseId")) or string(record.get("id"))
            events.append(self._usage_event(record, raw_usage, response_id))
        texts: list[str] = []
        for block in content_blocks(message.get("content")):
            kind = block.get("type")
            if kind == "text":
                text = string(block.get("text")) or ""
                texts.append(text)
                events.append(self._event("assistant", record, text=text))
            elif kind == "toolCall":
                events.append(
                    self._event(
                        "tool",
                        record,
                        data={
                            "type": "toolCall",
                            "id": block.get("id"),
                            "name": block.get("name"),
                            "arguments": block.get("arguments"),
                        },
                    )
                )
        stop = string(message.get("stopReason"))
        error_message = string(message.get("errorMessage"))
        if stop == "stop":
            events.append(self._event("completed", record, text="\n".join(texts)))
            self.turn_id = None
        elif stop in TERMINAL_ABORT_REASONS:
            events.append(
                self._event(
                    "aborted",
                    record,
                    text=error_message or "",
                    data={"stop_reason": stop, "error_message": error_message},
                )
            )
            self.turn_id = None
        elif stop == "error":
            events.append(
                self._event(
                    "metadata",
                    record,
                    text=error_message or "",
                    data={
                        "turn_error": True,
                        "stop_reason": "error",
                        "error_message": error_message,
                    },
                )
            )
        return tuple(events)

    def _event(self, kind: str, record: dict[str, JsonValue], **fields: object) -> NativeEvent:
        return NativeEvent.model_validate(
            {
                "kind": kind,
                "session_id": self.session_id,
                "parent_session_id": self.parent_session_id,
                "thread_id": self.session_id,
                "turn_id": self.turn_id,
                "native_id": string(record.get("id")),
                "parent_id": string(record.get("parentId")),
                **fields,
            }
        )
