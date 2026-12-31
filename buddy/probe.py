"""The connection check: small real requests that show what the model API supports."""

from __future__ import annotations

import base64
import secrets
import struct
import threading
import zlib
from dataclasses import dataclass, replace
from typing import Any, Callable

from .audit import AuditLog
from .config import Config
from .llm import LLMCancelled, LLMClient, ReplyInfo
from .types import LLMError, LLMReply

OK, FAILED, UNKNOWN = "ok", "failed", "unknown"
_TIMEOUT_SECONDS = 120
_OUTPUT_TOKENS = 2048
_WRONG_EFFORT = "buddy-invalid-value"


@dataclass
class ProbeItem:
    name: str
    status: str  # "ok" | "failed" | "unknown"
    detail: str  # plain words
    change: str = ""  # suggested config change such as api.stream = false, or empty


class _Probe:
    def __init__(self, config: Config, audit: AuditLog, cancel: threading.Event) -> None:
        self._config = config
        self._audit = audit
        self._cancel = cancel
        self._usage: bool | None = None
        self._places: dict[str, str] = {}  # effort location -> status

    def ask(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None,
            **api: Any) -> tuple[LLMReply, ReplyInfo]:
        # Effort is left out unless a check is about it, so that one bad setting fails one check.
        base = self._config.api
        settings = {"effort_location": "none", "stream": False, "tool_mode": "native",
                    "timeout_seconds": min(base.timeout_seconds, _TIMEOUT_SECONDS),
                    "max_retries": min(base.max_retries, 1),
                    "max_output_tokens": min(base.max_output_tokens, _OUTPUT_TOKENS), **api}
        client = LLMClient(replace(self._config, api=replace(base, **settings)), self._audit)
        return client.complete_with_info(messages, tools or [], self._cancel, None)

    def plain(self) -> ProbeItem:
        name = "Plain reply"
        try:
            reply, info = self.ask(_user("Reply with the single word: ready"))
        except LLMCancelled:
            raise
        except LLMError as exc:
            return ProbeItem(name, FAILED, exc.message)
        self._usage = info.usage_reported
        if not reply.text.strip():
            return ProbeItem(name, FAILED, "The server answered, but the reply had no text "
                                           f"(finish reason: {reply.finish_reason or 'none'}).")
        return ProbeItem(name, OK, "The model answered a simple question.")

    def _tool_round_trip(self, mode: str) -> str | None:
        """None when a call and its result both worked, otherwise what went wrong."""
        word = "buddy" + secrets.token_hex(3)
        tool = {"type": "function", "function": {
            "name": "get_test_word", "description": "Returns the test word.",
            "parameters": {"type": "object", "properties": {}, "required": []}}}
        messages = _user("Call the tool get_test_word. Then reply with the word that it returned.")
        reply, _ = self.ask(messages, [tool], tool_mode=mode)
        if not reply.tool_calls:
            return "The model answered without calling the tool that it was asked to call."
        messages.append({"role": "assistant", "content": reply.text, "tool_calls": [
            {"id": call.provider_id, "type": "function",
             "function": {"name": call.name, "arguments": call.arguments}} for call in reply.tool_calls]})
        messages += [{"role": "tool", "tool_call_id": call.provider_id, "content": word} for call in reply.tool_calls]
        reply, _ = self.ask(messages, [tool], tool_mode=mode)
        return None if word in reply.text else "The model called the tool, but its answer did not use the result."

    def tools(self) -> ProbeItem:
        name = "Tool calling"
        in_text_mode = self._config.api.tool_mode == "text"
        try:
            problem = self._tool_round_trip("native")
        except LLMCancelled:
            raise
        except LLMError as exc:
            if _status(exc) == UNKNOWN:
                return ProbeItem(name, UNKNOWN, exc.message)
            problem = exc.message
        if problem is None:
            return ProbeItem(name, OK, "The model called a tool and used its result.",
                             'api.tool_mode = "native"' if in_text_mode else "")
        try:
            text_problem = self._tool_round_trip("text")
        except LLMCancelled:
            raise
        except LLMError as exc:
            text_problem = exc.message
        if text_problem is None:
            return ProbeItem(name, FAILED, f"{problem} Tool calls written as text do work.",
                             "" if in_text_mode else 'api.tool_mode = "text"')
        return ProbeItem(name, FAILED, f"{problem} Tool calls written as text did not work either: {text_problem}")

    def streaming(self) -> ProbeItem:
        name, used = "Streaming", self._config.api.stream
        off = "api.stream = false" if used else ""
        try:
            reply, info = self.ask(_user("Reply with the single word: ready"), stream=True)
        except LLMCancelled:
            raise
        except LLMError as exc:
            status = _status(exc)
            return ProbeItem(name, status, exc.message, off if status == FAILED else "")
        if not info.streamed:
            return ProbeItem(name, FAILED, "The server ignored the request to stream and sent one whole reply.", off)
        if not reply.text.strip():
            return ProbeItem(name, FAILED, "The stream arrived, but it had no text in it.", off)
        return ProbeItem(name, OK, "The reply arrived in pieces.")

    def effort(self, place: str) -> ProbeItem:
        name = f"Effort in {place}" if place == "chat_template_kwargs" else "Effort at top level"
        item = self._effort_item(name, place)
        self._places[place] = item.status
        return item

    def _effort_item(self, name: str, place: str) -> ProbeItem:
        question = _user("Reply with the single word: ready")
        effort = self._config.api.reasoning_effort
        try:
            self.ask(question, effort_location=place)
        except LLMCancelled:
            raise
        except LLMError as exc:
            return ProbeItem(name, _status(exc), exc.message)
        # Servers often ignore fields they do not know. A wrong value shows whether this one is read.
        try:
            self.ask(question, effort_location=place, reasoning_effort=_WRONG_EFFORT)
        except LLMCancelled:
            raise
        except LLMError as exc:
            if _status(exc) == FAILED:
                return ProbeItem(name, OK, f"The server accepts {effort!r} here and refuses a wrong value, "
                                           "so it reads the setting.")
            return ProbeItem(name, UNKNOWN, f"The server accepted {effort!r}, but the second request failed: "
                                            f"{exc.message}")
        return ProbeItem(name, UNKNOWN, f"The server accepted {effort!r}, but it also accepted a wrong value. "
                                        "It probably ignores the setting here.")

    def images(self) -> ProbeItem:
        name, used = "Image input", self._config.api.images
        off = "api.images = false" if used else ""
        url = "data:image/png;base64," + base64.b64encode(_red_png()).decode()
        messages = [{"role": "user", "content": [
            {"type": "text", "text": "Which colour fills this picture? Reply with one English word."},
            {"type": "image_url", "image_url": {"url": url}}]}]
        try:
            reply, _ = self.ask(messages, images=True)
        except LLMCancelled:
            raise
        except LLMError as exc:
            status = _status(exc)
            return ProbeItem(name, status, exc.message, off if status == FAILED else "")
        if "red" in reply.text.lower():
            return ProbeItem(name, OK, "The model saw a test picture and named its colour.",
                             "" if used else "api.images = true")
        return ProbeItem(name, FAILED, "The server accepted a picture, but the model did not name its colour. "
                                       "It probably cannot see pictures.", off)

    def usage(self) -> ProbeItem:
        name = "Usage numbers"
        if self._usage is None:
            return ProbeItem(name, UNKNOWN, "There was no plain reply to look at.")
        if self._usage:
            return ProbeItem(name, OK, "The server reports how many tokens a request used.")
        return ProbeItem(name, FAILED, "The server does not report token use. Buddy estimates it instead, "
                                       "so the token limit is only approximate.")

    def suggest_effort_location(self, items: list[ProbeItem]) -> None:
        current = self._config.api.effort_location
        better = [place for place, status in self._places.items() if status == OK]
        if current == "none" or self._places.get(current) == OK:
            return
        change = ""
        if better:
            change = f'api.effort_location = "{better[0]}"'
        elif self._places.get(current) == FAILED:
            change = 'api.effort_location = "none"'
        for item in items:
            if item.name == ("Effort at top level" if current == "top_level" else f"Effort in {current}"):
                item.change = change


def run_probe(config: Config, audit: AuditLog, cancel: threading.Event,
              on_item: Callable[[ProbeItem], None] | None = None) -> list[ProbeItem]:
    """Run every check in turn. A failed check never stops the others.

    ``on_item`` gets each result as soon as it is there. The returned list is
    final: the effort items may gain a suggested change at the end.
    """
    probe = _Probe(config, audit, cancel)
    checks: list[tuple[str, Callable[[], ProbeItem]]] = [
        ("Plain reply", probe.plain),
        ("Tool calling", probe.tools),
        ("Streaming", probe.streaming),
        ("Effort in chat_template_kwargs", lambda: probe.effort("chat_template_kwargs")),
        ("Effort at top level", lambda: probe.effort("top_level")),
        ("Image input", probe.images),
        ("Usage numbers", probe.usage),
    ]
    items = []
    for name, check in checks:
        if cancel.is_set():
            item = ProbeItem(name, UNKNOWN, "Stopped before this check ran.")
        else:
            try:
                item = check()
            except LLMCancelled:
                item = ProbeItem(name, UNKNOWN, "Stopped during this check.")
            except Exception as exc:
                item = ProbeItem(name, UNKNOWN, audit.redact(f"The check itself failed: {type(exc).__name__}: {exc}"))
        items.append(item)
        if on_item is not None:
            on_item(item)
    probe.suggest_effort_location(items)
    audit.write("system", None, event="probe", items=items)
    return items


def _user(text: str) -> list[dict[str, Any]]:
    return [{"role": "user", "content": text}]


def _status(error: LLMError) -> str:
    """A refusal of this request is a failure. A problem with the connection or the key says nothing about it."""
    if error.status is None or error.status in (401, 408, 429) or error.status >= 500:
        return UNKNOWN
    return FAILED


def _red_png(side: int = 64) -> bytes:
    def part(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = (b"\x00" + b"\xff\x00\x00" * side) * side
    return (b"\x89PNG\r\n\x1a\n" + part(b"IHDR", struct.pack(">IIBBBBB", side, side, 8, 2, 0, 0, 0))
            + part(b"IDAT", zlib.compress(rows)) + part(b"IEND", b""))
