"""Deterministic fake model for tests and offline demos (no API key/network)."""

from __future__ import annotations

import copy
import itertools
from typing import Any

from smolagents.models import (
    ChatMessage,
    ChatMessageToolCall,
    ChatMessageToolCallFunction,
    MessageRole,
    Model,
)


class FakeModelExhausted(Exception):
    """Raised when a scripted FakeModel has no more actions."""


_CALL_IDS = itertools.count(1)


def _flatten_message(message: Any) -> str:
    content = getattr(message, "content", None)
    if isinstance(content, list):
        pieces = []
        for part in content:
            if isinstance(part, dict):
                pieces.append(str(part.get("text", part)))
            else:
                pieces.append(str(part))
        text = " ".join(pieces)
    else:
        text = str(content or "")
    tool_calls = getattr(message, "tool_calls", None)
    if tool_calls:
        text += "\n" + str(tool_calls)
    role = getattr(message, "role", "")
    return f"{getattr(role, 'value', role)}: {text}"


class FakeModel(Model):
    """Plays back a list of tool calls / exceptions.

    Each script item is one of:
      {"name": "read_file", "arguments": {...}, "id": optional, "thought": optional}
      Exception instance (raised instead of generating)
    """

    def __init__(self, script: list[Any], *, repeat_last: bool = False, model_id: str = "fake-model"):
        super().__init__(model_id=model_id)
        self.script = list(script)
        self.repeat_last = repeat_last
        self._index = 0
        self.calls: list[dict[str, Any]] = []
        self.seen_texts: list[str] = []

    def generate(
        self,
        messages: list[ChatMessage],
        stop_sequences: list[str] | None = None,
        response_format: dict[str, str] | None = None,
        tools_to_call_from: list[Any] | None = None,
        **kwargs: Any,
    ) -> ChatMessage:
        self.seen_texts.append("\n".join(_flatten_message(m) for m in messages))
        if self._index >= len(self.script):
            if self.repeat_last and self.script:
                item = self.script[-1]
            else:
                raise FakeModelExhausted("scripted model has no more actions")
        else:
            item = self.script[self._index]
            self._index += 1
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            item = item(self)
        name = item["name"]
        arguments = copy.deepcopy(item.get("arguments", {}))
        call_id = item.get("id") or f"fake_call_{next(_CALL_IDS):04d}"
        self.calls.append({"id": call_id, "name": name, "arguments": copy.deepcopy(arguments)})
        return ChatMessage(
            role=MessageRole.ASSISTANT,
            content=item.get("thought", ""),
            tool_calls=[
                ChatMessageToolCall(
                    function=ChatMessageToolCallFunction(name=name, arguments=arguments),
                    id=call_id,
                    type="function",
                )
            ],
        )
