"""Client for an OpenAI-compatible chat API, on the standard library only."""

from __future__ import annotations

import email.utils
import hashlib
import http.client
import json
import random
import re
import secrets
import select
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlsplit

from . import __version__
from .audit import AuditLog
from .config import EFFORT_HELP, Api, Config, ConfigError, is_loopback
from .types import LLMError, LLMReply, ToolCallRequest

_POLL_SECONDS = 0.05
_CONNECT_SECONDS = 30.0
_BACKOFF_CAP = 60.0
_RETRY_AFTER_CAP = 300.0
_ERROR_READ_BYTES = 256 * 1024
_ERROR_SHOW_CHARS = 2000
_REPLY_LIMIT_BYTES = 64 * 1024 * 1024

_OVERFLOW = re.compile(
    r"context_length_exceeded|context[ _-]?(?:length|window|size)|maximum (?:input|prompt|sequence) length"
    r"|(?:prompt|input|request|messages?)\b.{0,40}\btoo (?:long|large)|too many (?:input )?tokens"
    r"|exceeds?\b.{0,60}\b(?:token limit|maximum.{0,20}tokens)|reduce the length", re.I | re.S)
_ABOUT_EFFORT = re.compile(r"reasoning[ _-]?effort|\beffort\b|thinking[ _-]?(?:level|budget)", re.I)
_ABOUT_KEY = re.compile(
    r"\b(?:api|access|auth)[ _-]?(?:key|token)|invalid[ _-]token|expired[ _-]token|credential|unauthori[sz]ed"
    r"|authentication|not authenticated", re.I)


class LLMCancelled(LLMError):
    """The request was stopped by ``cancel``, not by a failure."""

    def __init__(self) -> None:
        super().__init__("The request to the model was stopped.")


@dataclass
class ReplyInfo:
    """What the server really sent, for the connection check."""

    usage_reported: bool = False
    streamed: bool = False


class LLMClient:
    """Safe to share between threads. Each request has its own connection."""

    def __init__(self, config: Config, audit: AuditLog) -> None:
        self._config = config
        self._audit = audit
        self.backoff_seconds = 1.0

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
                 cancel: threading.Event, task_id: str) -> LLMReply:
        """Ask the model for its next message. Raises LLMError, or LLMCancelled when stopped."""
        return self.complete_with_info(messages, tools, cancel, task_id)[0]

    def complete_with_info(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
                           cancel: threading.Event, task_id: str | None) -> tuple[LLMReply, ReplyInfo]:
        api = self._config.api
        if not api.base_url or not api.model:
            raise LLMError("The API address or the model name is not set. Set them on the settings page.")
        try:
            key = self._config.api_key()
        except ConfigError as exc:
            raise LLMError(str(exc)) from None
        # http.client would repeat a bad header value, and so the key, in its own error.
        if key and not all("!" <= char <= "~" for char in key):
            raise LLMError("The API key contains a space or another character that a key cannot have. "
                           "Enter it again on the settings page.")
        self._audit.add_secret(key)

        body = build_body(api, messages, tools)
        data = json.dumps(body, ensure_ascii=False).encode("utf-8", "replace")
        attempt = 0
        while True:
            if cancel.is_set():
                raise LLMCancelled()
            attempt += 1
            started = time.monotonic()
            self._audit.write(
                "llm_request", task_id, model=api.model, attempt=attempt, messages=len(messages),
                tools=[_tool_function(tool).get("name") for tool in tools], bytes=len(data),
                sha256=hashlib.sha256(data).hexdigest(), effort=api.reasoning_effort,
                effort_location=api.effort_location, stream=api.stream, tool_mode=api.tool_mode)
            wait = None
            try:
                reply, info = self._attempt(api, key, data, tools, cancel)
            except LLMCancelled:
                self._audit.write("llm_error", task_id, attempt=attempt, error="stopped", will_retry=False)
                raise
            except _Failure as failure:
                exc = failure.error
                if exc.retryable and attempt <= api.max_retries:
                    wait = self._wait_time(attempt, failure.retry_after)
                    if wait is None:
                        exc.message += (f" The server asks to wait {failure.retry_after:.0f} seconds, "
                                        "which is too long to wait here.")
                self._audit.write("llm_error", task_id, attempt=attempt, status=exc.status, error=exc.message,
                                  context_overflow=exc.context_overflow, will_retry=wait is not None)
                if wait is None:
                    if exc.retryable and attempt > 1:
                        exc.message += f" Buddy tried {attempt} times."
                    exc.args = (exc.message,)
                    raise exc from None
            else:
                if not info.usage_reported:
                    # The token limit must still work, so an estimate replaces the missing numbers.
                    reply.tokens_in = max(1, len(data) // 4)
                    reply.tokens_out = max(1, (len(reply.text) + len(reply.reasoning) + sum(
                        len(call.arguments) for call in reply.tool_calls)) // 4)
                self._audit.write(
                    "llm_reply", task_id, attempt=attempt, seconds=round(time.monotonic() - started, 3),
                    text=reply.text, reasoning=reply.reasoning, finish_reason=reply.finish_reason,
                    tool_calls=[{"id": call.provider_id, "name": call.name, "arguments": call.arguments}
                                for call in reply.tool_calls],
                    tokens_in=reply.tokens_in, tokens_out=reply.tokens_out,
                    usage_estimated=not info.usage_reported)
                return reply, info
            if cancel.wait(wait):
                raise LLMCancelled()

    def _wait_time(self, attempt: int, retry_after: float | None) -> float | None:
        """Seconds to wait before the next attempt, or None when the server asks for too long."""
        backoff = min(_BACKOFF_CAP, self.backoff_seconds * 2 ** (attempt - 1)) * random.uniform(0.5, 1.0)
        if retry_after is None:
            return backoff
        if retry_after > _RETRY_AFTER_CAP:
            return None
        return retry_after + random.uniform(0.0, 0.1) * self.backoff_seconds

    def _attempt(self, api: Api, key: str | None, data: bytes, tools: list[dict[str, Any]],
                 cancel: threading.Event) -> tuple[LLMReply, ReplyInfo]:
        """One request on a helper thread, so that cancel also interrupts name lookup and connecting."""
        exchange = _Exchange(api, key, data)
        worker = threading.Thread(target=exchange.run, name="llm-request", daemon=True)
        worker.start()
        # A stream may rightly take long, so there only silence counts (the socket timeout).
        deadline = None if api.stream else time.monotonic() + api.timeout_seconds
        while not exchange.done.wait(_POLL_SECONDS):
            if cancel.is_set():
                exchange.abort()
                raise LLMCancelled()
            if deadline is not None and time.monotonic() > deadline:
                exchange.abort()
                raise _Failure(self._connection_error(api, TimeoutError()))
        if cancel.is_set():
            raise LLMCancelled()
        if exchange.failure is not None:
            if isinstance(exchange.failure, _BadReply):
                raise _Failure(self._reply_error(exchange.status, str(exchange.failure), exchange.raw))
            raise _Failure(self._connection_error(api, exchange.failure))
        if not 200 <= exchange.status < 300:
            retry_after = _retry_after(exchange.headers.get("retry-after"))
            raise _Failure(self._status_error(api, exchange.status, exchange.reason, exchange.raw,
                                              bool(key), exchange.headers.get("location")), retry_after)
        payload = exchange.payload
        embedded = payload.get("error") if isinstance(payload, dict) else None
        if embedded:
            code = embedded.get("code") if isinstance(embedded, dict) else None
            code = int(code) if isinstance(code, (int, str)) and re.fullmatch(r"[45]\d\d", str(code)) else None
            raise _Failure(self._status_error(api, code or exchange.status, "", json.dumps(
                payload, ensure_ascii=False).encode("utf-8", "replace"), bool(key), None))
        try:
            reply, usage_reported = parse_reply(payload, bool(tools) and api.tool_mode == "text")
        except _BadReply as exc:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8", "replace")
            raise _Failure(self._reply_error(exchange.status, str(exc), raw)) from None
        return reply, ReplyInfo(usage_reported, exchange.streamed)

    # --- Error text. The server's own words are always included. ---

    def _safe(self, text: str) -> str:
        """Remove secrets and the API's own address: errors end up in logs and in the database."""
        text = self._audit.redact(text)
        host = urlsplit(self._config.api.base_url).hostname or ""
        if host and not is_loopback(host):
            text = re.sub(rf"(?<![\w.-]){re.escape(host)}(?::\d+)?(?![\w-])", "[API address]", text, flags=re.I)
        return text

    def _shown(self, raw: bytes) -> str:
        text = self._safe(raw.decode("utf-8", "replace")).strip()
        return text if len(text) <= _ERROR_SHOW_CHARS else text[:_ERROR_SHOW_CHARS] + " [cut]"

    def _status_error(self, api: Api, status: int, reason: str, raw: bytes, has_key: bool,
                      location: str | None) -> LLMError:
        body = raw.decode("utf-8", "replace")
        shown = self._shown(raw)
        parts = [f"The model API answered HTTP {status}{' ' + reason if reason else ''}."]
        parts.append(f"The server said: {shown}" if shown else "The server gave no explanation.")
        overflow = status == 413 or (status not in (401, 403, 429) and bool(_OVERFLOW.search(body)))
        if overflow:
            parts.append("The conversation is too long for the model.")
        elif 400 <= status < 500 and status != 429 and _ABOUT_EFFORT.search(body):
            sent = ("no effort was sent" if api.effort_location == "none" else
                    f"Buddy sent {api.reasoning_effort!r} in {api.effort_location}")
            parts.append(f"This looks like the reasoning effort setting, not the API key ({sent}). "
                         f"Buddy accepts {EFFORT_HELP}. Change api.reasoning_effort or api.effort_location.")
        elif status == 401 and not has_key:
            parts.append("No API key is set. Enter it on the settings page.")
        elif status == 401 or (status == 403 and _ABOUT_KEY.search(body)):
            parts.append("Check the API key.")
        elif status == 403:
            parts.append("This does not by itself mean that the API key is wrong. Go by the server's own words.")
        elif status == 404:
            parts.append("Check the API address and the model name.")
        elif 300 <= status < 400:
            target = urlsplit(location or "")
            parts.append("Buddy does not follow redirects, so that the key goes nowhere else. The server points to "
                         f"{target.scheme + '://[host]' if target.scheme else ''}{target.path or '/'}. "
                         "Check api.base_url.")
        return LLMError(self._safe(" ".join(parts)), status=status, context_overflow=overflow,
                        retryable=not overflow and (status in (408, 429) or 500 <= status < 600))

    def _reply_error(self, status: int, problem: str, raw: bytes) -> LLMError:
        shown = self._shown(raw) or "nothing"
        return LLMError(f"The model API answered HTTP {status}, but {problem}. It sent: {shown}", status=status)

    def _connection_error(self, api: Api, exc: BaseException) -> LLMError:
        retryable = isinstance(exc, (OSError, http.client.HTTPException))
        if isinstance(exc, ssl.SSLCertVerificationError):
            retryable = False
            text = (f"The certificate of the model API could not be verified: "
                    f"{exc.verify_message.rstrip('.')}. ")
            text += ("Check the name in api.base_url." if exc.verify_code in (62, 64) else  # wrong name or IP address
                     "If your organisation has its own certificate authority, set api.ca_file to its PEM file.")
        elif isinstance(exc, _SetupError):
            retryable = False
            text = str(exc)
        elif isinstance(exc, TimeoutError):
            text = f"The model API did not answer within {api.timeout_seconds} seconds."
        elif isinstance(exc, socket.gaierror):
            text = f"The computer name in api.base_url could not be found ({exc.strerror})."
        elif isinstance(exc, ConnectionRefusedError):
            text = "Nothing accepts connections at the address in api.base_url."
        elif retryable:
            text = f"The connection to the model API broke: {type(exc).__name__}: {exc}."
        else:
            text = f"The request to the model API failed: {type(exc).__name__}: {exc}."
        return LLMError(self._safe(text), retryable=retryable)


class _Failure(Exception):
    def __init__(self, error: LLMError, retry_after: float | None = None) -> None:
        super().__init__(error.message)
        self.error = error
        self.retry_after = retry_after


class _BadReply(Exception):
    """A successful status with content that is not a chat reply."""


class _SetupError(Exception):
    """A local setting prevents the request."""


class _Exchange:
    """One HTTP request and its answer. ``run`` never raises; ``abort`` works from another thread."""

    def __init__(self, api: Api, key: str | None, data: bytes) -> None:
        self._api = api
        self._key = key
        self._data = data
        self._stop = threading.Event()
        self.done = threading.Event()
        self.failure: Exception | None = None
        self.status = 0
        self.reason = ""
        self.headers: dict[str, str] = {}
        self.raw = b""
        self.payload: Any = None
        self.streamed = False

    def abort(self) -> None:
        self._stop.set()

    def run(self) -> None:
        connection: http.client.HTTPConnection | None = None
        try:
            connection, path = self._connect()
            headers = {"Content-Type": "application/json", "User-Agent": f"Buddy/{__version__}",
                       "Accept": "text/event-stream, application/json" if self._api.stream else "application/json",
                       "Connection": "close"}
            if self._key:
                headers["Authorization"] = f"Bearer {self._key}"
            try:
                connection.request("POST", path, self._data, headers)
            except (ConnectionError, ssl.SSLEOFError):
                # The server may refuse a request before reading all of it. Its answer matters more.
                if connection.sock is None:
                    raise
            self._read(connection.getresponse())
        except Exception as exc:
            self.failure = exc
        finally:
            if connection is not None:
                connection.close()
            self.done.set()

    def _connect(self) -> tuple[http.client.HTTPConnection, str]:
        api = self._api
        target = urlsplit(api.base_url + "/chat/completions")
        host, secure = target.hostname or "", target.scheme == "https"
        port = target.port or (443 if secure else 80)
        path = target.path
        proxy = urlsplit(api.proxy) if api.proxy else None
        first = (proxy.hostname or "", proxy.port or 80) if proxy else (host, port)
        timeout = float(api.timeout_seconds)
        if secure:
            context = _tls_context(api)
            context.sslsocket_class = type("_Socket", (_StoppableTLSSocket,), {"stop": self._stop})
            connection: http.client.HTTPConnection = http.client.HTTPSConnection(
                *first, timeout=timeout, context=context)
            if proxy:
                connection.set_tunnel(host, port)
        else:
            connection = http.client.HTTPConnection(*first, timeout=timeout)
            if proxy:
                path = f"http://{target.netloc}{target.path}"

        def create(address: tuple[str, int], _timeout: Any = None, source: Any = None) -> socket.socket:
            limit = min(timeout, _CONNECT_SECONDS)
            plain = socket.create_connection(address, limit, source)
            made = _StoppableSocket(plain.family, plain.type, plain.proto, plain.detach())
            made.stop = self._stop
            made.settimeout(limit)  # also covers the TLS handshake
            return made

        # http.client has no public hook for the socket class.
        connection._create_connection = create  # type: ignore[attr-defined]
        try:
            connection.connect()
        except BaseException:
            connection.close()
            raise
        connection.sock.settimeout(timeout)
        return connection, path

    def _read(self, response: http.client.HTTPResponse) -> None:
        self.status, self.reason = response.status, response.reason or ""
        self.headers = {name.lower(): value for name, value in response.getheaders()}
        if not 200 <= response.status < 300:
            try:
                self.raw = response.read(_ERROR_READ_BYTES)
            except (OSError, http.client.HTTPException) as exc:
                self.raw = getattr(exc, "partial", b"") or b""  # the status still counts
            return
        if "text/event-stream" in self.headers.get("content-type", "").lower():
            self.streamed = True
            self.payload = _read_stream(response)
            return
        self.raw = response.read(_REPLY_LIMIT_BYTES + 1)
        if len(self.raw) > _REPLY_LIMIT_BYTES:
            raise _BadReply("the reply is far too large")
        expected = self.headers.get("content-length", "")
        if expected.isdigit() and len(self.raw) < int(expected):
            raise ConnectionResetError("the reply was cut off")
        try:
            self.payload = json.loads(self.raw)
        except ValueError:
            raise _BadReply("the reply is not valid JSON") from None


class _Stoppable:
    """Socket mixin: waits in short steps, so that ``stop`` ends a wait at once.

    Closing or shutting down a socket from another thread does not reliably wake
    a thread that is waiting on it in Windows.
    """

    stop: threading.Event

    def _patiently(self, action: Callable[[], Any], writing: bool = False) -> Any:
        limit = self.gettimeout()
        deadline = None if limit is None else time.monotonic() + limit
        self.settimeout(0)
        try:
            while True:
                if self.stop.is_set():
                    raise ConnectionAbortedError("stopped")
                try:
                    return action()
                except (BlockingIOError, ssl.SSLWantReadError, ssl.SSLWantWriteError) as exc:
                    write = isinstance(exc, ssl.SSLWantWriteError) or (writing and isinstance(exc, BlockingIOError))
                if deadline is not None and time.monotonic() > deadline:
                    raise TimeoutError("timed out")
                select.select([] if write else [self], [self] if write else [], [], _POLL_SECONDS)
        finally:
            self.settimeout(limit)

    def recv_into(self, *args: Any, **kwargs: Any) -> int:
        receive = super().recv_into
        return self._patiently(lambda: receive(*args, **kwargs))

    def sendall(self, data: Any, flags: int = 0) -> None:
        send, view, sent = super().send, memoryview(data).cast("B"), 0
        while sent < len(view):
            piece = view[sent:sent + 65536]
            sent += self._patiently(lambda: send(piece, flags), writing=True)


class _StoppableSocket(_Stoppable, socket.socket):
    pass


class _StoppableTLSSocket(_Stoppable, ssl.SSLSocket):
    def do_handshake(self, block: bool = False) -> None:
        shake = super().do_handshake
        self._patiently(shake)


def _tls_context(api: Api) -> ssl.SSLContext:
    context = ssl.create_default_context()
    if api.ca_file is not None:
        try:
            context.load_verify_locations(api.ca_file)
        except (OSError, ssl.SSLError):
            raise _SetupError(f"The certificate file api.ca_file cannot be used: {api.ca_file}. "
                              "It must exist and be in PEM format.") from None
        # Python 3.13 also refuses private authorities that lack optional fields.
        # Chain, name and date are still checked.
        context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return context


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value)) if re.fullmatch(r"\s*\d+(\.\d+)?\s*", value) else max(
            0.0, email.utils.parsedate_to_datetime(value).timestamp() - time.time())
    except (ValueError, TypeError, OverflowError):
        return None


# --- Requests ----------------------------------------------------------------


def build_body(api: Api, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
    text_mode = api.tool_mode == "text"
    sent = [_wire_message(message, api.images) for message in messages]
    if text_mode:
        sent = _as_text_messages(sent, tools)
    body: dict[str, Any] = {"model": api.model, "messages": sent, "max_tokens": api.max_output_tokens}
    if tools and not text_mode:
        body["tools"] = [{"type": "function", "function": _tool_function(tool)} for tool in tools]
    if api.effort_location == "chat_template_kwargs":
        body["chat_template_kwargs"] = {"reasoning_effort": api.reasoning_effort}
    elif api.effort_location == "top_level":
        body["reasoning_effort"] = api.reasoning_effort
    if api.stream:
        body["stream"] = True
        body["stream_options"] = {"include_usage": True}
    return body


def _tool_function(tool: dict[str, Any]) -> dict[str, Any]:
    """Accept both the full OpenAI shape and the bare function description."""
    return tool["function"] if isinstance(tool.get("function"), dict) else tool


def _wire_message(message: dict[str, Any], images: bool) -> dict[str, Any]:
    sent = dict(message)
    if isinstance(sent.get("content"), list) and not images:
        sent["content"] = [
            {"type": "text", "text": "[An image was left out: images are turned off in the settings.]"}
            if isinstance(part, dict) and part.get("type") == "image_url" else part for part in sent["content"]]
    if sent.get("tool_calls"):
        sent["tool_calls"] = [_wire_call(call) for call in sent["tool_calls"]]
    else:
        sent.pop("tool_calls", None)
    return sent


def _wire_call(call: dict[str, Any]) -> dict[str, Any]:
    function = dict(call.get("function") or {})
    try:
        valid = isinstance(json.loads(function.get("arguments") or ""), dict)
    except (ValueError, TypeError, RecursionError):
        valid = False
    if not valid:
        # Many servers parse old arguments again, and one bad call would then fail every later request.
        function["arguments"] = json.dumps({"invalid_arguments": str(function.get("arguments") or "")[:2000]})
    return {**call, "type": "function", "function": function}


# --- Tool calls written as text ----------------------------------------------

_TEXT_RULES = """You can use tools. To use one, write a block exactly like this:

```tool_call
{"name": "tool_name", "arguments": {"argument": "value"}}
```

Write one JSON object per block, and one block per call. Then stop and wait: the results arrive in the next \
user message. Never write a result yourself. To finish, answer without any tool_call block.

The tools, with the JSON Schema of their arguments:"""

_BLOCK = re.compile(r"^[ \t]*```[ \t]*tool_call[ \t]*\r?\n(.*?)(?:^[ \t]*```[ \t]*$|\Z)", re.M | re.S)


def _as_text_messages(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    names: dict[str, str] = {}
    results: dict[str, Any] | None = None  # results of one turn share one user message
    for message in messages:
        if message.get("role") == "tool":
            call_id = message.get("tool_call_id") or ""
            label = f"Result of {names.get(call_id, 'the tool')} (call {call_id}):"
            content = message.get("content") or ""
            parts = content if isinstance(content, list) else [{"type": "text", "text": content}]
            if results is None:
                results = {"role": "user", "content": []}
                out.append(results)
            results["content"] += [{"type": "text", "text": label}, *parts]
            continue
        results = None
        sent = {key: value for key, value in message.items() if key != "tool_calls"}
        if message.get("tool_calls"):
            text = _text_of(sent.get("content"))
            for call in message["tool_calls"]:
                function = call["function"]
                names[call.get("id") or ""] = function.get("name", "")
                block = json.dumps({"name": function.get("name"), "arguments": json.loads(function["arguments"])},
                                   ensure_ascii=False)
                text += f"\n\n```tool_call\n{block}\n```"
            sent["content"] = text.strip()
        out.append(sent)
    for message in out:
        content = message.get("content")
        if isinstance(content, list) and all(part.get("type") == "text" for part in content):
            message["content"] = "\n".join(part["text"] for part in content)
    if tools:
        described = "\n".join(json.dumps(_tool_function(tool), ensure_ascii=False) for tool in tools)
        rules = f"{_TEXT_RULES}\n{described}"
        if out and out[0].get("role") == "system" and isinstance(out[0].get("content"), str):
            out[0]["content"] += "\n\n" + rules
        else:
            out.insert(0, {"role": "system", "content": rules})
    return out


def _calls_in_text(text: str) -> tuple[str, list[ToolCallRequest]]:
    calls = []
    for match in _BLOCK.finditer(text):
        raw = match.group(1).strip().removesuffix("```").rstrip()
        try:
            block = json.loads(raw)
            name, arguments = block["name"], block.get("arguments", {})
            if not isinstance(name, str):
                raise TypeError
            arguments = arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)
        except (ValueError, KeyError, TypeError, AttributeError):
            # Pass it on as a call with bad arguments: the model then gets an error and can correct itself.
            found = re.search(r'"name"\s*:\s*"([^"\\]+)"', raw)
            name, arguments = found.group(1) if found else "invalid_tool_call", raw
        calls.append(ToolCallRequest(_new_id(), name, arguments))
    return (_BLOCK.sub("", text).strip() if calls else text), calls


# --- Replies -----------------------------------------------------------------


def _new_id() -> str:
    return "call_" + secrets.token_hex(8)


def parse_reply(payload: Any, text_mode: bool) -> tuple[LLMReply, bool]:
    """Turn a chat completion into an LLMReply. The flag says whether usage numbers were present."""
    try:
        choice = payload["choices"][0]
        message = choice["message"]
        if not isinstance(message, dict):
            raise TypeError
    except (KeyError, IndexError, TypeError):
        raise _BadReply("the reply has no message in it") from None
    text = _text_of(message.get("content"))
    reasoning = _text_of(message.get("reasoning_content") or message.get("reasoning"))
    thought = re.match(r"\s*<think>(.*?)</think>\s*", text, re.S)
    if thought:
        reasoning, text = (reasoning + thought.group(1)).strip(), text[thought.end():]

    calls: list[ToolCallRequest] = []
    used: set[str] = set()
    for item in message.get("tool_calls") or []:
        function = item.get("function") if isinstance(item, dict) else None
        if not isinstance(function, dict):
            raise _BadReply("a tool call in the reply has no function")
        arguments = function.get("arguments")
        if arguments is None or arguments == "":
            arguments = "{}"
        elif not isinstance(arguments, str):
            arguments = json.dumps(arguments, ensure_ascii=False)
        call_id = item.get("id")
        if not isinstance(call_id, str) or not call_id or call_id in used:
            call_id = _new_id()
        used.add(call_id)
        calls.append(ToolCallRequest(call_id, str(function.get("name") or ""), arguments))
    finish = str(choice.get("finish_reason") or "")
    if text_mode and not calls:
        text, calls = _calls_in_text(text)
        if calls and finish != "length":
            finish = "tool_calls"

    usage = payload.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    tokens_in, tokens_out = usage.get("prompt_tokens"), usage.get("completion_tokens")
    reported = isinstance(tokens_in, int) and isinstance(tokens_out, int)
    return LLMReply(text, calls, finish, tokens_in if reported else 0, tokens_out if reported else 0,
                    reasoning), reported


def _text_of(content: Any) -> str:
    if isinstance(content, list):
        return "".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
    return content if isinstance(content, str) else ""


def _read_stream(response: http.client.HTTPResponse) -> dict[str, Any]:
    """Join server-sent events into one ordinary completion."""
    text: list[str] = []
    reasoning: list[str] = []
    calls: list[dict[str, Any]] = []
    by_index: dict[Any, dict[str, Any]] = {}
    finish, usage, complete, size = None, None, False, 0
    data: list[str] = []
    while True:
        line = response.readline(_REPLY_LIMIT_BYTES)
        size += len(line)
        if size > _REPLY_LIMIT_BYTES:
            raise _BadReply("the reply is far too large")
        stripped = line.decode("utf-8", "replace").rstrip("\r\n")
        if stripped.startswith("data:"):
            data.append(stripped[5:].removeprefix(" "))
        if stripped and line:
            continue
        # A blank line, or the end of the stream, ends the event.
        event, data = "\n".join(data).strip(), []
        if event == "[DONE]":
            complete = True
            break
        if event:
            try:
                chunk = json.loads(event)
                if not isinstance(chunk, dict):
                    raise ValueError
            except ValueError:
                if not line:
                    break  # cut off in the middle of an event
                raise _BadReply(f"the stream contains an event that is not valid JSON ({event[:200]})") from None
            if chunk.get("error"):
                return chunk
            usage = chunk.get("usage") or usage
            for choice in (chunk.get("choices") or [])[:1]:
                delta = choice.get("delta") or {}
                text.append(_text_of(delta.get("content")))
                reasoning.append(_text_of(delta.get("reasoning_content") or delta.get("reasoning")))
                for part in delta.get("tool_calls") or []:
                    _add_call_part(part, calls, by_index)
                finish = choice.get("finish_reason") or finish
        if not line:
            break
    if not complete and finish is None:
        raise ConnectionResetError("the stream ended before the reply was complete")
    return {"choices": [{"finish_reason": finish, "message": {
        "content": "".join(text), "reasoning_content": "".join(reasoning), "tool_calls": calls}}], "usage": usage}


def _add_call_part(part: dict[str, Any], calls: list[dict[str, Any]], by_index: dict[Any, dict[str, Any]]) -> None:
    call_id, index = part.get("id"), part.get("index")
    call = by_index.get(index) if index is not None else (calls[-1] if calls else None)
    if call is None or (call_id and call["id"] and call["id"] != call_id):
        call = {"id": "", "function": {"name": "", "arguments": ""}}
        calls.append(call)
        by_index[index] = call
    call["id"] = call["id"] or call_id or ""
    given = part.get("function") or {}
    function, name = call["function"], given.get("name") or ""
    if name and name != function["name"]:  # some servers repeat the whole name in every part
        function["name"] += name
    arguments = given.get("arguments")
    if arguments:
        function["arguments"] += arguments if isinstance(arguments, str) else json.dumps(arguments)
