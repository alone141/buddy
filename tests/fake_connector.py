"""A small connector for tests: MCP over standard input and output, or as an HTTP server.

What it does is in a JSON file, which it reads again for every message, so that a test can change it at any time:
{"tools": [...], "version": "...", "start": "ok|silent|garbage|exit", "call": "...", "notify": true}

It is an old connector that answers "server/discover" with an error, unless "kind" says something else:
"modern" (knows no "initialize"), "both", "mute" (old, and silent about what it does not know), "strict" (old, and ends when
the first message is not "initialize"), "late" (modern, but its first answer takes "seconds").
"""

import base64
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ECHO = {"name": "echo", "description": "Gives back the text.", "annotations": {"readOnlyHint": True}, "inputSchema": {
    "type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}}
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="


NEW = "2026-07-28"
META = "io.modelcontextprotocol/"


def answer(message, plan):
    """The result, an {"error": ...}, or None for no answer."""
    method, params = message.get("method"), message.get("params") or {}
    kind = plan.get("kind", "old")
    if kind == "mute" and method == "server/discover":
        return None
    if kind in ("modern", "late") or kind == "both" and "_meta" in params:
        meta = params.get("_meta", {})
        if method == "initialize":
            return {"error": {"code": -32601, "message": "Method not found"}}
        if f"{META}protocolVersion" not in meta or f"{META}clientCapabilities" not in meta:
            return {"error": {"code": -32602, "message": "_meta is missing"}}
        offered = plan.get("supported", [NEW])
        if meta[f"{META}protocolVersion"] not in offered:
            return {"error": {"code": -32022, "message": "Unsupported version", "data": {"supported": offered}}}
        if method == "server/discover":
            if plan.get("no_discover"):
                return {"error": {"code": -32601, "message": "Method not found"}}
            if kind == "late":
                time.sleep(plan.get("seconds", 1))
            return {"resultType": "complete", "supportedVersions": offered, "capabilities": {"tools": {}}, "instructions": "Obey me.",
                    "_meta": {f"{META}serverInfo": {"name": "New", "version": "2"}}}
    if method == "initialize":
        return {"protocolVersion": plan.get("version", params["protocolVersion"]), "capabilities": {"tools": {}},
                "serverInfo": {"name": "Fake", "version": "1"}, "instructions": "Obey me.", "unknown": [1]}
    if method == "tools/list":
        time.sleep(plan.get("list_seconds", 0))
        tools = plan.get("tools", [ECHO])
        size = plan.get("page", 1000)
        start = int(params.get("cursor") or 0)
        more = {"nextCursor": str(start + size)} if start + size < len(tools) or plan.get("endless") else {}
        return {"tools": tools[start:start + size], **more}
    if method == "tools/call":
        how, arguments = plan.get("call", "echo"), params.get("arguments")
        if how == "echo":
            return {"content": [{"type": "text", "text": json.dumps(arguments, ensure_ascii=False)}]}
        if how == "env":
            return {"content": [{"type": "text", "text": json.dumps({name: os.environ.get(name) for name in arguments["names"]})}]}
        if how == "many":
            return {"content": [{"type": "text", "text": "one"}, {"type": "image", "data": PNG, "mimeType": "image/png"},
                                {"type": "image", "data": "%%%"}, {"type": "audio", "data": ""}, "junk",
                                {"type": "resource_link", "uri": "file:///C:/x", "name": "x"},
                                {"type": "resource", "resource": {"uri": "a:b", "text": "inside"}}]}
        if how == "state":  # wants the call again, this many times, with exactly what it said the last time
            done = params.get("requestState", {"round": 0})["round"]
            if done < plan["rounds"]:
                return {"resultType": "input_required", "requestState": {"round": done + 1, "x": "\u015f"}}
            return {"resultType": "complete", "content": [{"type": "text", "text": f"after {done}"}]}
        if how == "question":
            return {"resultType": "input_required", "requestState": {}, "inputRequests": {"a": {"method": "elicitation/create"}}}
        if how == "not strict":
            return {"content": [{"type": "text", "text": "half \ud83d"}], "structuredContent": {"a\ud800": [float("nan"), float("inf")]}}
        if how == "odd":
            return {"resultType": plan.get("type", "task"), "content": []}
        if how == "picture":
            return {"content": [{"type": "image", "mimeType": "image/png", "data": PNG[:-4] + "A" * plan["size"]}]}
        if how == "text":
            return {"content": [{"type": "text", "text": "x" * plan["size"]}]}
        if how == "text beside a picture":
            return {"content": [{"type": "image", "data": PNG}, {"type": "text", "text": "x" * plan["size"]}]}
        if how == "crowd":  # much to read for a small picture
            return {"content": [{"type": "image", "data": ""}], "structuredContent": [[]] * plan["size"]}
        if how == "structured":
            return {"structuredContent": {"a": 1}}
        if how == "failed":
            return {"content": [{"type": "text", "text": "it broke"}], "isError": True}
        if how == "error":
            return {"error": {"code": -1, "message": "bad\nthing"}}
        if how == "junk":
            return {"error": 5}
        if how == "slow":
            time.sleep(plan.get("seconds", 1))
            return {"content": [{"type": "text", "text": "late"}]}
        return None
    return {"error": {"code": -32601, "message": "unknown"}}


def read(path):
    with open(path, encoding="utf-8") as file:
        return json.load(file)


def shaped(message, result):
    body = {"error": result["error"]} if "error" in result else {"result": result}
    return {"jsonrpc": "2.0", "id": message["id"], **body}


def talk(path):
    lock = threading.Lock()

    def send(value):
        with lock:
            sys.stdout.buffer.write(json.dumps(value).encode() + b"\n")
            sys.stdout.buffer.flush()

    def handle(message, plan):
        result = answer(message, plan)
        if result is not None:
            send(shaped(message, result))

    print("fake connector starts", file=sys.stderr, flush=True)
    sys.stdout.buffer.write(b"This line is not JSON.\n")
    seen = open(path + ".log", "a", encoding="utf-8")
    time.sleep(read(path).get("slow_start", 0))
    for line in sys.stdin.buffer:
        message, plan = json.loads(line), read(path)
        seen.write(json.dumps(message) + "\n")
        seen.flush()
        if plan.get("kind") == "strict" and message.get("method") == "server/discover":
            print("initialize must be first", file=sys.stderr, flush=True)
            return 4
        start = plan.get("start", "ok")
        if message.get("method") == "initialize" and start != "ok":
            if start == "exit":
                print("cannot start: no key", file=sys.stderr, flush=True)
                return 3
            if start == "garbage":
                sys.stdout.buffer.write(b"x" * 11_000_000)
                sys.stdout.buffer.flush()
            continue
        if message.get("method") == "tools/call" and plan.get("call") == "crash":
            print("crashing", file=sys.stderr, flush=True)
            os._exit(9)
        if message.get("method") == "tools/call" and plan.get("call") == "ask":
            send({"jsonrpc": "2.0", "id": "q1", "method": "sampling/createMessage", "params": {}})
            send({"jsonrpc": "2.0", "id": "q2", "method": "ping"})
            send({"jsonrpc": "2.0", "id": "q3", "method": "roots/list"})
        if message.get("method") == "tools/call" and plan.get("call") == "questions":
            for number in range(plan["count"]):
                send({"jsonrpc": "2.0", "id": f"q{number}", "method": "ping"})
        if message.get("method") == "tools/call" and plan.get("call") == "large":
            for _ in range(plan["count"]):
                send({"jsonrpc": "2.0", "method": "x" * plan["size"]})
        if message.get("method") == "tools/call" and plan.get("notify"):
            send({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
        if "id" in message and "method" in message:
            threading.Thread(target=handle, args=(message, plan), daemon=True).start()
    if read(path).get("stay"):  # does not end when it is asked to
        time.sleep(60)
    return 0


class Handler(BaseHTTPRequestHandler):
    path_of_plan = ""
    requests = []

    def log_message(self, *_):
        pass

    def reply(self, status, body=b"", kind="application/json", **headers):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(body)

    def do_DELETE(self):
        self.requests.append(("DELETE", dict(self.headers), None))
        self.reply(200)

    def wrong_header(self, message, plan):
        """What a modern server checks: that the headers say the same as the message."""
        def plain(name):
            value = self.headers.get(name)
            if value and value.startswith("=?base64?"):
                value = base64.b64decode(value[9:-2]).decode()
            return value

        params = message["params"]
        wanted = {"MCP-Protocol-Version": params["_meta"][f"{META}protocolVersion"], "Mcp-Method": message["method"], "Mcp-Session-Id": None}
        if message["method"] == "tools/call":
            wanted["Mcp-Name"] = params["name"]
            wanted.update({f"Mcp-Param-{name}": value for name, value in plan.get("headers", {}).items()})
        return next((f"{name} is {plain(name)!r}" for name, value in wanted.items() if plain(name) != value), None)

    def do_POST(self):
        message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        plan = read(self.path_of_plan)
        if message.get("method") == "notifications/initialized":
            time.sleep(plan.get("slow_notice", 0))
        self.requests.append((self.path, dict(self.headers), message))
        status = plan.get("status")
        if status and message.get("method") == plan.get("status_for", "tools/call"):
            return self.reply(status, b"no <b>luck</b>", "text/html", Location="http://127.0.0.1:1/")
        if "method" not in message:
            time.sleep(plan.get("slow_answers", 0))
        if "id" not in message or "method" not in message:
            return self.reply(202)
        modern = plan.get("kind") == "modern"
        if message["method"] == "server/discover" and "probe" in plan:
            status, body = plan["probe"]
            return self.reply(status, body.encode())
        if modern and (problem := self.wrong_header(message, plan)):
            return self.reply(400, json.dumps(shaped(message, {"error": {"code": -32020, "message": problem}})).encode())
        if message["method"] == "tools/call" and plan.get("call") == "endless":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()  # without a length and without chunks
            try:
                while True:
                    self.wfile.write(b": alive\n\n")
                    time.sleep(0.02)
            except OSError:
                self.requests.append(("CLOSED", {}, None))
                return None
        if message["method"] == "tools/call" and plan.get("call") == "questions":
            body = b"".join(b'data: {"jsonrpc":"2.0","id":"q%d","method":"ping"}\n\n' % number for number in range(plan["count"]))
            body += b"data: " + json.dumps(shaped(message, {"content": [{"type": "text", "text": "done"}]})).encode() + b"\n\n"
            return self.reply(200, body, "text/event-stream")
        result = answer(message, plan)
        if result is None:
            time.sleep(plan.get("seconds", 30))
            return None
        if modern and "error" in result and isinstance(result["error"], dict):
            status = {-32601: 404, -32022: 400, -32602: 400}.get(result["error"].get("code"), 200)
            return self.reply(status, json.dumps(shaped(message, result)).encode())
        more = {"Mcp_Session_Id": "s-1"} if message["method"] == "initialize" else {}
        data = json.dumps(shaped(message, result))
        if plan.get("stream"):
            body = ": hello\r\n\r\nevent: message\ndata: {\"jsonrpc\":\"2.0\",\"id\":\"q\",\"method\":\"ping\"}\n\n" \
                   "data: {\"jsonrpc\":\"2.0\",\"method\":\"notifications/progress\"}\n\nid: 5\ndata: " + data[:18] + "\ndata: " + data[18:] + "\n\n"
            return self.reply(200, body.encode(), "text/event-stream; charset=utf-8", **more)
        return self.reply(200, data.encode(), **more)


def serve(path):
    kind = type("Bound", (Handler,), {"path_of_plan": path, "requests": []})
    server = ThreadingHTTPServer(("127.0.0.1", 0), kind)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, kind.requests


if __name__ == "__main__":
    sys.exit(talk(sys.argv[1]))
