"""Command tools: what the user sees, what runs, and how it stops."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import unittest
from dataclasses import replace
from unittest import mock

from buddy.config import Limits, Shell
from buddy.policy import set_all_commands
from buddy.tools import build_tools
from buddy.types import ApprovalStatus, CallState, TaskStatus
from tests.test_tools_files import Bench

SLEEP = "import time; print('up', flush=True); time.sleep(60)"


class RunTest(Bench):
    limits = Limits(command_timeout=30, max_command_timeout=40)

    def test_output_exit_code_and_folder(self) -> None:
        (self.work / "sub").mkdir()
        text = self.ok("run_command", command="(Get-Location).Path; 'şğ'", cwd="sub")
        self.assertEqual(text.splitlines(), ["Exit code: 0", "Output:", str(self.work / "sub"), "şğ"])
        self.fails("run_command", "^Exit code: 5\nThere was no output", command="cmd /c exit 5")
        self.assertIn("hi", self.ok("run_command", argv=["cmd", "/c", "echo", "hi"]))

    def test_timeout_and_cancel(self) -> None:
        started = time.monotonic()
        self.fails("run_command", "(?s)time limit of 8 seconds.*part of its work.*up", argv=[
            sys.executable, "-c", SLEEP], timeout_seconds=8)
        self.assertLess(time.monotonic() - started, 25)
        ctx = self.context()
        threading.Timer(0.5, ctx.cancel.set).start()
        result = self.call("run_command", ctx, argv=[sys.executable, "-c", SLEEP])
        self.assertIn("Stopped before it finished", result.text)
        ctx = replace(self.context(), deadline=time.monotonic() + 1)
        self.assertIn("time limit of the task", self.call("run_command", ctx, argv=[sys.executable, "-c", SLEEP]).text)

    def test_refusals(self) -> None:
        for args, words in (({}, "either command or argv"), ({"command": "a", "argv": ["b"]}, "either"),
                            ({"command": "  "}, "empty"), ({"command": "a\0b"}, "zero character"),
                            ({"argv": ["no-such-program"]}, "not found"),
                            ({"command": "dir", "cwd": "../outside"}, "outside the allowed"),
                            ({"command": "dir", "cwd": ".buddy"}, "off limits"),
                            ({"command": "dir", "cwd": "none"}, "does not exist")):
            self.fails("run_command", words, **args)

    def test_detail_shows_everything(self) -> None:
        command = "Get-ChildItem\n" + "# padding\n" * 200 + "Remove-Item x \u202e # end"
        detail = self.detail("run_command", command=command, timeout_seconds=7)
        self.assertIn(command.replace("\u202e", "[U+202E]"), detail)
        for part in (f"Folder: {self.work}", "Time limit: 7 seconds", "202 lines", "invisible or direction-changing",
                     "not only the allowed folders", "Task Scheduler", "does not end"):
            self.assertIn(part, detail)
        self.assertIn("Time limit: 40 seconds", self.detail("run_command", command="x", timeout_seconds=9999))
        detail = self.detail("run_command", argv=["cmd", "/c", "a b", "c\nd\u200b"])
        self.assertIn('  2: "a b"\n  3: "c\\nd[U+200B]"', detail)
        self.assertRegex(detail.lower(), r"program: c:\\windows\\system32\\cmd\.exe")

    def test_exact_rule(self) -> None:
        call = ("run_command", {"command": "'one'"})
        task = self.begin([call])
        self.assertIs(task.status, TaskStatus.WAITING_APPROVAL)
        self.approve(task, rule=self.pending().offers[0])
        self.assertIs(self.begin([call]).status, TaskStatus.DONE)
        for other in ({"command": "'one'; 'two'"}, {"command": "'one'", "cwd": "."}):
            self.assertIs(self.begin([("run_command", other)]).status, TaskStatus.WAITING_APPROVAL)
            self.store.request_cancel(self.pending().task_id)

    def test_prefix_is_offered_only_for_plain_programs(self) -> None:
        def kinds(**args: object) -> list[str]:
            return [offer.match for offer in self.tools["run_command"].offers(args, self.context())]

        (self.work / "tool.exe").touch()
        self.assertEqual(kinds(argv=["ping", "localhost", "-n"]), ["exact", "prefix"])
        label = self.tools["run_command"].offers({"argv": ["ping", "localhost", "-n"]}, self.context())[1].label
        self.assertIn(f"in the folder {self.work}", label)
        self.assertIn("workspace", label)
        for argv in (["ping", "localhost"], ["ping", "-n", "x"], [r".\tool", "a", "b"]):
            self.assertEqual(kinds(argv=argv), ["exact"])
        self.assertEqual(kinds(command="ping localhost -n"), ["exact"])

    def test_disabled(self) -> None:
        tools = build_tools(replace(self.config, shell=Shell(enabled=False)))
        self.assertFalse({"run_command", "start_process", "stop_process"} & set(tools))


class BackgroundTest(Bench):
    def test_start_read_stop(self) -> None:
        result = self.call("start_process", argv=[sys.executable, "-c", SLEEP])
        process_id = result.data["process_id"]
        text = self.ok("read_process", process_id=process_id, wait_seconds=20)
        self.assertIn("running for", text)
        self.assertTrue(text.endswith("Continue with offset 4.\nup\r\n"))
        self.assertIn("no new output", self.ok("read_process", process_id=process_id, offset=4))
        self.assertIn(process_id, self.ok("list_processes"))
        self.assertIn("time.sleep(60)", self.detail("stop_process", process_id=process_id))
        self.assertIn("Stopped", self.ok("stop_process", process_id=process_id))
        self.assertFalse(self.processes.get(process_id).running)
        self.assertIn("stopped by Buddy", self.ok("list_processes"))
        self.assertIn("already ended", self.ok("stop_process", process_id=process_id))

    def test_only_own_processes(self) -> None:
        for process_id in ("4", "nope"):
            self.fails("stop_process", "Buddy has no process", process_id=process_id)
            self.fails("read_process", "Buddy has no process", process_id=process_id)

    def test_background_detail_and_crash(self) -> None:
        self.assertIn("Time limit: none", self.detail("start_process", command="ping localhost"))
        for name in ("run_command", "start_process"):
            self.assertRegex(self.tools[name].description, "WMI.*Task Scheduler")
        # After a crash in the middle of a command the user decides. It does not run again by itself.
        args = {"command": "Add-Content runs.txt x"}
        ctx = self.context("run_command", args)
        self.connect()
        self.store.recover_task(ctx.task_id)
        task = self.advance(self.store.get_task(ctx.task_id))
        self.assertIs(task.status, TaskStatus.WAITING_APPROVAL)
        self.assertFalse((self.work / "runs.txt").exists())
        self.approve(task)
        self.assertIs(self.last_call(task).state, CallState.DONE)
        self.assertEqual((self.work / "runs.txt").read_text().split(), ["x"])


class AllCommandsTest(Bench):
    """The user's switch, with the real tools, sub-agents and schedules."""

    def switch(self, on: bool = True) -> None:
        set_all_commands(self.store, self.audit, on, "page")

    def run_all(self) -> None:
        while (task := self.store.claim_next_task()) is not None:
            self.loop.run(task, threading.Event())

    def test_commands_run_and_the_rest_asks(self) -> None:
        self.switch()
        task = self.begin([("run_command", {"command": "'x' | Out-File made.txt"}),
                           ("start_process", {"argv": [sys.executable, "-c", SLEEP]})])
        self.assertIs(task.status, TaskStatus.DONE)
        self.assertTrue((self.work / "made.txt").exists())
        (process,) = [info for info in self.processes.list() if info.background]
        self.assertIs(self.begin([("stop_process", {"process_id": process.id})]).status, TaskStatus.DONE)
        self.assertFalse(self.processes.get(process.id).running)

        self.assertIs(self.begin([("run_command", {"command": "dir", "cwd": "../outside"})]).status, TaskStatus.DONE)
        self.assertEqual(self.store.list_approvals(None), [])  # refused, not asked
        for name, args in (("write_file", {"path": "a.txt", "content": "x"}), ("delete_path", {"path": "made.txt"}),
                           ("save_note", {"title": "a", "body": "b"}),
                           ("run_subtasks", {"tasks": [{"prompt": "x"}]}),
                           ("add_schedule", {"title": "t", "prompt": "p", "kind": "interval", "spec": "3600"})):
            task = self.begin([(name, args)])
            self.assertIs(task.status, TaskStatus.WAITING_APPROVAL, (name, self.last_call(task).result))
            self.store.request_cancel(task.id)
        self.assertTrue((self.work / "made.txt").exists())

    def test_sub_agents(self) -> None:
        command = [("run_command", {"command": "Add-Content runs.txt x"})]
        for on, status in ((True, TaskStatus.DONE), (False, TaskStatus.WAITING_CHILDREN)):
            self.switch(on)
            task = self.begin([("run_subtasks", {"tasks": [{"prompt": "child"}]})])
            self.model.replies = [command, "done", "done"]
            self.store.decide_approval(self.pending().id, ApprovalStatus.APPROVED, "user")
            self.run_all()
            self.assertIs(self.store.get_task(task.id).status, status)
            self.assertEqual((self.work / "runs.txt").read_text().split(), ["x"])
        self.assertEqual(self.store.get_task(self.pending().task_id).depth, 1)

    def test_schedules(self) -> None:
        command = [("run_command", {"command": "Add-Content runs.txt x"})]
        for on, status in ((True, TaskStatus.DONE), (False, TaskStatus.WAITING_APPROVAL)):
            self.switch(on)
            item = self.store.add_schedule("", "work", str(self.work), "interval", "3600", next_run_at=time.time() - 5)
            self.model.replies = [command, "done"]
            task = self.store.fire_schedule(item.id, time.time() + 3600)
            self.run_all()
            self.assertIs(self.store.get_task(task.id).status, status)
            self.assertEqual((self.work / "runs.txt").read_text().split(), ["x"])

    def test_it_stays_on_after_a_restart(self) -> None:
        self.switch()
        self.store.close()
        self.connect()
        self.assertIs(self.begin([("run_command", {"command": "'x'"})]).status, TaskStatus.DONE)


class KeyTest(Bench):
    KEY = "Zq7Lw9Xk2Vb5Nm8Rt4Yp6Hs3"

    def setUp(self) -> None:
        patch = mock.patch.dict(os.environ, BUDDY_API_KEY=self.KEY)
        patch.start()
        self.addCleanup(patch.stop)
        super().setUp()

    def test_no_offset_shows_a_piece_of_the_key(self) -> None:
        self.write("key.txt", self.KEY)
        started = self.call("start_process", argv=[sys.executable, "-c", "print('ab', open('key.txt').read(), 'cd')"])
        process_id = started.data["process_id"]
        self.processes.wait(process_id, 20)
        texts = [self.ok("read_process", process_id=process_id, offset=offset) for offset in range(40)]
        texts += [self.ok("list_processes"), self.detail("stop_process", process_id=process_id)]
        for text in texts:
            for at in range(len(self.KEY) - 3):
                self.assertNotIn(self.KEY[at:at + 4], text)


class ArgumentsTest(Bench):
    def test_schemas_are_plain_and_strict(self) -> None:
        for tool in self.tools.values():
            json.dumps(tool.parameters)
            self.assertEqual(tool.parameters["type"], "object")
            self.assertIs(tool.parameters["additionalProperties"], False)
            self.assertLessEqual(set(tool.parameters["required"]), set(tool.parameters["properties"]))
            self.assertTrue(tool.description)


if __name__ == "__main__":
    unittest.main()
