"""A stand-in for an OpenAI-compatible chat API, for tests and for trying the page by hand.

    with FakeAPI([tool_call("read_file", {"path": "a.txt"}), "All done."]) as api:
        ...  # point the client at api.base_url with the key FAKE_KEY
        api.requests[0]["messages"]

A script is a list of replies used in order, or a callable(request_json) -> reply.
A reply is a string, a Reply, or one of the helpers below. By hand:
``py -3.13 -m tests.fake_api --port 9000``.
"""

from __future__ import annotations

import argparse
import json
import socket
import struct
import threading
import time
from dataclasses import dataclass, field, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Union

FAKE_KEY = "fake-key-for-tests-only-123"
MODEL = "fake-model"


@dataclass
class Reply:
    text: str | None = None
    calls: list[dict[str, Any]] = field(default_factory=list)  # {"id", "name", "arguments": raw text}
    reasoning: str = ""
    finish_reason: str | None = None
    usage: dict[str, int] | None = field(default_factory=lambda: {
        "prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})
    status: int = 200
    body: str | bytes | None = None  # sent exactly as given instead of a chat reply
    headers: dict[str, str] = field(default_factory=dict)
    delay: float = 0.0  # seconds before the answer
    chunk_delay: float = 0.0  # seconds between streamed events
    drop: str = ""  # "before" any answer, or "middle" of it
    stream: bool | None = None  # None follows the request


Script = Union[list[Any], Callable[[dict[str, Any]], Any]]


def text(value: str, **options: Any) -> Reply:
    return Reply(text=value, **options)


def tool_calls(calls: list[tuple[str, Any]], say: str | None = None, **options: Any) -> Reply:
    """Several calls in one reply. Arguments may be a dict, or raw text to send as it is."""
    made = [{"id": f"call_{time.monotonic_ns():x}_{index}", "name": name,
             "arguments": arguments if isinstance(arguments, str) else json.dumps(arguments)}
            for index, (name, arguments) in enumerate(calls)]
    return Reply(text=say, calls=made, **options)


def tool_call(name: str, arguments: Any = None, say: str | None = None, **options: Any) -> Reply:
    return tool_calls([(name, {} if arguments is None else arguments)], say, **options)


def error(status: int, body: Any = None, headers: dict[str, str] | None = None, **options: Any) -> Reply:
    if body is None:
        body = {"error": {"message": f"Fake error {status}", "code": status}}
    return Reply(status=status, body=body if isinstance(body, (str, bytes)) else json.dumps(body),
                 headers=headers or {}, **options)


def delayed(seconds: float, reply: Any = "Late reply.") -> Reply:
    return replace(_as_reply(reply), delay=seconds)


def dropped(where: str = "before") -> Reply:
    """Close the connection "before" any answer or in the "middle" of one."""
    return Reply(text="This reply is cut off in the middle.", drop=where)


def malformed() -> Reply:
    return Reply(body='{"choices": [{"message": ')


def _as_reply(value: Any) -> Reply:
    if isinstance(value, Reply):
        return value
    if isinstance(value, str):
        return Reply(text=value)
    raise TypeError(f"A script reply must be a string or a Reply, not {type(value).__name__}")


class RecordedRequest(dict):
    """The request body as a dict, plus the HTTP parts."""

    def __init__(self, body: dict[str, Any], path: str, headers: dict[str, str]) -> None:
        super().__init__(body)
        self.path = path
        self.headers = headers  # names in lower case


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = False
    api: "FakeAPI"

    def handle_error(self, request: Any, client_address: Any) -> None:
        pass  # clients that hang up are part of the tests


class FakeAPI:
    def __init__(self, script: Script, key: str | None = FAKE_KEY, port: int = 0,
                 check_effort: bool = True) -> None:
        self.key = key  # None accepts any key
        self.check_effort = check_effort
        self.requests: list[RecordedRequest] = []  # accepted for the script, in order
        self.rejected: list[RecordedRequest] = []  # refused for a wrong key or effort
        self._script = script
        self._next = 0
        self._lock = threading.Lock()
        self._closing = threading.Event()
        self._server = _Server(("127.0.0.1", port), _Handler)
        self._server.api = self
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return self._server.server_address[1]

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def start(self) -> "FakeAPI":
        self._thread = threading.Thread(target=self._server.serve_forever, args=(0.05,), daemon=True)
        self._thread.start()
        return self

    def close(self) -> None:
        self._closing.set()
        if self._thread is not None:
            self._server.shutdown()
            self._thread.join(5)
            self._thread = None
        self._server.server_close()

    def __enter__(self) -> "FakeAPI":
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.close()

    def answer(self, request: RecordedRequest) -> Reply:
        given = request.headers.get("authorization", "")
        if self.key is not None and given != f"Bearer {self.key}":
            self.rejected.append(request)
            return error(401, {"error": {"message": "Incorrect API key provided.", "type": "invalid_api_key"}})
        problem = _effort_problem(request) if self.check_effort else None
        if problem:
            self.rejected.append(request)
            return error(403, {"error": {"message": problem, "type": "invalid_request"}})
        with self._lock:
            self.requests.append(request)
            if callable(self._script):
                chosen = self._script
            elif self._next < len(self._script):
                chosen = self._script[self._next]
                self._next += 1
            else:
                return error(400, {"error": {"message": "The fake API script has no more replies."}})
        try:
            return _as_reply(chosen(request) if callable(chosen) else chosen)
        except Exception as exc:  # shown to the test instead of a silent hang-up
            return error(400, {"error": {"message": f"The fake API script failed: {exc!r}"}})


def _effort_problem(body: dict[str, Any]) -> str | None:
    places = {"reasoning_effort": body}
    if isinstance(body.get("chat_template_kwargs"), dict):
        places["chat_template_kwargs.reasoning_effort"] = body["chat_template_kwargs"]
    for name, holder in places.items():
        if "reasoning_effort" not in holder:
            continue
        value = holder["reasoning_effort"]
        number = isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 100
        if not number and value not in ("low", "high", "xhigh", "max"):
            return (f"Invalid {name}: {value!r}. Accepted values: low, high, xhigh, max, "
                    "or an integer from 1 to 100.")
    return None


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _Server

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_GET(self) -> None:
        if self.path.rstrip("/").endswith("/models"):
            self._send(200, json.dumps({"object": "list", "data": [{"id": MODEL, "object": "model"}]}))
        else:
            self._send(404, json.dumps({"error": {"message": f"No such address: {self.path}"}}))

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if not self.path.endswith("/chat/completions"):
            self._send(404, json.dumps({"error": {"message": f"No such address: {self.path}"}}))
            return
        try:
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            self._send(400, json.dumps({"error": {"message": "The request body is not a JSON object."}}))
            return
        request = RecordedRequest(body, self.path, {k.lower(): v for k, v in self.headers.items()})
        reply = self.server.api.answer(request)
        if reply.delay and self.server.api._closing.wait(reply.delay):
            self._hang_up()
        elif reply.drop == "before":
            self._hang_up()
        elif reply.body is not None or reply.status != 200:
            self._send(reply.status, reply.body or "", reply.headers)
        elif body.get("stream") if reply.stream is None else reply.stream:
            self._send_stream(reply, body)
        else:
            payload = json.dumps(_completion(reply, body))
            if reply.drop:
                self._head(200, "application/json", reply.headers, len(payload.encode()))
                self.wfile.write(payload.encode()[: len(payload) // 2])
                self._hang_up()
            else:
                self._send(200, payload, reply.headers)

    def _head(self, status: int, content_type: str, headers: dict[str, str], length: int | None) -> None:
        self.send_response(status)
        if not any(name.lower() == "content-type" for name in headers):
            self.send_header("Content-Type", content_type)
        for name, value in headers.items():
            self.send_header(name, value)
        if length is None:
            self.send_header("Transfer-Encoding", "chunked")
        else:
            self.send_header("Content-Length", str(length))
        self.end_headers()

    def _send(self, status: int, body: str | bytes, headers: dict[str, str] | None = None) -> None:
        data = body.encode("utf-8") if isinstance(body, str) else body
        self._head(status, "application/json", headers or {}, len(data))
        self.wfile.write(data)

    def _send_stream(self, reply: Reply, body: dict[str, Any]) -> None:
        events = _stream_events(reply, body)
        if reply.drop:
            events = events[: max(1, len(events) // 2)]
        self._head(200, "text/event-stream", reply.headers, None)
        for event in events:
            data = f"data: {event if isinstance(event, str) else json.dumps(event)}\n\n".encode()
            self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
            self.wfile.flush()
            if reply.chunk_delay and self.server.api._closing.wait(reply.chunk_delay):
                break
        if reply.drop:
            self._hang_up()
        else:
            self.wfile.write(b"0\r\n\r\n")

    def _hang_up(self) -> None:
        self.close_connection = True
        # Linger of zero sends a reset, like a real broken connection.
        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh", 1, 0))
        self.connection.close()


def _finish(reply: Reply) -> str:
    return reply.finish_reason or ("tool_calls" if reply.calls else "stop")


def _completion(reply: Reply, body: dict[str, Any]) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": reply.text}
    if reply.reasoning:
        message["reasoning_content"] = reply.reasoning
    if reply.calls:
        message["tool_calls"] = [
            {"id": call["id"], "type": "function",
             "function": {"name": call["name"], "arguments": call["arguments"]}} for call in reply.calls]
    payload: dict[str, Any] = {
        "id": "fake", "object": "chat.completion", "created": int(time.time()), "model": body.get("model", MODEL),
        "choices": [{"index": 0, "message": message, "finish_reason": _finish(reply)}]}
    if reply.usage is not None:
        payload["usage"] = reply.usage
    return payload


def _stream_events(reply: Reply, body: dict[str, Any]) -> list[Any]:
    def chunk(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
        return {"id": "fake", "object": "chat.completion.chunk", "model": body.get("model", MODEL),
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}

    def pieces(value: str, size: int) -> list[str]:
        return [value[start:start + size] for start in range(0, len(value), size)]

    events: list[Any] = [chunk({"role": "assistant", "content": ""})]
    events += [chunk({"reasoning_content": piece}) for piece in pieces(reply.reasoning, 9)]
    events += [chunk({"content": piece}) for piece in pieces(reply.text or "", 7)]
    for index, call in enumerate(reply.calls):
        events.append(chunk({"tool_calls": [{"index": index, "id": call["id"], "type": "function",
                                             "function": {"name": call["name"], "arguments": ""}}]}))
        events += [chunk({"tool_calls": [{"index": index, "function": {"arguments": piece}}]})
                   for piece in pieces(call["arguments"], 5)]
    events.append(chunk({}, _finish(reply)))
    if reply.usage is not None and (body.get("stream_options") or {}).get("include_usage"):
        events.append({"id": "fake", "object": "chat.completion.chunk", "choices": [], "usage": reply.usage})
    return events + ["[DONE]"]


# --- Demo --------------------------------------------------------------------

_DEMO_WORDS = (  # word in the request, tool to use
    ("list", "list_folder"), ("folder", "list_folder"), ("read", "read_file"), ("search", "search_files"),
    ("write", "write_file"), ("create", "write_file"), ("delete", "delete_path"),
    ("command", "run_command"), ("run", "run_command"), ("ask", "ask_user"), ("note", "save_note"),
    ("schedule", "add_schedule"), ("browse", "browser_open"), ("web", "browser_open"),
)
_DEMO_VALUES = {
    "path": "buddy-demo.txt", "content": "Hello from the Buddy demo.\n", "command": "Get-Date",
    "question": "Which colour do you like?", "url": "http://127.0.0.1:8000/", "query": "demo",
    "pattern": "demo", "title": "Demo", "body": "A demo note.", "prompt": "Say hello.",
    "kind": "interval", "spec": "3600",
}


def _plain(content: Any) -> str:
    if isinstance(content, list):
        return " ".join(part.get("text", "") for part in content if isinstance(part, dict))
    return content or ""


def _example(name: str, schema: dict[str, Any]) -> Any:
    if schema.get("enum"):
        return schema["enum"][0]
    kind = schema.get("type")
    if kind == "array":
        return [_example(name, schema.get("items") or {})]
    if kind == "object":
        return {key: _example(key, (schema.get("properties") or {}).get(key, {}))
                for key in schema.get("required", [])}
    return {"integer": 1, "number": 1, "boolean": False}.get(kind, _DEMO_VALUES.get(name, "demo"))


def demo_script(request: dict[str, Any]) -> Reply:
    """Answer the last message, and call a tool when a word in it names one."""
    messages = request.get("messages") or []
    last = messages[-1] if messages else {}
    if last.get("role") == "tool":
        return text(f"The tool answered:\n\n{_plain(last.get('content'))[:600]}\n\nThat is all for this demo.")
    if isinstance(last.get("content"), list) and any(
            part.get("type") == "image_url" for part in last["content"] if isinstance(part, dict)):
        return text("The picture is red.")
    asked = _plain(last.get("content")).lower()
    tools = {tool["function"]["name"]: tool["function"] for tool in request.get("tools") or []}
    wanted = [name for name in tools if name in asked]
    wanted += [name for word, name in _DEMO_WORDS if word in asked and name in tools]
    if wanted:
        name = wanted[0]
        arguments = _example(name, {"type": "object", **(tools[name].get("parameters") or {})})
        if name == "list_folder" and "path" in arguments:
            arguments["path"] = "."
        return tool_call(name, arguments, say=f"I will use {name}.")
    return text("Hello from the demo model. It is not a real model. Try: list the folder, write a file, "
                "run a command, or ask me a question.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Stand-in model API with a demo script. It is not a real model.")
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument("--delay", type=float, default=0.5, help="seconds before each answer")
    options = parser.parse_args()
    api = FakeAPI(lambda request: replace(demo_script(request), delay=options.delay), port=options.port)
    print(f"API address: {api.base_url}\nModel: {MODEL}\nKey: {FAKE_KEY}\nPress Ctrl+C to stop.", flush=True)
    api.start()
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        api.close()


if __name__ == "__main__":
    main()
