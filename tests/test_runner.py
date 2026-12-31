import contextlib
import hashlib
import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from dataclasses import replace
from pathlib import Path
from unittest import mock

import buddy.__main__ as command
from buddy.app import App, build_app, running_page
from buddy.config import Limits, load_config, write_config
from buddy.loop import AgentLoop
from buddy.policy import Policy
from buddy.runner import AlreadyRunning, InstanceLock, Runner
from buddy.processes import ProcessManager
from buddy.store import NotFound, Store
from buddy.types import ApprovalStatus, CallState, Risk, Suspend, TaskStatus, ToolCallRequest, ToolResult
from buddy.web.auth import AuthError
from tests.fake_api import FAKE_KEY, FakeAPI, tool_call
from tests.test_store import remove_folder
from tests.test_loop import FakeAudit, FakeLLM, calls, make_config, make_tool, say

os.environ["BUDDY_NO_WINDOW"] = "1"  # nothing in these tests may open a window
ROOT = Path(__file__).resolve().parents[1]


def until(check, seconds=60.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = check()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("This did not happen in time.")


class FakeProcesses:
    def __init__(self):
        self.killed = 0

    def kill_all(self):
        self.killed += 1

    def kill_task(self, task_id):
        pass


class RunnerCase(unittest.TestCase):
    def setUp(self):
        self.folder = Path(os.path.realpath(tempfile.mkdtemp(prefix="buddy-runner-")))
        self.addCleanup(remove_folder, self.folder)
        self.config = make_config(self.folder, limits=Limits(max_active_seconds=60))
        self.store = Store(self.config.data_dir / "buddy.db")
        self.addCleanup(self.store.close)
        self.audit, self.processes, self.tools = FakeAudit(), FakeProcesses(), {}
        self.addCleanup(lambda: self.assertEqual(self.problems(), []))
        self.expected_problems = 0

    def problems(self):
        found = [line for line in self.audit.lines if line[0] == "system" and line[2].get("action") == "error"]
        return found[self.expected_problems:]

    def add(self, name, risk, run, **options):
        self.tools[name] = make_tool(name, risk, run, **options)

    def runner(self, llm, start=True):
        services = {"processes": self.processes}
        loop = AgentLoop(self.config, self.store, self.audit, llm, self.tools, Policy(self.store), services)
        runner = Runner(self.config, self.store, self.audit, loop, services)
        self.addCleanup(runner.stop, 5)
        if start:
            runner.start()
        return runner

    def task(self, prompt="x"):
        return self.store.create_task(prompt, self.folder / "work")

    def status(self, task):
        return self.store.get_task(task.id).status

    def ended(self, task, status=TaskStatus.DONE):
        until(lambda: self.status(task) is status)


class WorkTests(RunnerCase):
    def test_does_queued_tasks(self):
        runner = self.runner(FakeLLM(*[say("ok")] * 10))
        tasks = [self.task(str(number)) for number in range(10)]
        runner.wake()
        for task in tasks:
            self.ended(task)
        until(lambda: not runner.status()["running"])
        self.assertTrue(runner.stop(60))
        self.assertFalse(runner.status()["started"])

    def test_notices_a_task_without_wake(self):
        self.runner(FakeLLM(say("ok")))
        time.sleep(0.2)
        self.ended(self.task())

    def test_waiting_frees_the_worker(self):
        self.config = replace(self.config, workers=1)
        self.add("write", Risk.WRITE, lambda args, ctx: ToolResult("done"))

        def answer(messages, cancel):
            asked = "needs approval" in str(messages[1]["content"]) and messages[-1]["role"] == "user"
            return calls(("write", {})) if asked else say("ok")
        runner = self.runner(FakeLLM(*[answer] * 9))
        first, second = self.task("needs approval"), self.task("simple")
        self.ended(second)
        self.ended(first, TaskStatus.WAITING_APPROVAL)
        self.assertEqual(runner.status()["waiting"], 1)
        self.store.decide_approval(self.store.list_approvals()[0].id, ApprovalStatus.APPROVED, "user")
        self.ended(first)

    def test_parent_and_children_share_one_worker(self):
        self.config = replace(self.config, workers=1)

        def run(args, ctx):
            ctx.store.create_children(ctx.task_id, ctx.call_id, [{"prompt": "c1"}, {"prompt": "c2"}])
            return Suspend(TaskStatus.WAITING_CHILDREN)
        self.add("sub", Risk.READ, run, resume=lambda args, ctx: ToolResult("collected"))
        self.runner(FakeLLM(calls(("sub", {})), say("1"), say("2"), say("ok")))
        self.ended(self.task())

    def test_a_worker_survives_a_broken_loop(self):
        runner = self.runner(FakeLLM(), start=False)
        runner.loop = mock.Mock()
        self.expected_problems = 3
        runner.loop.run.side_effect = RuntimeError("bad")
        with mock.patch("buddy.runner.ERROR_PAUSE", 0.05):
            runner.start()
            for _ in range(3):
                self.ended(self.task(), TaskStatus.FAILED)

    def test_cancel(self):
        started = threading.Event()

        def slow(args, ctx):
            started.set()
            ctx.cancel.wait(20)
            return ToolResult("stopped", is_error=True)
        self.add("slow", Risk.READ, slow)
        runner = self.runner(FakeLLM(calls(("slow", {}))))
        task = self.task()
        self.assertTrue(started.wait(60))
        runner.cancel(task.id)
        self.ended(task, TaskStatus.CANCELLED)

    def test_cancelling_ends_the_processes_of_finished_children(self):
        def run(args, ctx):
            ctx.store.create_children(ctx.task_id, ctx.call_id, [{"prompt": "quick child"}, {"prompt": "slow child"}])
            return Suspend(TaskStatus.WAITING_CHILDREN)
        self.add("sub", Risk.READ, run, resume=lambda args, ctx: ToolResult("collected"))
        self.add("slow", Risk.READ, lambda args, ctx: ctx.cancel.wait(20) and ToolResult("stopped"))
        self.processes.kill_task = mock.Mock()

        def model(messages, cancel):
            words = messages[1]["content"]
            return say("ok") if "quick" in words else calls(("slow" if "slow" in words else "sub", {}))
        runner = self.runner(FakeLLM(*[model] * 9))
        parent = self.task("parent")
        quick, slow = until(lambda: self.store.list_tasks(parent_id=parent.id))
        self.ended(quick)
        until(lambda: self.status(slow) is TaskStatus.RUNNING)
        runner.cancel(parent.id)
        self.ended(slow, TaskStatus.CANCELLED)
        until(lambda: {call.args[0] for call in self.processes.kill_task.call_args_list} == {parent.id, quick.id, slow.id})

    def test_a_parent_or_a_task_that_hangs_is_found(self):
        """Whatever left them like this: nobody works on them, and nothing would ever wake them."""
        self.add("split", Risk.READ, lambda args, ctx: None, resume=lambda args, ctx: ToolResult("collected"))
        runner = self.runner(FakeLLM(*[say("ok")] * 9), start=False)
        parent = self.task()
        self.store.claim_next_task()
        (call,) = self.store.append_assistant(parent.id, "", [ToolCallRequest("p", "split", "{}")], {})
        self.store.set_call_state(call.id, CallState.RUNNING, risk=Risk.READ)
        (child,) = self.store.create_children(parent.id, call.id, [{"prompt": "part"}])
        with self.store._tx() as con:
            con.execute("UPDATE tasks SET status='done', finished_at=1 WHERE id=?", (child.id,))
        self.assertEqual(self.status(parent), TaskStatus.WAITING_CHILDREN)
        with mock.patch("buddy.runner.SCHEDULE_POLL", 0.2):
            runner.start()
            self.ended(parent)  # found at the start
            lost, working = self.task("lost"), threading.Event()
            self.ended(lost)
            with self.store._tx() as con:
                con.execute("UPDATE tasks SET status='running' WHERE id=?", (lost.id,))
            self.ended(lost)  # found by the regular look
        self.assertIn("nobody worked on it", json.dumps([line[2] for line in self.audit.lines if line[0] == "task"]))

    def test_the_look_for_lost_tasks_leaves_working_ones_alone(self):
        started, go = threading.Event(), threading.Event()

        def slow(args, ctx):
            started.set()
            go.wait(20)
            return ToolResult("whole")
        self.add("slow", Risk.READ, slow)
        with mock.patch("buddy.runner.SCHEDULE_POLL", 0.05):
            llm = FakeLLM(calls(("slow", {})), say("ok"))
            runner, task = self.runner(llm), self.task()
            runner.wake()
            self.assertTrue(started.wait(60))
            time.sleep(0.5)
            self.assertEqual(self.status(task), TaskStatus.RUNNING)
            go.set()
            self.ended(task)
        self.assertEqual((len(llm.seen), len(self.store.calls(task.id))), (2, 1))

    def test_deleting_a_task_ends_its_programs(self):
        """A server that a finished task left running. Without the task nobody would find it any more."""
        def split(args, ctx):
            ctx.store.create_children(ctx.task_id, ctx.call_id, [{"prompt": "part"}])
            return Suspend(TaskStatus.WAITING_CHILDREN)
        self.add("split", Risk.READ, split, resume=lambda args, ctx: ToolResult("collected"))
        self.processes = ProcessManager(self.config)
        self.addCleanup(self.processes.kill_all)
        runner = self.runner(FakeLLM(*[lambda messages, cancel: calls(("split", {})) if messages[1]["content"] == "a"
                                       and len(messages) == 2 else say("ok")] * 9))
        one, two, busy = self.task("a"), self.task("b"), self.store.create_task("c", self.folder / "work")
        runner.wake()
        for task in (one, two, busy):
            self.ended(task)
        (child,) = self.store.list_tasks(parent_id=one.id)
        code = [sys.executable, "-c", "import time; time.sleep(60)"]
        programs = {task.id: self.processes.start(code, self.folder / "work", task_id=task.id).id for task in (one, child, two, busy)}
        running = lambda: {task_id for task_id, id in programs.items() if self.processes.get(id).running}
        runner.delete_task(one.id)
        self.assertEqual(running(), {two.id, busy.id})
        with self.assertRaises(NotFound):
            runner.delete_task(one.id)
        runner.delete_finished_tasks(time.time() + 1)
        self.assertEqual(running(), set())

    def test_a_message_interrupts_a_running_step(self):
        started, results = threading.Event(), []

        def slow(args, ctx):
            started.set()
            ctx.cancel.wait(20)
            return ToolResult("stopped")
        self.add("slow", Risk.READ, slow)
        llm = FakeLLM(calls(("slow", {}), ("slow", {})), say("ok"), say("again"))
        runner = self.runner(llm)
        task = self.task()
        runner.wake()
        self.assertTrue(started.wait(60))
        self.assertFalse(runner.interrupt(task.id))  # nothing to read
        begun = time.monotonic()
        message = runner.add_message(task.id, "read this", key="k", interrupt=True)
        self.assertTrue(message.pending)
        self.ended(task)
        self.assertLess(time.monotonic() - begun, 10)
        self.assertEqual(llm.seen[-1][-1]["content"], "read this")
        self.assertEqual(runner.add_message(task.id, "read this", key="k", interrupt=True).id, message.id)
        time.sleep(0.3)
        self.assertEqual((self.status(task), len(llm.seen)), (TaskStatus.DONE, 2))
        self.assertFalse(runner.add_message(task.id, "and this").pending)
        until(lambda: len(llm.seen) == 3)
        self.ended(task)
        lines = [line[2] for line in self.audit.lines if line[0] == "message"]
        self.assertNotIn("read this", json.dumps(lines))
        self.assertEqual(lines[0]["action"], "added")

    def test_waiting_messages_can_be_made_urgent_later(self):
        started = threading.Event()

        def slow(args, ctx):
            started.set()
            return ToolResult("cut" if ctx.cancel.wait(20) else "whole")
        self.add("slow", Risk.READ, slow)
        runner, task = self.runner(FakeLLM(calls(("slow", {})), say("ok"))), self.task()
        runner.wake()
        self.assertTrue(started.wait(60))
        runner.add_message(task.id, "calm")
        self.assertTrue(runner.interrupt(task.id))
        self.ended(task)
        self.assertIn("cut", self.store.calls(task.id)[0].result)

    def test_an_interrupt_leaves_children_alone(self):
        self.add("split", Risk.READ, lambda args, ctx: ctx.store.create_children(ctx.task_id, ctx.call_id, [{"prompt": "part"}])
                 and Suspend(TaskStatus.WAITING_CHILDREN), resume=lambda args, ctx: ToolResult("collected"))
        go, seen = threading.Event(), []

        def model(messages, cancel):
            seen.append(messages[-1]["content"])
            if messages[1]["content"] == "part":
                self.assertTrue(go.wait(15))
                self.assertFalse(cancel.is_set())
                return say("part done")
            return calls(("split", {})) if len(messages) == 2 else say("ok")
        runner, task = self.runner(FakeLLM(*[model] * 5)), self.task()
        runner.wake()
        until(lambda: self.status(task) is TaskStatus.WAITING_CHILDREN)
        self.assertTrue(runner.add_message(task.id, "hello", interrupt=True).pending)
        self.assertFalse(runner.interrupt(task.id))
        go.set()
        self.ended(task)
        self.assertEqual(seen[-1], "hello")
        self.assertEqual(self.store.list_tasks(parent_id=task.id)[0].status, TaskStatus.DONE)

    def test_stop_all_closes_the_users_browser_window(self):
        closed = []

        class Browser:
            def close_hand_window(self):
                time.sleep(0.5)
                closed.append(True)

            def close_task(self, task_id):
                pass
        runner = self.runner(FakeLLM())
        runner.services["browser"] = Browser()
        runner.stop_all()
        self.assertEqual(closed, [True])
        with mock.patch("buddy.runner.HAND_WINDOW_SECONDS", 0.05), self.assertRaisesRegex(RuntimeError, "did not close"):
            runner.stop_all()
        self.assertTrue(runner.paused)
        until(lambda: len(closed) == 2)

    def test_stop_all_ends_connectors(self):
        """After the programs are gone, so that only connections are left to close."""
        order = []
        self.processes.kill_all = lambda: order.append("programs")
        runner = self.runner(FakeLLM())
        runner.services["connectors"] = mock.Mock(stop_all=lambda: time.sleep(0.3) or order.append("connectors"), tools=lambda task_id: {})
        runner.stop_all()
        self.assertEqual((order[0], order.count("connectors")), ("programs", 1))
        with mock.patch("buddy.runner.HAND_WINDOW_SECONDS", 0.05), self.assertRaisesRegex(RuntimeError, "Connectors did not end"):
            runner.stop_all()

    def test_a_broken_log_never_stops_a_stop(self):
        started = threading.Event()

        def slow(args, ctx):
            started.set()
            ctx.cancel.wait(20)
            return ToolResult("stopped", is_error=True)
        self.add("slow", Risk.READ, slow)
        # No task starts before the log works again, and that is looked at only every LOG_RETRY seconds.
        patch = mock.patch("buddy.runner.LOG_RETRY", 0.2)
        patch.start()
        self.addCleanup(patch.stop)
        runner = self.runner(FakeLLM(*[lambda messages, cancel: calls(("slow", {}))] * 9))
        for action in ("cancel", "stop_all", "stop"):
            started.clear()
            task = self.task()
            self.assertTrue(started.wait(60))
            write, self.audit.write = self.audit.write, mock.Mock(side_effect=OSError("the disk is full"))
            try:
                runner.cancel(task.id) if action == "cancel" else getattr(runner, action)()
                until(lambda: not runner.status()["running"])
                self.assertIn("the disk is full", runner.status()["log_problem"])
                if action == "stop_all":
                    runner.resume()
            finally:
                self.audit.write = write
            self.assertEqual(self.status(task), TaskStatus.QUEUED if action == "stop" else TaskStatus.CANCELLED)
        self.assertFalse(runner.lock.held)

    def test_a_blocked_log_uses_up_nothing(self):
        """Waiting tasks, an approval and a one-time schedule all survive, and go on when the log works again."""
        self.add("write", Risk.WRITE, lambda args, ctx: ToolResult("done"))

        def model(messages, cancel):
            return calls(("write", {})) if messages[1]["content"] == "write" and messages[-1]["role"] == "user" else say("ok")
        with mock.patch("buddy.runner.LOG_RETRY", 0.2), mock.patch("buddy.runner.SCHEDULE_POLL", 0.1):
            runner = self.runner(FakeLLM(*[model] * 40))
            approved = self.task("write")
            self.ended(approved, TaskStatus.WAITING_APPROVAL)
            blocked = mock.Mock(side_effect=OSError("held by another program"))
            write, self.audit.write = self.audit.write, blocked
            self.store.decide_approval(self.store.list_approvals()[0].id, ApprovalStatus.APPROVED, "user")
            tasks = [self.task(f"task {number}") for number in range(5)]
            until(lambda: runner.status()["log_problem"])
            item = self.store.add_schedule("", "report", self.folder, "once", "2020-01-01T00:00", next_run_at=1577836800.0)
            time.sleep(1.5)
            self.assertEqual(self.store.count_tasks().get("failed", 0), 0)
            self.assertEqual(self.store.calls(approved.id)[0].state, CallState.APPROVED)
            self.assertIsNotNone(self.store.get_schedule(item.id).next_run_at)
            self.assertLess(blocked.call_count, 60)
            self.audit.write = write
            for task in (approved, *tasks):
                self.ended(task)
            until(lambda: self.store.get_schedule(item.id).next_run_at is None)
            self.assertIsNone(runner.status()["log_problem"])
        self.assertEqual(len(self.store.list_approvals(None)), 1)

    def test_read_only_trash_goes_and_links_stay(self):
        runner = self.runner(FakeLLM(), start=False)
        runner.retention_days = 1
        trash = self.config.data_dir / "trash" / "20200101-000000-0a0b0c0d"
        (trash / "item").mkdir(parents=True)
        for path in (trash / "item" / "a.txt", trash / "record.json"):
            path.write_text("x")
            path.chmod(0o444)
        runner.remove_old_data(time.time())
        self.assertFalse(trash.exists())

        elsewhere = self.folder / "elsewhere"
        for place, name in (("outputs", "0123456789abcdef"), ("trash", "20200101-000000-0a0b0c0d")):
            with contextlib.suppress(OSError):
                (self.config.data_dir / place).rmdir()
            (elsewhere / place / name).mkdir(parents=True)
            (elsewhere / place / name / "precious.txt").write_text("x")
            subprocess.run(["cmd", "/c", "mklink", "/J", str(self.config.data_dir / place), str(elsewhere / place)], check=True,
                           capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
            self.addCleanup(os.rmdir, self.config.data_dir / place)
        runner.remove_old_data(time.time())
        self.assertEqual(len(list(elsewhere.rglob("precious.txt"))), 2)
        self.assertEqual(str(self.audit.lines).count("is a link"), 2)
        self.expected_problems = 2

    def junction(self, place, target):
        subprocess.run(["cmd", "/c", "mklink", "/J", str(place), str(target)], check=True, capture_output=True,
                       creationflags=subprocess.CREATE_NO_WINDOW)

    def test_links_that_go_in_circles(self):
        """Two deleted packages that link to each other, as some package managers make them, and a link to the outside."""
        runner = self.runner(FakeLLM(), start=False)
        runner.retention_days = 1
        item, outside = self.config.data_dir / "trash" / "20200101-000000-0a0b0c0d", self.folder / "outside"
        for folder in (item / "one", item / "two", outside):
            folder.mkdir(parents=True)
            (folder / "file.txt").write_text("x" * 1000)
        self.junction(item / "one" / "two", item / "two")
        self.junction(item / "two" / "one", item / "one")
        self.junction(item / "up", item)
        self.junction(item / "out", outside)
        with mock.patch("buddy.runner.USAGE_SECONDS", 60.0):  # the sum says whether a link was followed
            usage = runner.data_usage()
        self.assertTrue(2000 <= usage["trash"] < 3000, usage)
        self.assertNotIn("partial", usage)
        runner.remove_old_data(time.time())
        self.assertFalse(item.exists())
        self.assertEqual((outside / "file.txt").read_text(), "x" * 1000)

    def test_counting_a_lot_of_data_ends_in_time(self):
        runner = self.runner(FakeLLM(), start=False)
        folder = self.config.data_dir / "trash" / "20200101-000000-0a0b0c0d"
        folder.mkdir(parents=True)
        for number in range(300):
            (folder / f"{number}.txt").write_text("x")
        self.assertGreaterEqual(runner.data_usage()["trash"], 300)
        with mock.patch("buddy.runner.USAGE_SECONDS", 0.0):
            usage = runner.data_usage()
        self.assertEqual(usage["partial"], 1)
        self.assertLess(usage["trash"], 300)

    def test_a_clock_that_jumps_deletes_nothing(self):
        runner = self.runner(FakeLLM(), start=False)
        runner.retention_days = 30
        removed = []
        runner.remove_old_data = removed.append
        day, wall, steady = 86400.0, 1_900_000_000.0, 1000.0

        def tick(later, jump=0.0):
            nonlocal wall, steady
            wall, steady = wall + later + jump, steady + later
            before = len(removed)
            runner._clean_up(wall, steady)
            return len(removed) > before

        tick(0)
        self.assertTrue(tick(2 * day))
        self.assertTrue(tick(3700))
        self.assertFalse(tick(3700, jump=400 * day))
        self.assertFalse(tick(day))
        self.assertFalse(tick(day, jump=-400 * day))  # corrected again
        self.assertFalse(tick(6 * day))
        self.assertTrue(tick(2 * day))
        # The jump may also come while Buddy is not running.
        runner = self.runner(FakeLLM(), start=False)
        runner.retention_days = 30
        runner.remove_old_data = removed.append
        self.assertFalse(tick(60, jump=400 * day))
        self.assertEqual([tick(day) for _ in range(8)], [False] * 6 + [True] * 2)

    def test_the_user_deletes_tasks_with_their_outputs(self):
        one, two, three, busy = (self.task(name) for name in ("one", "two", "three", "busy"))
        for task in (one, two, three, busy):
            (self.config.data_dir / "outputs" / task.id).mkdir(parents=True)
            (self.config.data_dir / "outputs" / task.id / "x.txt").write_text("output")
        for task in (one, two):
            self.store.set_task_status(task.id, TaskStatus.DONE)
        trash = self.config.data_dir / "trash" / "20200101-000000-0a0b0c0d"
        trash.mkdir(parents=True)
        runner = self.runner(FakeLLM(), start=False)

        def left():
            return {path.name for path in (self.config.data_dir / "outputs").iterdir()}

        self.assertEqual((runner.delete_task(one.id), left()), (1, {two.id, three.id, busy.id}))
        asked = time.time()
        time.sleep(0.05)
        self.store.set_task_status(three.id, TaskStatus.DONE)  # it ended while the question was open
        self.assertEqual((runner.delete_finished_tasks(asked), left()), (1, {three.id, busy.id}))
        self.assertTrue(trash.exists())

    def test_old_data_goes_only_when_asked(self):
        old, fresh = self.task("old"), self.task("fresh")
        for task in (old, fresh):
            self.store.set_task_status(task.id, TaskStatus.DONE)
            (self.config.data_dir / "outputs" / task.id).mkdir(parents=True)
            (self.config.data_dir / "outputs" / task.id / "x.txt").write_text("output")
        with self.store._tx() as con:
            con.execute("UPDATE tasks SET finished_at=? WHERE id=?", (time.time() - 40 * 86400, old.id))
        trash = self.config.data_dir / "trash"
        for name in ("20200101-000000-0a0b0c0d", time.strftime("%Y%m%d-%H%M%S") + "-0a0b0c0d", "not made by Buddy"):
            (trash / name).mkdir(parents=True)
            (trash / name / "a.txt").write_text("x")
        kept = self.config.data_dir / "audit" / "2020-01-01.jsonl"
        kept.parent.mkdir()
        kept.write_text("line")
        runner = self.runner(FakeLLM(), start=False)
        runner.remove_old_data(time.time())
        self.assertIsNotNone(self.store.get_task(old.id))  # 0 days, the default, keeps everything
        runner.retention_days = 30
        runner.remove_old_data(time.time())
        self.assertIsNone(self.store.get_task(old.id))
        self.assertEqual([path.name for path in (self.config.data_dir / "outputs").iterdir()], [fresh.id])
        self.assertEqual(len(list(trash.iterdir())), 2)
        self.assertTrue(kept.exists())
        usage = runner.data_usage()
        self.assertEqual(usage["outputs"], 6)
        self.assertGreater(usage["database"], 1000)
        self.assertEqual(usage["total"], sum(value for name, value in usage.items() if name != "total"))

    def test_stop_all_and_resume(self):
        started = threading.Event()

        def slow(args, ctx):
            started.set()
            ctx.cancel.wait(20)
            return ToolResult("stopped", is_error=True)
        self.add("slow", Risk.WRITE, slow)
        self.store.add_rule("slow", "any", "")
        self.config = replace(self.config, workers=1)
        runner = self.runner(FakeLLM(calls(("slow", {})), say("ok")))
        running, queued = self.task(), self.task()
        self.assertTrue(started.wait(60))
        runner.stop_all()
        self.ended(running, TaskStatus.CANCELLED)
        self.assertGreaterEqual(self.processes.killed, 1)
        time.sleep(1.3)
        self.assertEqual(self.status(queued), TaskStatus.QUEUED)
        self.assertTrue(runner.stop(60))
        again = self.runner(FakeLLM(say("ok")))
        self.assertTrue(again.status()["paused"])
        time.sleep(0.3)
        self.assertEqual(self.status(queued), TaskStatus.QUEUED)
        again.resume()
        self.ended(queued)

    def test_stop_all_races_the_workers(self):
        """No task may be left running, whatever moment the button is pressed at."""
        self.add("slow", Risk.WRITE, lambda args, ctx: ctx.cancel.wait(20) and ToolResult("stopped"))
        self.store.add_rule("slow", "any", "")
        runner = self.runner(FakeLLM(*[lambda m, c: calls(("slow", {}))] * 200))
        for number in range(8):
            tasks = [self.task() for _ in range(3)]
            runner.wake()
            time.sleep(0.004 * number)
            runner.stop_all()
            until(lambda: not runner.status()["running"])
            for task in tasks:
                self.assertIn(self.status(task), (TaskStatus.CANCELLED, TaskStatus.QUEUED))
                self.store.request_cancel(task.id)
            runner.resume()

    def test_stopping_buddy_keeps_the_work(self):
        started = threading.Event()

        def slow(args, ctx):
            started.set()
            ctx.cancel.wait(20)
            return ToolResult("stopped", is_error=True)
        self.add("slow", Risk.READ, slow)
        runner = self.runner(FakeLLM(calls(("slow", {}))))
        task = self.task()
        self.assertTrue(started.wait(60))
        self.assertTrue(runner.stop(10))
        self.assertEqual(self.status(task), TaskStatus.QUEUED)
        self.add("slow", Risk.READ, lambda args, ctx: ToolResult("full"))
        self.runner(FakeLLM(say("ok")))
        self.ended(task)

    def test_recovery_at_start(self):
        read, cancelled = self.task(), self.task()
        for task in (read, cancelled):
            self.store.claim_next_task()
        (call,) = self.store.append_assistant(read.id, "", [ToolCallRequest("a", "write", "{}")], {})
        self.store.set_call_state(call.id, CallState.RUNNING, risk=Risk.WRITE)
        self.store.request_cancel(cancelled.id)
        self.add("write", Risk.WRITE, lambda args, ctx: ToolResult("x"))
        self.runner(FakeLLM())
        self.ended(read, TaskStatus.WAITING_APPROVAL)
        self.assertEqual(self.status(cancelled), TaskStatus.CANCELLED)


class LockTests(RunnerCase):
    def test_one_per_folder(self):
        runner = self.runner(FakeLLM())
        with self.assertRaises(AlreadyRunning):
            self.runner(FakeLLM())
        self.assertTrue(runner.stop(60))
        self.runner(FakeLLM())

    def test_the_lock_of_a_killed_process_is_free(self):
        code = ("import sys, time; sys.path.insert(0, sys.argv[2])\n"
                "from pathlib import Path; from buddy.runner import InstanceLock\n"
                "lock = InstanceLock(Path(sys.argv[1])); lock.acquire(); lock.write_info(url='x'); print('held', flush=True)\n"
                "time.sleep(60)")
        child = subprocess.Popen([sys.executable, "-c", code, str(self.config.data_dir), str(ROOT)], text=True,
                                 stdout=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW)
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.kill)
        self.assertEqual(child.stdout.readline().strip(), "held")
        lock = InstanceLock(self.config.data_dir)
        with self.assertRaises(AlreadyRunning):
            lock.acquire()
        self.assertEqual(lock.read_info()["url"], "x")
        child.kill()
        child.wait(10)
        until(lambda: self.takes(lock))
        self.assertEqual(lock.read_info(), {})
        lock.release()

    @staticmethod
    def takes(lock):
        try:
            lock.acquire()
        except AlreadyRunning:
            return False
        return True


class ScheduleTests(RunnerCase):
    def test_the_search_index_never_holds_up_a_schedule(self):
        self.store.finder.catch_up = mock.Mock(side_effect=sqlite3.DatabaseError("database disk image is malformed"))
        runner = self.runner(FakeLLM(say("ok")))
        item = self.store.add_schedule("", "report", self.folder, "once", "2020-01-01T00:00", next_run_at=1577836800.0)
        runner.wake()
        until(lambda: self.store.get_schedule(item.id).next_run_at is None)
        self.assertTrue(runner.stop(60))
        self.audit.lines.clear()

    def test_a_missed_schedule_runs_once(self):
        item = self.store.add_schedule("Hourly", "report", self.folder, "interval", "3600",
                                       next_run_at=time.time() - 10 * 3600 - 5)
        self.runner(FakeLLM(*[say("ok")] * 5))
        until(lambda: any(task.status.terminal for task in self.store.list_tasks()))
        time.sleep(0.5)
        self.assertEqual(len(self.store.list_tasks()), 1)
        left = self.store.get_schedule(item.id).next_run_at - time.time()
        self.assertTrue(3500 < left <= 3600, left)

    def test_does_not_start_again_while_unfinished(self):
        runner = self.runner(FakeLLM(), start=False)
        item = self.store.add_schedule("", "report", self.folder, "interval", "60", next_run_at=time.time() - 1)
        (task,) = runner.fire_due(time.time())
        self.store.update_schedule(item.id, next_run_at=time.time() - 1)
        self.assertEqual(runner.fire_due(time.time()), [])
        self.store.request_cancel(task.id)
        self.assertEqual(len(runner.fire_due(time.time())), 1)

    def test_once_then_off(self):
        runner = self.runner(FakeLLM(), start=False)
        item = self.store.add_schedule("", "report", self.folder, "once", "2020-01-01T00:00", next_run_at=1577836800.0)
        self.assertEqual(len(runner.fire_due(time.time())), 1)
        self.assertFalse(self.store.get_schedule(item.id).enabled)

    def test_paused_buddy_fires_nothing(self):
        self.store.set_setting("runner.paused", True)
        self.store.add_schedule("", "report", self.folder, "interval", "60", next_run_at=time.time() - 1)
        self.runner(FakeLLM())
        time.sleep(0.4)
        self.assertEqual(self.store.list_tasks(), [])

    def test_times_are_corrected_after_the_clock_was_wrong(self):
        runner = self.runner(FakeLLM(), start=False)
        far = time.time() + 90 * 86400
        interval = self.store.add_schedule("", "a", self.folder, "interval", "3600", next_run_at=far)
        cron = self.store.add_schedule("", "b", self.folder, "cron", "0 9 * * *", next_run_at=far)
        soon = self.store.add_schedule("", "c", self.folder, "interval", "3600", next_run_at=time.time() + 100)
        runner._correct_times(time.time())
        self.assertLess(self.store.get_schedule(interval.id).next_run_at, time.time() + 3601)
        self.assertLess(self.store.get_schedule(cron.id).next_run_at, time.time() + 90000)
        self.assertEqual(self.store.get_schedule(soon.id).next_run_at, soon.next_run_at)


class AppTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(os.path.realpath(tempfile.mkdtemp(prefix="buddy-app-")))
        self.addCleanup(remove_folder, self.folder)
        self.work = self.folder / "work"
        self.work.mkdir()
        self.path = self.folder / "data" / "config.toml"

    def write(self, base_url="http://127.0.0.1:1/v1"):
        key = self.folder / "key.txt"
        key.write_text(FAKE_KEY)
        return write_config(self.path, {
            "api": {"base_url": base_url, "model": "fake-model", "key_file": str(key), "max_retries": 0},
            "files": {"allowed": [str(self.work)]}, "browser": {"enabled": False}, "web": {"port": 0}})

    def run_command(self, *argv, typed=()):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
                mock.patch("builtins.input", side_effect=[*typed, EOFError()]):
            code = command.main(["--config", str(self.path), *argv])
        return code, out.getvalue()

    def test_the_icon_beside_the_clock_lives_as_long_as_buddy(self):
        from buddy.app import build_app
        from buddy.web import corner, launch

        happened = []

        class Icon:
            def __init__(self, on_open, on_stop, on_quit, on_error=None):
                self.on_open, self.on_quit = on_open, on_quit
                happened.append(self)

            def start(self):
                return True

            def update(self, *state):
                pass

            notify = update

            def close(self):
                with contextlib.suppress(OSError):
                    socket.create_connection(("127.0.0.1", self.port), timeout=30).close()
                    happened.append("closed while the page still answers")

        self.write()
        with mock.patch.object(corner.Corner.__init__, "__kwdefaults__", {**corner.Corner.__init__.__kwdefaults__, "make": Icon}):
            app = build_app(load_config(self.path))
            app.store.set_setting(corner.ICON_KEY, True)
            app.start()
            try:
                icon, = happened
                icon.port = app.server.port
                self.check_clicks(app, icon, launch)
                icon.on_quit()
                self.assertEqual(app.wait(), "stop")
            finally:
                app.stop()
        self.assertEqual(happened[1:], ["closed while the page still answers"])

    def check_clicks(self, app, icon, launch):
        """H1: each click opens a window, also after Buddy has opened its own at the start, but never a flood of them."""
        started, now = [], [1000.0]
        with mock.patch.dict(os.environ), mock.patch.object(launch, "_start", started.append), mock.patch.object(launch, "_open_default", side_effect=AssertionError), \
                mock.patch.object(launch, "find_browser", return_value=Path("C:/none/browser.exe")), mock.patch.object(launch, "_opened", False), \
                mock.patch.object(launch, "_times", []), mock.patch.object(launch, "time", mock.Mock(monotonic=lambda: now[0])):
            os.environ.pop(launch.NO_WINDOW, None)
            self.assertTrue(launch.open_window(app.open_url()))
            self.assertFalse(launch.open_window(app.open_url()), "Buddy itself opens only one")
            icon.on_open("a" * 16)
            self.assertEqual(len(started), 1, "a click right after it")
            now[0] += 4
            icon.on_open("a" * 16)
            self.assertRegex(started[1][1], r"^--app=http://[0-9a-f]{32}\.localhost:\d+/#open=[\w-]+&to=/tasks/a{16}$")
            for _ in range(30):
                icon.on_open(None)  # somebody hammers on the icon
            self.assertEqual(len(started), 2)
            for _ in range(12):
                now[0] += 4
                icon.on_open(None)
            self.assertEqual(len(started), 10, "ten in a minute")
            log = "".join(path.read_text("utf-8") for path in (app.config.data_dir / "audit").glob("*.jsonl"))
            self.assertIn("Too many windows in one minute", log)
            self.assertNotIn("No browser could be opened", log)
            now[0] += 61
            icon.on_open(None)
            self.assertEqual(len(started), 11, "a minute later it works again")

    def test_task_with_approval_through_everything(self):
        with FakeAPI([tool_call("write_file", {"path": "a.txt", "content": "hello"}), "I wrote it."]) as api:
            self.write(api.base_url)
            code, out = self.run_command("task", "Write a file", typed=["maybe", "y"])
        self.assertEqual(code, 0, out)
        self.assertEqual((self.work / "a.txt").read_text(), "hello")
        self.assertIn("I wrote it.", out)
        self.assertIn("a.txt", out)
        code, out = self.run_command("verify-log")
        self.assertEqual(code, 0, out)

    def test_question_rule_and_children_with_the_real_tools(self):
        program = [sys.executable, "tool.py"]
        (self.work / "tool.py").write_text("import sys; print('ran', sys.argv[1:])")

        def answer(request):
            messages = request["messages"]
            results = [str(message["content"]) for message in messages if message["role"] == "tool"]
            prompt = str(messages[1]["content"])
            if prompt.startswith("Part"):
                return f"{prompt} is finished"
            steps = [
                tool_call("ask_user", {"question": "Which colour?"}),
                tool_call("run_command", {"argv": [*program, "one"]}),
                tool_call("run_command", {"argv": [*program, "one"]}),
                tool_call("run_subtasks", {"tasks": [{"prompt": "Part A"}, {"prompt": "Part B"}]}),
            ]
            return steps[len(results)] if len(results) < len(steps) else "\n".join(results)

        with FakeAPI(answer) as api:
            self.write(api.base_url)
            code, out = self.run_command("task", "Do the whole thing", typed=["blue", "1", "y"])
        self.assertEqual(code, 0, out)
        self.assertIn("The user answered:\nblue", out)
        self.assertEqual(out.count("ran ['one']"), 2, out)
        self.assertIn("exactly this command", out)
        lines = "".join(path.read_text(encoding="utf-8") for path in (self.path.parent / "audit").glob("*.jsonl"))
        self.assertIn('"by": "terminal"', lines.replace('":"', '": "'))
        self.assertIn('"kind": "rule"', lines.replace('":"', '": "'))
        self.assertIn("Part A is finished", out)
        self.assertIn("Part B is finished", out)

    def test_task_that_nobody_answers_stays(self):
        with FakeAPI([tool_call("write_file", {"path": "a.txt", "content": "hello"})]) as api:
            config = self.write(api.base_url)
            code, out = self.run_command("task", "Write a file")
        self.assertEqual(code, command.EXIT_WAITING, out)
        self.assertFalse((self.work / "a.txt").exists())
        store = Store(config.data_dir / "buddy.db")
        self.addCleanup(store.close)
        self.assertEqual(store.list_tasks()[0].status, TaskStatus.WAITING_APPROVAL)

    def test_init(self):
        self.path.parent.mkdir()
        self.assertEqual(self.run_command("init")[0], 0)
        config = load_config(self.path)
        self.assertEqual((config.ready, config.web.port, config.limits), (False, 8765, Limits()))
        self.assertEqual(self.run_command("init")[0], 1)

    def test_bad_config_is_a_message(self):
        self.path.parent.mkdir()
        self.path.write_text("colour = 5")
        code, out = self.run_command("task", "x")
        self.assertEqual(code, 1)
        self.assertIn("colour", out)

    def test_set_password(self):
        config = self.write()
        with mock.patch("getpass.getpass", side_effect=["a long enough phrase", "different"]):
            self.assertEqual(self.run_command("set-password")[0], 1)
        with mock.patch("getpass.getpass", return_value="a long enough phrase"):
            self.assertEqual(self.run_command("set-password")[0], 0)
        with mock.patch("getpass.getpass", return_value="x"):
            self.assertEqual(self.run_command("set-password")[0], 1)
        store = Store(config.data_dir / "buddy.db")
        self.addCleanup(store.close)
        self.assertNotIn("a long enough", json.dumps([list(map(str, row)) for row in store._con().execute(
            "SELECT * FROM settings")]))

    def test_start_twice_opens_the_page_once_each(self):
        """The first start runs in a thread. The second only opens the page. Then a restart opens nothing."""
        config = self.write()
        opened, apps, build = [], [], build_app

        def remember(*args, **options):
            apps.append(build(*args, **options))
            return apps[-1]

        with mock.patch("buddy.web.launch.open_window", side_effect=lambda url: opened.append(url) or True), \
                mock.patch("buddy.app.build_app", side_effect=remember):
            codes = []
            first = threading.Thread(target=lambda: codes.append(command.serve(config, window=True)))
            first.start()
            self.addCleanup(first.join, 20)
            self.addCleanup(lambda: apps[-1].request_stop())
            until(lambda: opened)
            self.assertIn("#open=", opened[0])
            self.assertEqual(command.serve(config, window=True), 0)
            self.assertEqual(len(opened), 2)
            url, _, token = opened[1].partition("#open=")
            auth, origin = apps[0].server.auth, url[:-1]
            # Both windows get in at once, in any order, each with its own link.
            for link in (token, opened[0].partition("#open=")[2]):
                auth.open_link(link, "127.0.0.1", origin)
                with self.assertRaises(AuthError):
                    auth.open_link(link, "127.0.0.1", origin)
            self.assertNotIn(token, json.dumps(apps[0].store.get_setting("web.links")))
            self.assertTrue(running_page(config).startswith(url + "#open="))
            with urllib.request.urlopen(apps[0].server.url, timeout=10) as answer:
                self.assertEqual(answer.status, 200)

            apps[0].request_restart()
            until(lambda: len(apps) == 2 and apps[1].server is not None)
            until(lambda: running_page(config))
            time.sleep(0.5)
            self.assertEqual(len(opened), 2)
            apps[1].request_stop()
            first.join(20)
            self.assertEqual(codes, [0])
        self.assertIsNone(running_page(config))

    def test_quit_ends_buddy_without_a_restart(self):
        config = self.write()
        opened, given = [], {}
        from buddy.web import server
        make = server.create_server

        def create(*args, quit=None, **options):
            given.update(quit=quit)
            return make(*args, quit=quit, **options)

        with mock.patch("buddy.web.launch.open_window", side_effect=lambda url: opened.append(url) or True), \
                mock.patch("buddy.web.server.create_server", create):
            codes = []
            first = threading.Thread(target=lambda: codes.append(command.serve(config, window=True)))
            first.start()
            until(lambda: opened)
            given["quit"]()
            first.join(20)
        self.assertEqual((codes, len(opened)), ([0], 1))
        self.assertIsNone(running_page(config))

    def test_every_start_signs_in_and_reset_leads_to_the_password(self):
        """At a fresh start and with a running Buddy, with and without a password."""
        from buddy.web.auth import set_password
        config = self.write()
        store = Store(config.data_dir / "buddy.db")
        self.addCleanup(store.close)
        opened, apps, start = [], [], App.start
        with mock.patch("buddy.web.launch.open_window", side_effect=lambda url: opened.append(url) or True), \
                mock.patch.object(App, "start", lambda app: apps.append(app) or start(app)):
            first = threading.Thread(target=command.serve, args=(config, True, True))
            first.start()
            self.addCleanup(first.join, 20)
            self.addCleanup(lambda: apps[0].request_stop())
            until(lambda: opened)
            self.assertEqual(command.serve(config, True, True), 0)
            self.assertEqual(command.serve(config, True), 0)
            set_password(store, "a long enough phrase")
            self.assertEqual(command.serve(config, True, True), 0)
            self.assertEqual(command.serve(config, True), 0)
        self.assertEqual([url.partition("#")[2].partition("=")[0] for url in opened], ["password", "password", "open", "password", "open"])
        tokens = [url.partition("=")[2] for url in opened]
        works = []
        for token in tokens:
            try:
                works.append(bool(apps[0].server.auth.open_link(token, "127.0.0.1", apps[0].server.home[:-1])))
            except AuthError:
                works.append(False)
        self.assertEqual(works, [False, False, False, True, True], "a new password ends the links from before it")
        log = "".join(path.read_text(encoding="utf-8") for path in (config.data_dir / "audit").glob("*.jsonl"))
        self.assertIn('"open_link"', log)
        self.assertFalse([token for token in tokens if token in log])

    def test_the_link_is_printed_for_a_person_only(self):
        """Output that is kept, by the launcher for example, must not hold a link that signs in."""
        config = self.write()
        for terminal, expected in ((True, True), (False, False)):
            said = []
            with mock.patch.object(command, "say", said.append), mock.patch.object(command, "_at_terminal", return_value=terminal):
                apps, start = [], App.start
                with mock.patch.object(App, "start", lambda app: apps.append(app) or start(app)):
                    run = threading.Thread(target=command.serve, args=(config, False))
                    run.start()
                    until(lambda: said)
                    apps[0].request_stop()
                    run.join(20)
            self.assertEqual("#open=" in said[0], expected, said[0])

    @staticmethod
    def free_port():
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            return probe.getsockname()[1]

    @contextlib.contextmanager
    def taken_port(self):
        with socket.socket() as taken:
            taken.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            taken.bind(("127.0.0.1", 0))
            taken.listen()
            yield taken.getsockname()[1]

    def start_with(self, **web):
        app = build_app(write_config(self.path, {
            "api": {"base_url": "http://127.0.0.1:1/v1", "model": "m"}, "files": {"allowed": [str(self.work)]},
            "browser": {"enabled": False}, "web": web}))
        self.addCleanup(app.stop)
        app.start()
        return app

    def test_wrong_web_settings_fall_back_to_this_computer_only(self):
        self.path.parent.mkdir()
        good = self.free_port()
        with mock.patch("buddy.app.HEALTHY_AFTER", 0.0), self.taken_port() as busy:
            app = self.start_with(port=good)
            app._look_after_versions()
            app.stop()
            app = self.start_with(port=busy)
            self.assertEqual(app.server.port, good)
            note = app.store.get_setting("web.fallback")
            self.assertEqual((note["wanted"]["port"], note["used"]["port"]), (busy, good))
            self.assertTrue(note["error"])
            app._look_after_versions()  # must not take the wrong settings for working ones
            app.stop()
            bad = self.folder / "bad.pem"
            bad.write_text("no certificate")
            # As if Buddy had last worked for the whole network. The user now wants something else.
            app = build_app(load_config(self.path))
            app.store.set_setting("web.last_working", {"host": "0.0.0.0", "port": good, "tls_cert": "a", "tls_key": "b"})
            app.stop()
            for host in ("127.0.0.1", "0.0.0.0"):
                app = self.start_with(host=host, port=self.free_port(), tls_cert=str(bad), tls_key=str(bad))
                self.assertEqual((app.server.host, app.server.port, app.server.scheme), ("127.0.0.1", good, "http"))
                self.assertEqual(app.store.get_setting("web.fallback")["used"]["host"], "127.0.0.1")
                app.stop()
            app = self.start_with(port=self.free_port())
            self.assertIsNone(app.store.get_setting("web.fallback"))

    def test_a_taken_port_at_the_first_start_uses_a_free_one(self):
        self.path.parent.mkdir()
        with self.taken_port() as busy:
            app = self.start_with(port=busy)
            self.assertNotEqual(app.server.port, busy)
            self.assertEqual(app.store.get_setting("web.fallback")["used"]["port"], app.server.port)
            self.assertEqual(running_page(load_config(self.path)).split("#")[0], app.server.home)

    def test_the_health_check_reaches_every_kind_of_address(self):
        """No port is opened to the network here: Windows Firewall would ask the user about it during a self-test."""
        self.path.parent.mkdir()
        app = self.start_with(port=0)
        self.assertTrue(app._works())  # the real page on 127.0.0.1
        real = app.server
        for family, own, address in ((socket.AF_INET, "127.0.0.1", ("0.0.0.0", None)),
                                     (socket.AF_INET6, "::1", ("::", None, 0, 0)), (socket.AF_INET6, "::1", ("::1", None, 0, 0))):
            with socket.socket(family) as listening:
                listening.bind((own, 0))
                listening.listen()
                port = listening.getsockname()[1]
                # What a server that listens everywhere gives as its address, with a port that answers on this PC only.
                app.server = mock.Mock(server_address=(address[0], port, *address[2:]))
                try:
                    with mock.patch("buddy.app.socket.create_connection", side_effect=socket.create_connection) as connect:
                        self.assertTrue(app._works(), address)
                    self.assertEqual(connect.call_args.args[0], (own, port))
                finally:
                    app.server = real

    def test_a_lasting_problem_is_logged_once(self):
        self.path.parent.mkdir()
        app = self.start_with(port=0)
        app.services["self_edit"] = mock.Mock(launcher_waits=mock.Mock(side_effect=OSError("no")))
        for _ in range(5):
            app._look_after_versions()
        log = "".join(path.read_text(encoding="utf-8") for path in (app.config.data_dir / "audit").glob("*.jsonl"))
        self.assertEqual(log.count('"where":"versions"'), 1)

    def test_an_update_waits_for_background_programs(self):
        self.path.parent.mkdir()
        app = self.start_with(port=0)
        app.services["self_edit"] = mock.Mock(launcher_waits=lambda: True, pending=lambda: object())
        program = mock.Mock(id="p1", command="server.exe", task_id="t", background=True, running=True)
        app.services["processes"] = mock.Mock(list=lambda: [program])
        app._look_after_versions()
        self.assertFalse(app._finished.is_set())
        self.assertFalse(app.runner.holding)  # a server may run for days, and other tasks must go on
        self.assertEqual(app.runner.status()["update_waits_for"], {
            "tasks": [], "programs": [{"id": "p1", "command": "server.exe", "task_id": "t"}]})
        program.running = False
        with mock.patch.object(app.runner, "_running_ids", return_value=["busy"]):
            app._look_after_versions()
            self.assertTrue(app.runner.holding)
            self.assertEqual(app.runner.status()["update_waits_for"], {"tasks": ["busy"], "programs": []})
        self.assertFalse(app._finished.is_set())
        app._look_after_versions()
        self.assertEqual(app.wait(), "restart")

    def test_the_health_report_is_tried_until_it_is_written(self):
        self.path.parent.mkdir()
        with mock.patch("buddy.app.HEALTHY_AFTER", 0.0):
            app = self.start_with(port=0)
            report = mock.Mock(side_effect=[PermissionError(13, "held"), PermissionError(13, "held"), None])
            app.services["self_edit"] = mock.Mock(report=report, launcher_waits=lambda: False)
            for _ in range(5):
                app._look_after_versions()
        self.assertEqual(report.call_count, 3)
        report.assert_called_with(healthy=True)

    def test_the_users_wish_to_quit_reaches_the_launcher(self):
        self.path.parent.mkdir()
        for asked in (False, True):
            app = self.start_with(port=0)
            own = app.services["self_edit"] = mock.Mock(asked_to_stop=lambda: asked, launcher_waits=lambda: False)
            if not asked:
                app.request_stop()
                own.report.assert_called_with(quit=True)
            self.assertEqual(app.wait(), "stop")
            self.assertTrue(app.quitting)
            app.stop()

    def test_the_launcher_learns_who_asked_for_a_restart(self):
        self.path.parent.mkdir()
        app = self.start_with(port=0)
        own = app.services["self_edit"] = mock.Mock(asked_to_stop=lambda: False, launcher_waits=lambda: False)
        app.server.api._restart()
        own.report.assert_called_with(restart="user")

    def test_quit_wins_over_a_restart(self):
        self.path.parent.mkdir()
        for order in (("request_restart", "request_stop"), ("request_stop", "request_restart")):
            app = self.start_with(port=0)
            for name in order:
                getattr(app, name)()
            self.assertEqual(app.wait(), "stop", order)
            app.stop()

    def test_quit_while_a_restart_is_on_its_way(self):
        config = self.write()
        builds, stop = [], App.stop

        def slow_stop(app, *given):
            app.request_stop()  # the button is pressed while Buddy closes for the restart
            return stop(app, *given)
        def build(*args, **options):
            builds.append(build_app(*args, **options))
            builds[-1].request_restart()
            return builds[-1]
        with mock.patch("buddy.web.launch.open_window", return_value=True), mock.patch.object(App, "stop", slow_stop), \
                mock.patch("buddy.app.build_app", build):
            self.assertEqual(command.serve(config, window=True), 0)
        self.assertEqual(len(builds), 1)

    def test_the_real_app_hides_the_key_and_shares_one_log(self):
        config = self.write()
        app = build_app(config)
        self.addCleanup(app.stop)
        task = app.store.create_task(f"use {FAKE_KEY}", self.work)
        self.assertEqual(task.prompt, "use [redacted]")
        self.assertIs(app.audit, app.runner.audit)
        self.assertIs(app.audit, app.runner.loop.audit)

    def test_first_start_runs_only_the_page(self):
        self.path.parent.mkdir()
        self.path.write_text("[web]\nport = 0\n")
        app = build_app(load_config(self.path))
        self.addCleanup(app.stop)
        app.start()
        self.assertFalse(app.runner.status()["started"])
        self.assertIn("#open=", app.open_url())
        self.assertTrue(app.store.get_setting("web.setup_open"))
        with self.assertRaises(AlreadyRunning):
            build_app(load_config(self.path)).start()
        self.assertIsInstance(app, App)

    def test_a_line_that_nobody_reads_does_not_end_buddy(self):
        """Python would otherwise raise, and end with code 120 because the line is still waiting."""
        code = "import sys; sys.path.insert(0, sys.argv[1]); import buddy.__main__ as c; c.say('one'); c.say('two'); " \
               "c.complain('three'); sys.exit(76)"
        read, write = os.pipe()
        os.close(read)
        try:
            ended = subprocess.run([sys.executable, "-c", code, str(ROOT)], stdin=subprocess.DEVNULL, stdout=write, stderr=write,
                                   creationflags=subprocess.CREATE_NO_WINDOW, timeout=60)
        finally:
            os.close(write)
        self.assertEqual(ended.returncode, 76)


if __name__ == "__main__":
    unittest.main()
