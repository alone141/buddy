import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from buddy.audit import AuditLog
from buddy.config import Api, Config
from buddy.probe import run_probe
from tests.fake_api import FAKE_KEY, FakeAPI, demo_script, delayed, error, text, tool_call

NAMES = ["Plain reply", "Tool calling", "Streaming", "Effort in chat_template_kwargs", "Effort at top level",
         "Image input", "Usage numbers"]


def good_model(request):
    """A model that does everything right."""
    last = request["messages"][-1]
    if last["role"] == "tool":
        return f"The word is {last['content']}."
    if request.get("tools"):
        return tool_call(request["tools"][0]["function"]["name"])
    return "Red." if isinstance(last["content"], list) else "ready"


class ProbeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        clean = mock.patch.dict(os.environ, {"BUDDY_API_KEY": FAKE_KEY})
        clean.start()
        self.addCleanup(clean.stop)
        self.cancel = threading.Event()

    def probe(self, script, on_item=None, check_effort=True, url=None, **options):
        with FakeAPI(script, check_effort=check_effort) as server:
            config = Config(data_dir=self.dir, api=Api(
                base_url=url or server.base_url, model="m", max_retries=0, **options))
            items = run_probe(config, AuditLog(config), self.cancel, on_item)
            self.requests = server.requests
        self.assertEqual([item.name for item in items], NAMES)
        return {item.name: item for item in items}

    def statuses(self, items):
        return [items[name].status for name in NAMES]

    def test_everything_works(self):
        seen = []
        items = self.probe(good_model, seen.append)
        self.assertEqual(self.statuses(items), ["ok"] * 7, items)
        self.assertEqual([item.name for item in seen], NAMES)
        self.assertEqual({name: item.change for name, item in items.items() if item.change},
                         {"Image input": "api.images = true"})
        for request in self.requests:
            places = ("reasoning_effort" in request) + ("chat_template_kwargs" in request)
            self.assertLessEqual(places, 1)

    def test_demo_script_passes(self):
        self.assertEqual(self.statuses(self.probe(demo_script)), ["ok"] * 7)

    def test_weak_server(self):
        def script(request):
            if request.get("tools"):
                return error(400, "tools are not supported")
            if "get_test_word" in json.dumps(request["messages"]):
                last = request["messages"][-1]["content"]
                return last if "Result of" in last else '```tool_call\n{"name": "get_test_word", "arguments": {}}\n```'
            if isinstance(request["messages"][-1]["content"], list):
                return error(400, "images are not supported")
            return text("ready", stream=False, usage=None)

        items = self.probe(script, check_effort=False, stream=True, images=True)
        self.assertEqual(self.statuses(items), ["ok", "failed", "failed", "unknown", "unknown", "failed", "failed"])
        self.assertIn("tools are not supported", items["Tool calling"].detail)
        self.assertEqual([items[name].change for name in NAMES],
                         ["", 'api.tool_mode = "text"', "api.stream = false", "", "", "api.images = false", ""])

    def test_effort_only_at_top_level(self):
        def script(request):
            return error(400, "unknown field chat_template_kwargs") if "chat_template_kwargs" in request \
                else good_model(request)

        items = self.probe(script)
        self.assertEqual(self.statuses(items), ["ok", "ok", "ok", "failed", "ok", "ok", "ok"])
        self.assertEqual(items["Effort in chat_template_kwargs"].change, 'api.effort_location = "top_level"')

    def test_bad_effort_setting_fails_only_the_effort_checks(self):
        items = self.probe(good_model, reasoning_effort="medium")
        self.assertEqual(self.statuses(items), ["ok", "ok", "ok", "failed", "failed", "ok", "ok"])
        self.assertIn("not the API key", items["Effort at top level"].detail)

    def test_wrong_key_says_nothing_about_features(self):
        os.environ["BUDDY_API_KEY"] = "wrong"
        items = self.probe(good_model)
        self.assertEqual(self.statuses(items), ["failed"] + ["unknown"] * 6)
        self.assertIn("Incorrect API key", items["Plain reply"].detail)
        self.assertEqual("".join(item.change for item in items.values()), "")

    def test_no_server_and_no_model_answer(self):
        self.assertEqual(self.statuses(self.probe([], url="http://127.0.0.1:1/v1")), ["failed"] + ["unknown"] * 6)
        self.assertEqual(self.probe(lambda request: "")["Plain reply"].status, "failed")

    def test_cancel(self):
        threading.Timer(0.3, self.cancel.set).start()
        items = self.probe(lambda request: delayed(30))
        self.assertEqual(self.statuses(items), ["unknown"] * 7)
        self.assertIn("Stopped", items["Usage numbers"].detail)


if __name__ == "__main__":
    unittest.main()
