"""Kills a real Buddy process at chosen and at random moments, starts it again, and checks what happened.

``python tests/test_crash.py FOLDER POINT`` is the process that gets killed. POINT names the moment at which
it stops and waits for that, or "none".
"""

import json
import os
import random
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:  # as a helper process, this file starts by its path
    sys.path.insert(0, str(ROOT))

from buddy.audit import AuditLog
from buddy.config import Limits
from buddy.loop import AgentLoop
from buddy.policy import Policy
from buddy.runner import Runner
from buddy.store import Store
from buddy.tools.groups import tools as group_tools
from buddy.types import AskAgain, ApprovalKind, ApprovalStatus, CallState, Risk, Suspend, TaskStatus, ToolResult
from tests.test_store import remove_folder
from tests.test_loop import calls, make_config, make_tool, say

OPEN = (TaskStatus.QUEUED, TaskStatus.RUNNING)


# --- the process that is killed ---


class Child:
    def __init__(self, folder, point):
        self.folder, self.point = folder, point
        self.config = make_config(folder, limits=Limits(max_active_seconds=300), workers=3)
        self.store = Store(self.config.data_dir / "buddy.db")

    def reach(self, point):
        """At the chosen point: say so, then hold still until the kill comes."""
        if point == self.point:
            (self.folder / "reached").write_text(point)
            time.sleep(120)

    def effect(self, name, ctx):
        with open(self.folder / "effects.txt", "a", encoding="utf-8") as file:
            file.write(f"{name} {ctx.call_id}\n")
            file.flush()
            os.fsync(file.fileno())

    def tool(self, name):
        def run(args, ctx):
            self.reach(f"before {name}")
            self.effect(name, ctx)
            self.reach(f"during {name}")
            time.sleep(0.05)
            return ToolResult(f"{name} done")
        return run

    def click(self, args, ctx):
        """Its first card is out of date by the time it runs."""
        seen = self.folder / f"seen-{ctx.call_id}"
        if not seen.exists():
            seen.write_text("")
            return AskAgain("the price changed")
        return self.tool("click")(args, ctx)

    def split(self, args, ctx):
        ctx.store.create_children(ctx.task_id, ctx.call_id, [{"prompt": "write"}, {"prompt": "read write"}])
        self.reach("during split")
        return Suspend(TaskStatus.WAITING_CHILDREN)

    def complete(self, messages, tools, cancel, task_id):
        """A model without memory: it works through the words of the task, one per result it has seen."""
        buddy = self.store.groups.of_task(task_id)
        if buddy is not None:
            reply = self.speak(buddy.name, messages)
            self.reach("model replied")
            return reply
        steps = str(messages[1]["content"]).split("\n\n")[0].split()  # the rest is what the user wrote later
        done = sum(message["role"] == "tool" for message in messages)
        reply = calls((steps[done], {"n": done})) if done < len(steps) else say("finished")
        self.reach("model replied")
        return reply

    @staticmethod
    def speak(name, messages):
        """Ada, the lead, asks Bob and Cem about each wish of the user. Bob asks Cem first. Then all of them reply."""
        news = max(index for index, message in enumerate(messages) if message["role"] == "user")
        text, said = json.dumps(messages[news]["content"]), len(messages) - news - 1
        wish = "from the user to you" in text
        if said == 0 and (name == "Ada" and wish or name == "Bob" and "from Ada to you" in text and "from Cem" not in text):
            return calls(("say_to_group", {"text": f"{name} asks", "to": ["Bob", "Cem"] if name == "Ada" else ["Cem"]}))
        return say(f"{name} is done")

    def wrap(self, method, point, when=lambda *args: True):
        original = getattr(self.store, method)

        def wrapped(*args, **options):
            if when(*args):
                self.reach(point)
            return original(*args, **options)
        setattr(self.store, method, wrapped)

    def turns_wait(self):
        return self.store._con().execute("SELECT 1 FROM group_turns t JOIN buddy_groups g ON g.id=t.group_id"
                                         " WHERE t.state<>'done' AND g.state='active'").fetchone()

    def main(self):
        tools = {tool.name: tool for tool in (
            make_tool("read", Risk.READ, self.tool("read")),
            make_tool("write", Risk.WRITE, self.tool("write")),
            make_tool("click", Risk.EXTERNAL, self.click),
            make_tool("split", Risk.READ, self.split, resume=lambda args, ctx: ToolResult("collected")),
            *(tool for tool in group_tools(self.config) if tool.name == "say_to_group"),
        )}
        self.wrap("_add_turn_input", "inside handing over", lambda con, task_id: True)
        self.wrap("finish_call", "tool finished")
        self.wrap("create_approval", "about to ask again",
                  lambda task_id, call_id, *rest: self.store.get_call(call_id).state is CallState.RUNNING)
        self.wrap("_event", "inside asking again", lambda con, task_id, kind, payload: kind == "approval" and con.execute(
            "SELECT COUNT(*) FROM approvals WHERE call_id=?", (payload["call_id"],)).fetchone()[0] == 2)
        self.wrap("set_call_state", "approved", lambda call_id, state, *rest: state is CallState.RUNNING)
        self.wrap("_insert_message", "inside the transaction", lambda con, task, role, *rest: role == "tool")
        self.wrap("_event", "inside reading a message", lambda con, task_id, kind, payload:
                  kind == "input" and payload["state"] == "read")
        self.wrap("_read_inputs", "about to read a message", lambda con, task_id: con.execute(
            "SELECT 1 FROM user_input WHERE task_id=? AND seq IS NULL", (task_id,)).fetchone())
        audit = AuditLog(self.config)
        loop = AgentLoop(self.config, self.store, audit, self, tools, Policy(self.store), {})
        runner = Runner(self.config, self.store, audit, loop, {})
        runner.start()
        while self.store.list_tasks(OPEN) or runner.status()["running"] or self.turns_wait():
            for task_id in runner.status()["running"]:
                loop.interrupt(task_id)  # the test marks messages as urgent, but cannot reach into this process
            time.sleep(0.02)
        runner.stop(10)


# --- the tests ---


class CrashCase(unittest.TestCase):
    def setUp(self):
        self.folder = Path(os.path.realpath(tempfile.mkdtemp(prefix="buddy-crash-")))
        self.addCleanup(remove_folder, self.folder)
        self.config = make_config(self.folder)
        self.store = Store(self.config.data_dir / "buddy.db")
        self.addCleanup(self.store.close)

    def start(self, point="none"):
        child = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), str(self.folder), point], cwd=self.folder,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                 creationflags=subprocess.CREATE_NO_WINDOW)
        self.addCleanup(child.stdout.close)
        self.addCleanup(self.kill, child)
        return child

    @staticmethod
    def kill(child):
        if child.poll() is None:
            child.kill()  # TerminateProcess: no handler, no "finally", no flush
        child.wait(20)

    def crash_at(self, point):
        child, reached = self.start(point), self.folder / "reached"
        end = time.monotonic() + 30
        while not reached.exists():
            self.assertIsNone(child.poll(), "The child ended early: " + (child.stdout.read() if child.poll() is not None else ""))
            self.assertLess(time.monotonic(), end, f"{point} was never reached")
            time.sleep(0.01)
        self.kill(child)
        reached.unlink()

    def run_to_rest(self):
        """Start Buddy again and let it work until every task has ended or waits."""
        child = self.start()
        output, _ = child.communicate(timeout=60)
        self.assertEqual(child.returncode, 0, output)

    def task(self, words, rule=False):
        if rule:
            self.store.add_rule("write", "any", "")
        return self.store.create_task(words, self.folder / "work")

    def effects(self):
        path = self.folder / "effects.txt"
        return [line.split()[0] for line in path.read_text().splitlines()] if path.exists() else []

    def status(self, task):
        return self.store.get_task(task.id).status

    def the_approval(self, kind):
        (approval,) = self.store.list_approvals()
        self.assertEqual(approval.kind, kind)
        return approval

    def decide(self, kind, status=ApprovalStatus.APPROVED):
        self.store.decide_approval(self.the_approval(kind).id, status, "user")

    def check_history(self, task):
        """One result for each call, in order, and nothing doubled."""
        waiting = []
        for message in self.store.messages(task.id):
            if message.role == "tool":
                self.assertEqual(message.tool_call_id, waiting.pop(0))
            else:
                self.assertEqual(waiting, [])
                waiting = [call["id"] for call in message.tool_calls or []]
        self.assertEqual(waiting, [])


class PointTests(CrashCase):
    def test_the_helper_needs_neither_the_current_folder_nor_pythonpath(self):
        """An embeddable Python, as on an installed PC, ignores both. ``-I`` does the same here."""
        self.task("read")
        done = subprocess.run([sys.executable, "-I", str(Path(__file__).resolve()), str(self.folder), "none"], cwd=self.folder,
                              capture_output=True, text=True, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual((done.returncode, self.effects()), (0, ["read"]), done.stderr)

    def test_during_a_read(self):
        task = self.task("read")
        self.crash_at("during read")
        self.assertEqual(self.status(task), TaskStatus.RUNNING)
        self.run_to_rest()
        self.assertEqual((self.status(task), self.effects()), (TaskStatus.DONE, ["read", "read"]))
        self.assertEqual(self.store.list_approvals(None), [])
        self.check_history(task)

    def test_during_a_write_then_approve(self):
        task = self.task("write", rule=True)
        self.crash_at("during write")
        self.run_to_rest()
        self.assertEqual((self.status(task), self.effects()), (TaskStatus.WAITING_APPROVAL, ["write"]))
        self.decide(ApprovalKind.RECOVERY)
        self.run_to_rest()
        self.assertEqual((self.status(task), self.effects()), (TaskStatus.DONE, ["write", "write"]))
        self.check_history(task)

    def test_during_a_write_then_deny(self):
        task = self.task("write", rule=True)
        self.crash_at("during write")
        self.run_to_rest()
        self.decide(ApprovalKind.RECOVERY, ApprovalStatus.DENIED)
        self.run_to_rest()
        self.assertEqual((self.status(task), self.effects()), (TaskStatus.DONE, ["write"]))
        self.assertIn("outcome is unknown", str(self.store.messages(task.id)[2].content))
        self.check_history(task)

    def test_during_an_approved_write_and_again_during_its_repeat(self):
        task = self.task("write")
        self.run_to_rest()
        self.decide(ApprovalKind.ACTION)
        for count in (1, 2):
            self.crash_at("during write")
            self.run_to_rest()
            self.assertEqual(self.effects(), ["write"] * count)
            self.decide(ApprovalKind.RECOVERY)
        self.run_to_rest()
        self.assertEqual((self.status(task), len(self.effects())), (TaskStatus.DONE, 3))

    def test_while_waiting_for_an_approval(self):
        task = self.task("write")
        self.task("read")
        child = self.start("during read")  # keeps the process alive after the first task has parked
        end = time.monotonic() + 30
        while self.status(task) is not TaskStatus.WAITING_APPROVAL and time.monotonic() < end:
            time.sleep(0.01)
        before = self.the_approval(ApprovalKind.ACTION)
        self.kill(child)
        self.run_to_rest()
        self.assertEqual(self.the_approval(ApprovalKind.ACTION), before)
        self.assertNotIn("write", self.effects())
        self.decide(ApprovalKind.ACTION)
        self.run_to_rest()
        self.assertEqual((self.status(task), self.effects().count("write")), (TaskStatus.DONE, 1))

    def test_between_the_approval_and_the_run(self):
        task = self.task("write")
        self.run_to_rest()
        self.decide(ApprovalKind.ACTION)
        self.crash_at("approved")
        self.assertEqual(self.effects(), [])
        self.run_to_rest()
        self.assertEqual((self.status(task), self.effects()), (TaskStatus.DONE, ["write"]))
        self.assertEqual(len(self.store.list_approvals(None)), 1)

    def test_between_start_and_effect(self):
        """Buddy cannot know that nothing happened yet, so it must ask."""
        task = self.task("write", rule=True)
        self.crash_at("before write")
        self.run_to_rest()
        self.assertEqual((self.status(task), self.effects()), (TaskStatus.WAITING_APPROVAL, []))
        self.the_approval(ApprovalKind.RECOVERY)

    def test_between_the_end_of_a_tool_and_saving_its_result(self):
        for point in ("tool finished", "inside the transaction"):
            with self.subTest(point):
                task = self.task("write", rule=True)
                before = len(self.effects())
                self.crash_at(point)
                self.assertEqual(self.store.calls(task.id)[0].state, CallState.RUNNING)
                self.run_to_rest()
                self.assertEqual(len(self.effects()) - before, 1)
                self.decide(ApprovalKind.RECOVERY, ApprovalStatus.DENIED)
                self.run_to_rest()
                self.assertEqual((self.status(task), len(self.effects()) - before), (TaskStatus.DONE, 1))
                self.check_history(task)

    def test_between_a_read_and_saving_its_result(self):
        task = self.task("read")
        self.crash_at("tool finished")
        self.run_to_rest()
        self.assertEqual((self.status(task), self.effects()), (TaskStatus.DONE, ["read", "read"]))

    def test_between_a_reply_and_saving_it(self):
        task = self.task("write", rule=True)
        self.crash_at("model replied")
        self.assertEqual((self.effects(), self.store.calls(task.id)), ([], []))
        self.run_to_rest()
        self.assertEqual((self.status(task), self.effects()), (TaskStatus.DONE, ["write"]))
        self.assertEqual(self.store.list_approvals(None), [])
        self.check_history(task)

    def test_while_asking_again(self):
        """The new card is not saved yet, so the recovery question comes, and never a click without an answer."""
        for point in ("about to ask again", "inside asking again"):
            with self.subTest(point):
                task, before = self.task("click"), len(self.effects())
                self.run_to_rest()
                self.decide(ApprovalKind.ACTION)
                self.crash_at(point)
                self.run_to_rest()
                self.assertEqual((self.status(task), len(self.effects())), (TaskStatus.WAITING_APPROVAL, before))
                self.decide(ApprovalKind.RECOVERY)
                self.run_to_rest()
                self.assertEqual((self.status(task), len(self.effects())), (TaskStatus.DONE, before + 1))
                self.check_history(task)

    def test_after_the_new_card_was_saved(self):
        task = self.task("click")
        self.run_to_rest()
        self.decide(ApprovalKind.ACTION)
        self.task("read")
        child, end = self.start("during read"), time.monotonic() + 60
        while len(self.store.list_approvals(None)) < 2 and time.monotonic() < end:
            time.sleep(0.01)
        self.kill(child)
        card = self.the_approval(ApprovalKind.ACTION)
        self.assertIn("  | the price changed", card.detail)
        self.run_to_rest()
        self.assertEqual(self.the_approval(ApprovalKind.ACTION), card)
        self.assertNotIn("click", self.effects())
        self.decide(ApprovalKind.ACTION)
        self.run_to_rest()
        self.assertEqual((self.status(task), self.effects().count("click")), (TaskStatus.DONE, 1))

    def test_while_splitting_into_children(self):
        task = self.task("split", rule=True)
        self.crash_at("during split")
        self.run_to_rest()
        self.assertEqual(self.status(task), TaskStatus.DONE)
        children = self.store.list_tasks(parent_id=task.id)
        self.assertEqual([child.status for child in children], [TaskStatus.DONE] * 2)


class MessagePointTests(CrashCase):
    """The user wrote while the task worked. No crash loses the message or has it read twice."""

    def words(self, task):
        return [message.content for message in self.store.messages(task.id) if message.role == "user"][1:]

    def test_around_reading(self):
        for point in ("about to read a message", "inside reading a message"):
            with self.subTest(point):
                task, before = self.task("read"), len(self.effects())
                self.store.add_user_message(task.id, "hello", key="k")
                self.store.add_user_message(task.id, "again")
                self.crash_at(point)
                self.assertEqual((self.words(task), len(self.store.pending_messages(task.id))), ([], 2))
                self.assertTrue(self.store.add_user_message(task.id, "hello", key="k").pending)
                self.run_to_rest()
                self.assertEqual((self.status(task), self.words(task)), (TaskStatus.DONE, ["hello", "again"]))
                self.assertEqual(len(self.effects()) - before, 1)
                self.check_history(task)

    def test_after_reading(self):
        task = self.task("read")
        self.store.add_user_message(task.id, "hello", key="k")
        self.crash_at("model replied")
        self.assertEqual(self.words(task), ["hello"])
        self.assertFalse(self.store.add_user_message(task.id, "hello", key="k").pending)
        self.run_to_rest()
        self.assertEqual((self.status(task), self.words(task)), (TaskStatus.DONE, ["hello"]))

    def test_during_a_write_with_a_wish_to_be_read_now(self):
        task = self.task("write write", rule=True)
        self.crash_at("during write")
        self.store.add_user_message(task.id, "stop", urgent=True)
        self.run_to_rest()
        self.assertEqual((self.status(task), len(self.store.pending_messages(task.id))), (TaskStatus.WAITING_APPROVAL, 1))
        self.decide(ApprovalKind.RECOVERY, ApprovalStatus.DENIED)
        self.run_to_rest()
        self.assertEqual((self.status(task), self.words(task)), (TaskStatus.DONE, ["stop"]))
        self.check_history(task)


class GroupCrashTests(CrashCase):
    """A hand-over is one step: after a crash it has happened once or not at all."""

    def setUp(self):
        super().setUp()
        self.audit = AuditLog(self.config)
        self.groups = self.store.groups
        self.members = [self.groups.create_buddy(self.audit, "page", name=name).id for name in ("Ada", "Bob", "Cem")]
        self.group = self.groups.create(self.audit, "page", title="G", folder=str(self.folder / "work"), members=self.members,
                                        lead=self.members[0], message_limit=100)

    def check(self, wishes, note=""):
        """Every wish was answered by the lead after all others had answered it, and nobody waits for anything."""
        messages = self.groups.messages(self.group.id, limit=100_000)
        self.assertEqual([item.n for item in messages], list(range(1, len(messages) + 1)), note)
        calls_made = [call for task in self.store.list_tasks() for call in self.store.calls(task.id)]
        self.assertEqual(sum(item.kind == "request" and item.sender == "buddy" for item in messages), len(calls_made), note)
        self.assertTrue(all(call.state is CallState.DONE for call in calls_made), note)
        self.assertEqual({member["state"] for member in self.groups.status(self.group.id)["members"]}, {"idle"}, note)
        self.assertEqual(sum(item.sender == "user" for item in messages), wishes, note)
        self.assertEqual((messages[-1].name, messages[-1].kind), ("Ada", "note"), note)
        self.assertEqual(self.store.list_approvals(None), [], note)  # talking never needs a card, not even after a crash
        for task in self.store.list_tasks():
            self.check_history(task)

    def test_at_each_point(self):
        points = ("model replied", "tool finished", "inside the transaction", "inside handing over", "inside reading a message",
                  "about to read a message")
        for number, point in enumerate(points, start=1):
            with self.subTest(point):
                self.groups.post(self.group.id, f"wish {number}")
                self.crash_at(point)
                self.run_to_rest()
                self.check(number, point)

    def test_random_kills(self):
        seed = random.randrange(10**6)
        chance, wishes = random.Random(seed), 0
        for _ in range(12):
            for _ in range(chance.randint(1, 3)):
                wishes += 1
                self.groups.post(self.group.id, f"wish {wishes}", key=f"k{wishes}")
            RandomTests.kill_during_work(self, self.start(), chance.randint(1, 80), chance.uniform(0.0, 0.05))
            self.assertFalse(self.groups.post(self.group.id, f"wish {wishes}", key=f"k{wishes}").n > 10**6)
        self.run_to_rest()
        self.check(wishes, f"seed {seed}")


class RandomTests(CrashCase):
    KILLS, MOST_ROUNDS = 10, 60
    UNFINISHED = (*OPEN, TaskStatus.WAITING_APPROVAL, TaskStatus.WAITING_CHILDREN)

    def kill_during_work(self, child, steps, pause):
        """Kill Buddy once it has got ``steps`` further. True when that cut off a task that was being worked on.

        Progress is what Buddy itself writes down, so this does not depend on how fast the PC or Python is.
        """
        goal, end = self.store.last_event_seq() + steps, time.monotonic() + 60
        while child.poll() is None and time.monotonic() < end and self.store.last_event_seq() < goal:
            time.sleep(0.002)
        time.sleep(pause)
        was_alive = child.poll() is None
        self.kill(child)
        return was_alive and bool(self.store.recoverable_tasks())

    def test_many_kills_lose_nothing_and_repeat_nothing(self):
        seed = random.randrange(10**6)
        chance = random.Random(seed)
        words = ("read write read write", "write write write", "split write", "read split read", "write read") * 3
        tasks = [self.task(item, rule=True) for item in words]
        rounds = landed = 0
        sent = {}

        def write(over):
            """The user writes to any task at any time, and the page repeats every other message."""
            while not over.wait(0.03):
                task, text = chance.choice(self.store.list_tasks()), f"message {len(sent)}"
                sent[text] = task.id
                if task.parent_id is None and "split" not in task.prompt and chance.random() < 0.2:
                    self.store.request_cancel(task.id)  # and then the user writes "go on"
                for _ in range(chance.randint(1, 2)):
                    self.store.add_user_message(task.id, text, key=text, urgent=len(sent) % 3 == 0)
        while landed < self.KILLS or self.store.list_tasks(self.UNFINISHED):
            rounds += 1
            self.assertLess(rounds, self.MOST_ROUNDS, f"seed {seed}: {landed} kills hit work")
            for approval in self.store.list_approvals():
                self.assertEqual(approval.kind, ApprovalKind.RECOVERY, f"seed {seed}")
                self.store.decide_approval(approval.id, chance.choice([ApprovalStatus.APPROVED, ApprovalStatus.DENIED]),
                                           "user")
            if landed < self.KILLS:
                if len(self.store.list_tasks(OPEN)) < 3:  # too little left to hit
                    tasks += [self.task(item) for item in words[:5]]
                over = threading.Event()
                user = threading.Thread(target=write, args=(over,))
                user.start()
                landed += self.kill_during_work(self.start(), chance.randint(1, 60), chance.uniform(0.0, 0.06))
                over.set()
                user.join()
            else:
                self.run_to_rest()

        ran = Counter(line.split()[1] for line in (self.folder / "effects.txt").read_text().splitlines()
                      if line.startswith("write"))
        again = Counter(approval.call_id for approval in self.store.list_approvals(None)
                        if approval.kind is ApprovalKind.RECOVERY and approval.status is ApprovalStatus.APPROVED)
        for call_id, times in ran.items():
            self.assertLessEqual(times, 1 + again[call_id], f"seed {seed}")
            # What had an effect is never called "not run", or the model would do it once more.
            self.assertNotRegex(self.store.get_call(call_id).result, "Not run|did not run", f"seed {seed}")
        everything = self.store.list_tasks()
        # A message that wants to be read first keeps a split from starting, and then there are no children.
        split = [call for task in tasks for call in self.store.calls(task.id)
                 if call.tool == "split" and call.state is not CallState.DENIED]
        self.assertEqual(len(everything), len(tasks) + 2 * len(split), f"seed {seed}")
        for task in everything:
            self.assertEqual(task.status, TaskStatus.DONE, f"seed {seed}: {task.error}")
            self.check_history(task)
        for task in tasks:
            self.assertEqual(len(self.store.calls(task.id)), len(task.prompt.split()), f"seed {seed}")
        self.assertGreater(len(sent), self.KILLS)
        found = [(message.content, task.id) for task in everything for message in self.store.messages(task.id)
                 if message.role == "user" and message.content in sent]
        self.assertEqual(Counter(found), Counter(sent.items()), f"seed {seed}")
        for task in everything:
            self.assertEqual(self.store.pending_messages(task.id), [], f"seed {seed}")
        self.assertEqual(self.store._con().execute("PRAGMA integrity_check").fetchone()[0], "ok")
        intact, message = AuditLog(self.config).verify()
        self.assertTrue(intact, f"seed {seed}: {message}")


if __name__ == "__main__":
    if len(sys.argv) == 3 and Path(sys.argv[1]).is_dir():
        Child(Path(sys.argv[1]), sys.argv[2]).main()
    else:
        unittest.main()
