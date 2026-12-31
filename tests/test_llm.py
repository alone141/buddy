import json
import os
import re
import socket
import ssl
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
import unittest
import urllib.request
from email.utils import formatdate
from pathlib import Path
from unittest import mock

from buddy.audit import AuditLog
from buddy.config import Api, Config, save_api_key
from buddy.llm import LLMCancelled, LLMClient
from buddy.types import LLMError
from tests.fake_api import (FAKE_KEY, FakeAPI, Reply, delayed, dropped, error, malformed, text, tool_call,
                            tool_calls)

ASK = [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "Hi"}]
TOOLS = [{"type": "function", "function": {
    "name": "read_file", "description": "Reads.", "parameters": {"type": "object", "properties": {}}}}]


class LLMCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        clean = mock.patch.dict(os.environ)
        clean.start()
        self.addCleanup(clean.stop)
        os.environ["BUDDY_API_KEY"] = FAKE_KEY
        self.cancel = threading.Event()

    def api(self, script, **options):
        server = FakeAPI(script, **options).start()
        self.addCleanup(server.close)
        return server

    def client(self, server, **options):
        url = server if isinstance(server, str) else server.base_url
        self.config = Config(path=self.dir / "c.toml", data_dir=self.dir,
                             api=Api(**{"base_url": url, "model": "m", "timeout_seconds": 20, **options}))
        client = LLMClient(self.config, AuditLog(self.config))
        client.backoff_seconds = 0.01
        return client

    def ask(self, client, messages=ASK, tools=()):
        return client.complete(messages, list(tools), self.cancel, "task1")

    def failure(self, client, tools=()):
        with self.assertRaises(LLMError) as caught:
            self.ask(client, tools=tools)
        self.assertEqual(str(caught.exception), caught.exception.message)
        return caught.exception

    def log_text(self):
        return "".join(path.read_text("utf-8") for path in (self.dir / "audit").glob("*.jsonl"))

    def log_kinds(self):
        return re.findall(r'"kind":"(\w+)"', self.log_text())


class ReplyTests(LLMCase):
    def test_plain_reply_and_request_shape(self):
        server = self.api([text("Hello", reasoning="hm")])
        reply = self.ask(self.client(server))
        self.assertEqual((reply.text, reply.reasoning, reply.finish_reason), ("Hello", "hm", "stop"))
        self.assertEqual((reply.tokens_in, reply.tokens_out, reply.tool_calls), (10, 5, []))
        request = server.requests[0]
        self.assertEqual(request["messages"], ASK)
        self.assertEqual((request["model"], request["max_tokens"]), ("m", 8192))
        self.assertEqual(request["chat_template_kwargs"], {"reasoning_effort": "high"})
        for absent in ("reasoning_effort", "tools", "stream"):
            self.assertNotIn(absent, request)
        self.assertEqual(self.log_kinds(), ["llm_request", "llm_reply"])
        self.assertNotIn("127.0.0.1", self.log_text())
        self.assertNotIn(FAKE_KEY, self.log_text())

    def test_effort_goes_to_one_place(self):
        server = self.api(lambda request: "ok")
        self.ask(self.client(server, effort_location="top_level", reasoning_effort=40))
        self.ask(self.client(server, effort_location="none"))
        self.assertEqual(server.requests[0]["reasoning_effort"], 40)
        self.assertNotIn("chat_template_kwargs", server.requests[0])
        self.assertNotIn("reasoning_effort", json.dumps(server.requests[1]))

    def test_tool_calls_in_both_transports(self):
        path = {"path": "çok uzun.txt", "n": 1}
        for stream in (False, True):
            with self.subTest(stream=stream):
                server = self.api([tool_calls([("read_file", path), ("read_file", "{bad")], say="Looking.",
                                              reasoning="Let me think about it")])
                reply = self.ask(self.client(server, stream=stream), tools=TOOLS)
                self.assertEqual(server.requests[0]["tools"], TOOLS)
                self.assertEqual([call.name for call in reply.tool_calls], ["read_file"] * 2)
                self.assertEqual(json.loads(reply.tool_calls[0].arguments), path)
                self.assertEqual(reply.tool_calls[1].arguments, "{bad")
                self.assertNotEqual(reply.tool_calls[0].provider_id, reply.tool_calls[1].provider_id)
                self.assertEqual((reply.text, reply.reasoning), ("Looking.", "Let me think about it"))
                self.assertEqual((reply.finish_reason, reply.tokens_in), ("tool_calls", 10))

    def test_loose_server_shapes(self):
        body = {"choices": [{"message": {"content": [{"type": "text", "text": "<think>a</think>b"}], "tool_calls": [
            {"id": "x", "function": {"name": "f", "arguments": {"a": 1}}},
            {"id": "x", "function": {"name": "g", "arguments": None}}]}}]}
        reply = self.ask(self.client(self.api([Reply(body=json.dumps(body))])))
        self.assertEqual((reply.text, reply.reasoning), ("b", "a"))
        self.assertEqual([call.arguments for call in reply.tool_calls], ['{"a": 1}', "{}"])
        self.assertEqual(len({call.provider_id for call in reply.tool_calls}), 2)
        self.assertGreater(reply.tokens_in, 0)  # estimated, so the token limit still works
        self.assertIn('"usage_estimated":true', self.log_text())

    def test_loose_streams(self):
        events = [": keep-alive", "",
                  'data: {"choices":[{"delta":{"tool_calls":[{"id":"a","function":{"name":"f","arguments":"{"}}]}}]}',
                  "", 'data:{"choices":[{"delta":{"tool_calls":[{"function":{"name":"f","arguments":"}"}}]}}]}', "",
                  'data: {"choices":[{"delta":{"tool_calls":[{"id":"b","function":{"name":"g"}}]},'
                  '"finish_reason":"tool_calls"}]}', ""]
        body = "\r\n".join(events)
        server = self.api([Reply(body=body, headers={"Content-Type": "text/event-stream; charset=utf-8"})])
        reply = self.ask(self.client(server, stream=True))
        self.assertEqual([(call.provider_id, call.name, call.arguments) for call in reply.tool_calls],
                         [("a", "f", "{}"), ("b", "g", "{}")])

    def test_server_that_ignores_stream(self):
        reply = self.ask(self.client(self.api([text("whole", stream=False)]), stream=True))
        self.assertEqual(reply.text, "whole")

    def test_old_bad_arguments_and_images_are_made_safe(self):
        server = self.api(["ok"])
        messages = [*ASK, {"role": "assistant", "content": None, "tool_calls": [
            {"id": "a", "type": "function", "function": {"name": "f", "arguments": "{bad"}}]},
            {"role": "tool", "tool_call_id": "a", "content": [
                {"type": "text", "text": "t"}, {"type": "image_url", "image_url": {"url": "data:x"}}]}]
        before = json.dumps(messages)
        self.ask(self.client(server), messages)
        sent = server.requests[0]["messages"]
        self.assertEqual(json.loads(sent[2]["tool_calls"][0]["function"]["arguments"]), {"invalid_arguments": "{bad"})
        self.assertNotIn("data:x", json.dumps(sent))
        self.assertEqual(json.dumps(messages), before)


class TextModeTests(LLMCase):
    def test_round_trip(self):
        block = '```tool_call\n{"name": "read_file", "arguments": {"path": "a```b"}}\n```'
        server = self.api([f"I will look.\n\n{block}\n{block}", "Done."])
        client = self.client(server, tool_mode="text")
        reply = self.ask(client, tools=TOOLS)
        self.assertEqual((reply.text, reply.finish_reason, len(reply.tool_calls)), ("I will look.", "tool_calls", 2))
        self.assertEqual(json.loads(reply.tool_calls[0].arguments), {"path": "a```b"})
        history = [*ASK, {"role": "assistant", "content": reply.text, "tool_calls": [
            {"id": call.provider_id, "type": "function", "function": {"name": call.name, "arguments": call.arguments}}
            for call in reply.tool_calls]}]
        history += [{"role": "tool", "tool_call_id": call.provider_id, "content": f"result {n}:\n\nx"}
                    for n, call in enumerate(reply.tool_calls)]
        self.assertEqual(self.ask(client, history, TOOLS).text, "Done.")
        request = server.requests[1]
        self.assertNotIn("tools", request)
        self.assertEqual([item["role"] for item in request["messages"]], ["system", "user", "assistant", "user"])
        self.assertIn("read_file", request["messages"][0]["content"])
        self.assertTrue(request["messages"][0]["content"].startswith("Be brief."))
        self.assertEqual(request["messages"][2]["content"].count("```tool_call"), 2)
        self.assertIn("result 0:\n\nx", request["messages"][3]["content"])
        self.assertIn("result 1", request["messages"][3]["content"])

    def test_bad_blocks_become_calls_with_bad_arguments(self):
        for answer, name in (('```tool_call\n{"name": "read_file", "arguments": {\n```', "read_file"),
                             ('```tool_call\n{"name": "read_file", "argu', "read_file"),
                             ("```tool_call\nnothing\n```", "invalid_tool_call")):
            with self.subTest(answer):
                reply = self.ask(self.client(self.api([answer]), tool_mode="text"), tools=TOOLS)
                self.assertEqual([call.name for call in reply.tool_calls], [name])
                with self.assertRaises(ValueError):
                    json.loads(reply.tool_calls[0].arguments)

    def test_other_code_blocks_are_text(self):
        answer = "```json\n{\"name\": \"read_file\"}\n```"
        reply = self.ask(self.client(self.api([answer]), tool_mode="text"), tools=TOOLS)
        self.assertEqual((reply.text, reply.tool_calls), (answer, []))


class ErrorTests(LLMCase):
    def test_403_for_effort_does_not_blame_the_key(self):
        for place in ("chat_template_kwargs", "top_level"):
            server = self.api(["never"])
            exc = self.failure(self.client(server, reasoning_effort="medium", effort_location=place))
            self.assertEqual((exc.status, exc.retryable), (403, False))
            self.assertIn("Accepted values: low, high, xhigh, max", exc.message)  # the server's own words
            self.assertIn("reasoning effort setting, not the API key", exc.message)
            self.assertNotIn("Check the API key", exc.message)
            self.assertEqual((len(server.requests), len(server.rejected)), (0, 1))

    def test_other_403s(self):
        exc = self.failure(self.client(self.api([error(403, "Blocked by the gateway")])))
        self.assertIn("Blocked by the gateway", exc.message)
        self.assertIn("does not by itself mean", exc.message)
        exc = self.failure(self.client(self.api([error(403, "This API key has expired")])))
        self.assertIn("Check the API key", exc.message)
        self.assertIn("no explanation", self.failure(self.client(self.api([error(403, "")]))).message)

    def test_wrong_and_missing_key(self):
        os.environ["BUDDY_API_KEY"] = "wrong"
        exc = self.failure(self.client(self.api([])))
        self.assertEqual(exc.status, 401)
        self.assertIn("Incorrect API key provided", exc.message)
        del os.environ["BUDDY_API_KEY"]
        self.assertIn("No API key is set", self.failure(self.client(self.api([]))).message)
        os.environ["BUDDY_API_KEY"] = "bad\u20ackey"
        exc = self.failure(self.client(self.api([])))
        self.assertNotIn("bad\u20ackey", exc.message)

    def test_echoed_key_is_redacted(self):
        key = 'q/"z+9\\w-1234'
        os.environ.pop("BUDDY_API_KEY")
        echo = {"error": {"message": f"Denied for {key}", "headers": {"Authorization": f"Bearer {key}"},
                          "raw": json.dumps({"k": key})}}
        server = self.api([error(400, echo), error(400, json.dumps(echo).replace("/", "\\/"))], key=None)
        client = self.client(server)
        save_api_key(self.config, key)
        for _ in range(2):
            message = self.failure(client).message
            self.assertIn("Denied for [redacted]", message)
            for piece in ("z+9", 'q/', "q\\/"):
                self.assertNotIn(piece, message)
                self.assertNotIn(piece, self.log_text())
        self.assertEqual(server.requests[0].headers["authorization"], f"Bearer {key}")

    def test_long_error_body_is_capped_after_redaction(self):
        exc = self.failure(self.client(self.api([error(400, "x" * 1990 + FAKE_KEY + "y" * 5000)])))
        self.assertIn("[cut]", exc.message)
        self.assertNotIn(FAKE_KEY[:6], exc.message)
        self.assertLess(len(exc.message), 2300)

    def test_retry_then_success(self):
        for bad in (error(408), error(429), error(500), error(503, "<html>busy</html>"), dropped(), dropped("middle")):
            for stream in (False, True):
                with self.subTest(status=bad.status, drop=bad.drop, stream=stream):
                    server = self.api([bad, bad, "fine"])
                    self.assertEqual(self.ask(self.client(server, stream=stream)).text, "fine")
                    self.assertEqual(len(server.requests), 3)

    def test_no_retry_for_other_errors(self):
        for reply in (error(400), error(404), error(422), malformed(), Reply(body="[]"), Reply(body='{"choices":[]}'),
                      error(302, "", {"Location": "http://other.example/x?token=1"})):
            server = self.api([reply, "never"])
            exc = self.failure(self.client(server))
            self.assertEqual((len(server.requests), exc.retryable), (1, False), exc.message)
            self.assertNotIn("other.example", exc.message)

    def test_retries_end(self):
        server = self.api(lambda request: error(503, "still busy"))
        exc = self.failure(self.client(server, max_retries=2))
        self.assertEqual((exc.status, exc.retryable, len(server.requests)), (503, True, 3))
        self.assertIn("still busy", exc.message)
        self.assertIn("tried 3 times", exc.message)
        self.assertEqual(self.log_kinds(), ["llm_request", "llm_error"] * 3)

    def test_retry_after(self):
        server = self.api([error(429, headers={"Retry-After": "1"}), "fine"])
        started = time.monotonic()
        self.ask(self.client(server))
        self.assertGreaterEqual(time.monotonic() - started, 1.0)
        server = self.api([error(503, headers={"Retry-After": formatdate(time.time() + 3000, usegmt=True)}), "x"])
        exc = self.failure(self.client(server))
        self.assertIn("too long to wait", exc.message)
        self.assertEqual(len(server.requests), 1)

    def test_context_overflow(self):
        for status, body in ((400, "This model's maximum context length is 8000 tokens."), (413, ""),
                             (500, "the request exceeds the available context size"), (400, "Prompt is too long")):
            server = self.api([error(status, body), "never"])
            exc = self.failure(self.client(server))
            self.assertTrue(exc.context_overflow, body)
            self.assertEqual((exc.retryable, len(server.requests)), (False, 1))
        exc = self.failure(self.client(self.api([error(429, "too many tokens per minute")]), max_retries=0))
        self.assertFalse(exc.context_overflow)

    def test_error_inside_a_successful_answer(self):
        body = '{"error": {"message": "overloaded", "code": 503}}'
        for reply in (Reply(body=body), Reply(body=f"data: {body}\n\n", headers={"Content-Type": "text/event-stream"})):
            server = self.api([reply, "fine"])
            self.assertEqual(self.ask(self.client(server)).text, "fine")
        exc = self.failure(self.client(self.api([Reply(body='{"error": "no such model"}')])))
        self.assertIn("no such model", exc.message)

    def test_nothing_listening_and_no_settings(self):
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        exc = self.failure(self.client(f"http://127.0.0.1:{port}/v1", max_retries=1))
        self.assertEqual((exc.status, exc.retryable), (None, True))
        self.assertIn("Nothing accepts connections", exc.message)
        self.assertIn("not set", self.failure(self.client("")).message)

    def test_own_address_is_hidden_in_errors(self):
        client = self.client("https://model.internal.example:8443/v1")
        self.assertEqual(client._safe("bad gateway model.internal.example:8443, see http://Model.Internal.Example/x"),
                         "bad gateway [API address], see http://[API address]/x")

    def test_timeout(self):
        started = time.monotonic()
        exc = self.failure(self.client(self.api(lambda r: delayed(30)), timeout_seconds=1, max_retries=0))
        self.assertLess(time.monotonic() - started, 3)
        self.assertIn("within 1 seconds", exc.message)

    def test_system_proxy_is_ignored_and_own_proxy_is_used(self):
        os.environ["HTTP_PROXY"] = os.environ["http_proxy"] = "http://127.0.0.1:1"
        self.assertEqual(self.ask(self.client(self.api(["direct"]))).text, "direct")
        proxy = self.api(["through"])
        client = self.client("http://model.invalid/v1", proxy=f"http://127.0.0.1:{proxy.port}")
        self.assertEqual(self.ask(client).text, "through")
        self.assertEqual(proxy.requests[0].path, "http://model.invalid/v1/chat/completions")


CERTIFICATES = Path(sysconfig.get_paths()["stdlib"]) / "test" / "certdata"  # Python's own test files


@unittest.skipUnless((CERTIFICATES / "leaf-missing-aki.ca.pem").is_file(), "Python was installed without its tests")
class TLSTests(LLMCase):
    def secure(self, script, certificate):
        server = FakeAPI(script)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(CERTIFICATES / certificate)
        server._server.socket = context.wrap_socket(server._server.socket, server_side=True,
                                                    do_handshake_on_connect=False)
        self.addCleanup(server.close)
        server.start()
        return server.base_url.replace("http://127.0.0.1", "https://localhost")

    def test_private_authority(self):
        big = "x" * 3_000_000
        local = lambda host, port, *_, **__: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
        lookup = mock.patch("socket.getaddrinfo", local)
        lookup.start()
        self.addCleanup(lookup.stop)
        for certificate, authority, host in (
                ("keycert3.pem", "pycacert.pem", "localhost"),
                ("leaf-missing-aki.keycert.pem", "leaf-missing-aki.ca.pem", "example.com")):
            for stream in (False, True):
                with self.subTest(certificate=certificate, stream=stream):
                    seen = []
                    url = self.secure(lambda request: seen.append(request) or "secure " * 9000, certificate)
                    url = url.replace("localhost", host)
                    client = self.client(url, ca_file=CERTIFICATES / authority, stream=stream)
                    self.assertEqual(self.ask(client, [{"role": "user", "content": big}]).text, "secure " * 9000)
                    self.assertEqual(seen[0]["messages"][0]["content"], big)

    def test_unknown_authority_is_refused_once(self):
        url = self.secure(["never"], "keycert3.pem")
        exc = self.failure(self.client(url))
        self.assertFalse(exc.retryable)
        self.assertIn("api.ca_file", exc.message)
        exc = self.failure(self.client(url, ca_file=self.dir / "missing.pem"))
        self.assertIn("cannot be used", exc.message)

    def test_wrong_name_is_refused(self):
        url = self.secure(["never"], "keycert4.pem")  # made for another host name
        exc = self.failure(self.client(url, ca_file=CERTIFICATES / "pycacert.pem"))
        self.assertIn("Check the name in api.base_url", exc.message)

    def test_cancel(self):
        url = self.secure([delayed(30), text("word " * 500, chunk_delay=0.1)], "keycert3.pem")
        for stream in (False, True):
            CancelTests.cancelled_after(self, self.client(url, ca_file=CERTIFICATES / "pycacert.pem", stream=stream))


class CancelTests(LLMCase):
    def cancelled_after(self, client, seconds=0.3):
        threading.Timer(seconds, self.cancel.set).start()
        started = time.monotonic()
        with self.assertRaises(LLMCancelled):
            self.ask(client)
        self.assertLess(time.monotonic() - started, seconds + 1.0)
        deadline = time.monotonic() + 3
        while any(thread.name == "llm-request" for thread in threading.enumerate()):
            self.assertLess(time.monotonic(), deadline, "the request thread is still running")
            time.sleep(0.02)
        self.cancel.clear()

    def test_while_the_server_thinks(self):
        self.cancelled_after(self.client(self.api([delayed(30)])))

    def test_in_the_middle_of_a_stream(self):
        self.cancelled_after(self.client(self.api([text("word " * 500, chunk_delay=0.1)]), stream=True))

    def test_while_waiting_to_retry(self):
        client = self.client(self.api([error(503, headers={"Retry-After": "60"})]))
        self.cancelled_after(client)

    def test_during_the_tls_handshake(self):
        with socket.create_server(("127.0.0.1", 0)) as silent:
            self.cancelled_after(self.client(f"https://127.0.0.1:{silent.getsockname()[1]}/v1"))

    def test_before_the_request(self):
        server = self.api(["never"])
        self.cancel.set()
        with self.assertRaises(LLMCancelled):
            self.ask(self.client(server))
        self.assertEqual(server.requests, [])


class FakeByHandTests(unittest.TestCase):
    def test_runs_from_the_command_line(self):
        root = Path(__file__).resolve().parent.parent
        # The embeddable Python ignores the current folder, so the path is given in the code.
        code = (f"import runpy, sys; sys.path.insert(0, {str(root)!r}); "
                "runpy.run_module('tests.fake_api', run_name='__main__')")
        with subprocess.Popen([sys.executable, "-c", code, "--port", "0", "--delay", "0"], cwd=root,
                              stdout=subprocess.PIPE, text=True) as child:
            try:
                url = child.stdout.readline().split()[-1]
                body = {"messages": [{"role": "user", "content": "list the folder"}], "tools": [{
                    "type": "function", "function": {"name": "list_folder", "parameters": {
                        "type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}}]}
                request = urllib.request.Request(url + "/chat/completions", json.dumps(body).encode(),
                                                 {"Authorization": f"Bearer {FAKE_KEY}"})
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(request, timeout=10) as response:
                    call = json.load(response)["choices"][0]["message"]["tool_calls"][0]["function"]
                self.assertEqual((call["name"], json.loads(call["arguments"])), ("list_folder", {"path": "."}))
            finally:
                child.kill()


if __name__ == "__main__":
    unittest.main()
