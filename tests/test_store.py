import contextlib
import ctypes
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

from buddy.store import ALL_COMMANDS_KEY, SCHEMA_VERSION, Conflict, NotFound, Store, StoreError
from buddy.types import (ApprovalKind, ApprovalStatus, CallState, Risk, RuleOffer, TaskStatus, ToolCallRequest)


def remove_folder(folder):
    """Delete a test folder. A virus scanner may hold a file that was just closed: Windows then deletes the file
    only when the scanner lets go, and until that moment the folder counts as not empty (error 145)."""
    end = time.monotonic() + 10
    while True:
        try:
            return shutil.rmtree(folder)
        except FileNotFoundError:
            return None
        except OSError:
            if time.monotonic() > end:
                raise
            time.sleep(0.05)


def read_all(folder, pattern, seconds=10.0):
    """The content of every matching file. A file that cannot be read is an error, never left out.

    SQLite deletes its log when the store closes. While a virus scanner still holds that file, it is listed but
    refuses to open, until the scanner lets go and it is really gone. So wait for one or the other.
    """
    end, found = time.monotonic() + seconds, {}
    for path in sorted(folder.glob(pattern)):
        while True:
            try:
                found[path.name] = path.read_bytes()
                break
            except FileNotFoundError:
                break
            except PermissionError:
                if time.monotonic() > end:
                    raise
                time.sleep(0.02)
    return found


@contextlib.contextmanager
def held(path):
    """Hold a file open as a virus scanner does: others may read, write and delete it."""
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.CreateFileW.restype = ctypes.c_void_p
    handle = ctypes.c_void_p(kernel32.CreateFileW(str(path), 0x80000000, 7, None, 3, 0, None))
    try:
        yield
    finally:
        kernel32.CloseHandle(handle)


def together(count, action):
    """Run action(index) in threads that start at the same moment. Returns results and exceptions by index."""
    barrier, results = threading.Barrier(count), [None] * count

    def work(index):
        barrier.wait()
        try:
            results[index] = action(index)
        except Exception as error:
            results[index] = error

    threads = [threading.Thread(target=work, args=(index,)) for index in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    return results


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="buddy-store-"))
        self.addCleanup(remove_folder, self.folder)
        self.store = Store(self.folder / "buddy.db")
        self.addCleanup(self.store.close)

    def running(self, prompt="Do it", **options):
        task = self.store.create_task(prompt, "C:\\work", **options)
        claimed = self.store.claim_next_task()
        self.assertEqual(claimed.id, task.id)
        return claimed

    def with_calls(self, count=1, **options):
        task = self.running(**options)
        requests = [ToolCallRequest(f"p{index}", "write", '{"n": %d}' % index) for index in range(count)]
        return task, self.store.append_assistant(task.id, "", requests, {})

    def waiting(self, kind=ApprovalKind.ACTION, offers=()):
        task, (call,) = self.with_calls()
        if kind is not ApprovalKind.ACTION:
            self.store.set_call_state(call.id, CallState.RUNNING, risk=Risk.WRITE)
        status = TaskStatus.WAITING_INPUT if kind is ApprovalKind.QUESTION else TaskStatus.WAITING_APPROVAL
        approval = self.store.create_approval(task.id, call.id, kind, "Write a file", "detail", offers, status)
        return task, call, approval


class TaskTests(StoreCase):
    def test_new_task_has_its_prompt_as_first_message(self):
        task = self.store.create_task("  First line\nsecond ", "C:\\work")
        self.assertEqual((task.status, task.title, task.depth), (TaskStatus.QUEUED, "First line second", 0))
        messages = self.store.messages(task.id)
        self.assertEqual([(item.seq, item.role, item.content) for item in messages],
                         [(1, "user", "  First line\nsecond ")])

    def test_survives_reopening(self):
        task = self.store.create_task("x", "C:\\work")
        self.store.close()
        again = Store(self.folder / "buddy.db")
        self.addCleanup(again.close)
        self.assertEqual(again.get_task(task.id).prompt, "x")

    def test_newer_schema_is_refused(self):
        self.store.close()
        con = sqlite3.connect(self.folder / "buddy.db")
        con.execute("PRAGMA user_version=99")
        con.close()
        with self.assertRaisesRegex(StoreError, "newer Buddy"):
            Store(self.folder / "buddy.db")

    def test_durable_settings(self):
        con = self.store._con()
        self.assertEqual(con.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(con.execute("PRAGMA synchronous").fetchone()[0], 2)

    def test_claims_oldest_first(self):
        ids = [self.store.create_task(str(number), "C:\\w").id for number in range(3)]
        self.assertEqual([self.store.claim_next_task().id for _ in ids], ids)
        self.assertIsNone(self.store.claim_next_task())

    def test_workers_never_share_a_task(self):
        ids = {self.store.create_task(str(number), "C:\\w").id for number in range(40)}
        other = Store(self.folder / "buddy.db")  # stands for a second process: it has its own write lock
        self.addCleanup(other.close)

        def claim(index):
            store, mine = (self.store, other)[index % 2], []
            while (task := store.claim_next_task()) is not None:
                mine.append(task.id)
            return mine

        got = [task_id for mine in together(8, claim) for task_id in mine]
        self.assertEqual(len(got), 40)
        self.assertEqual(set(got), ids)

    def test_terminal_is_final(self):
        task = self.running()
        self.assertTrue(self.store.set_task_status(task.id, TaskStatus.DONE, result="ok"))
        self.assertFalse(self.store.set_task_status(task.id, TaskStatus.FAILED, error="late"))
        self.assertFalse(self.store.set_task_status(task.id, TaskStatus.QUEUED))
        after = self.store.get_task(task.id)
        self.assertEqual((after.status, after.result, after.error), (TaskStatus.DONE, "ok", None))

    def test_one_end_wins(self):
        task = self.running()
        ends = [TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.CANCELLED] * 4
        results = together(12, lambda index: self.store.set_task_status(task.id, ends[index]))
        self.assertEqual(Counter(results), {True: 1, False: 11})

    def test_expected_status(self):
        task = self.store.create_task("x", "C:\\w")
        self.assertFalse(self.store.set_task_status(task.id, TaskStatus.QUEUED, expect=TaskStatus.RUNNING))

    def test_unknown_ids(self):
        self.assertIsNone(self.store.get_task("nope"))
        with self.assertRaises(NotFound):
            self.store.set_task_status("nope", TaskStatus.DONE)
        with self.assertRaises(NotFound):
            self.store.request_cancel("nope")

    def test_continue_gives_a_fresh_allowance_and_closes_open_calls(self):
        task, _ = self.with_calls(2)
        self.store.add_usage(task.id, steps=4, tokens_in=100, tokens_out=10, active_seconds=5)
        self.store.set_task_status(task.id, TaskStatus.FAILED, error="limit")
        roles = [message.role for message in self.store.messages(task.id)]
        self.assertEqual(roles, ["user", "assistant", "tool", "tool"])
        again = self.store.continue_task(task.id, "go on")
        self.assertEqual((again.status, again.error, again.finished_at), (TaskStatus.QUEUED, None, None))
        used = self.store.usage_since_prompt(task.id)
        self.assertEqual((used["seq"], used["steps"], used["tokens"], used["active_seconds"]), (5, 0, 0, 0))
        with self.assertRaises(Conflict):
            self.store.continue_task(task.id, "twice")

    def test_broken_characters_are_stored(self):
        task = self.running("bad \ud800 text")
        self.store.append_assistant(task.id, "x\udfff", [ToolCallRequest("a", "t", '{"a":"\ud800"}')], {})
        self.store.finish_call(self.store.calls(task.id)[0].id, CallState.DONE, "\ud800", "\ud800")
        self.assertEqual(len(self.store.messages(task.id)), 3)

    def test_recovery_count_ends_a_task_that_always_crashes(self):
        task = self.running()
        for _ in range(5):
            self.assertEqual(self.store.recover_task(task.id), TaskStatus.QUEUED)
            self.store.claim_next_task()
        self.assertEqual(self.store.recover_task(task.id), TaskStatus.FAILED)


class TaskKeyTests(StoreCase):
    """The page sends a new task again when the reply was lost."""

    def test_the_same_task_twice_is_one(self):
        files = [{"path": "C:\\w\\a", "name": "a", "size": 1}]
        first = self.store.create_task("Do it", "C:\\w", key="k", attachments=files)
        again = self.store.create_task("Do it", "C:\\w", key="k", attachments=files)
        self.assertEqual((again.id, first.repeated, again.repeated), (first.id, False, True))
        self.assertFalse(self.store.get_task(first.id).repeated)
        for prompt, folder, title, given in (("Other", "C:\\w", None, files), ("Do it", "C:\\v", None, files), ("Do it", "C:\\w", None, []),
                                             ("Do it", "C:\\w", "T", files)):
            with self.assertRaises(Conflict):
                self.store.create_task(prompt, folder, title, key="k", attachments=given)
        self.assertNotEqual(self.store.create_task("Do it", "C:\\w", key="k2", attachments=files).id, first.id)
        self.assertEqual(len({self.store.create_task("Do it", "C:\\w").id for _ in range(2)}), 2)
        found = together(6, lambda index: self.store.create_task("x", "C:\\w", key="k3").id)
        self.assertEqual(len(set(found)), 1)
        self.assertEqual(len(self.store.list_tasks()), 5)

    def test_later_and_after_deleting(self):
        first = self.running(key="k")
        self.store.append_assistant(first.id, "done", [], {}, final=True)
        self.assertEqual(self.store.create_task("Do it", "C:\\work", key="k").status, TaskStatus.DONE)  # not started again
        self.store.delete_task(first.id)
        with self.assertRaises(Conflict):
            self.store.create_task("Do it", "C:\\work", key="k")
        self.store.close()
        store = Store(self.store.path)
        self.addCleanup(store.close)
        with self.assertRaises(Conflict):
            store.create_task("Do it", "C:\\work", key="k")
        with mock.patch("buddy.store.time.time", return_value=time.time() + 90_000):
            self.assertFalse(store.create_task("Do it", "C:\\work", key="k").repeated)
        self.assertEqual(store._con().execute("SELECT COUNT(*) FROM task_keys").fetchone()[0], 1)


class CancelTests(StoreCase):
    def test_queued_ends_now_running_is_flagged(self):
        first = self.running("a")
        second = self.store.create_task("b", "C:\\w")
        self.assertEqual(self.store.request_cancel(second.id), [second.id])
        self.assertEqual(self.store.get_task(second.id).status, TaskStatus.CANCELLED)
        self.store.request_cancel(first.id)
        flagged = self.store.get_task(first.id)
        self.assertEqual((flagged.status, flagged.cancel_requested), (TaskStatus.RUNNING, True))
        self.assertEqual(self.store.recover_task(first.id), TaskStatus.CANCELLED)

    def test_waiting_task_and_its_approval(self):
        task, call, approval = self.waiting()
        self.store.request_cancel(task.id)
        self.assertEqual(self.store.get_approval(approval.id).status, ApprovalStatus.CANCELLED)
        self.assertEqual(self.store.get_call(call.id).state, CallState.DENIED)
        with self.assertRaises(Conflict):
            self.store.decide_approval(approval.id, ApprovalStatus.APPROVED, "user")
        self.assertEqual(self.store.get_task(task.id).status, TaskStatus.CANCELLED)

    def test_descendants(self):
        task, (call,) = self.with_calls()
        self.store.set_call_state(call.id, CallState.RUNNING)
        one, two = self.store.create_children(task.id, call.id, [{"prompt": "1"}, {"prompt": "2"}])
        self.store.claim_next_task()
        self.assertEqual(self.store.request_cancel(task.id), [task.id, one.id, two.id])
        self.assertEqual(self.store.get_task(task.id).status, TaskStatus.CANCELLED)
        self.assertEqual(self.store.get_task(two.id).status, TaskStatus.CANCELLED)
        self.store.set_task_status(one.id, TaskStatus.CANCELLED)
        self.assertEqual(self.store.get_task(task.id).status, TaskStatus.CANCELLED)

    def test_a_cancelled_task_cannot_go_back_to_the_queue(self):
        for status in (TaskStatus.QUEUED, TaskStatus.WAITING_APPROVAL):
            task = self.running()
            self.store.request_cancel(task.id)
            self.store.set_task_status(task.id, status, expect=TaskStatus.RUNNING)
            self.assertEqual(self.store.get_task(task.id).status, TaskStatus.CANCELLED)

    def test_nothing_starts_or_waits_after_a_cancel(self):
        task, (call,) = self.with_calls()
        self.store.request_cancel(task.id)
        with self.assertRaises(Conflict):
            self.store.set_call_state(call.id, CallState.RUNNING)
        with self.assertRaises(Conflict):
            self.store.create_approval(task.id, call.id, ApprovalKind.ACTION, "s", "d")
        with self.assertRaises(Conflict):
            self.store.create_task("child", "C:\\w", parent_id=task.id)


class CallTests(StoreCase):
    def test_reply_calls_and_usage_together(self):
        task = self.running()
        calls = self.store.append_assistant(task.id, "hm", [
            ToolCallRequest("same", "a", "{}"), ToolCallRequest("same", "b", "not json"), ToolCallRequest("", "c", "{}"),
        ], {"tokens_in": 7, "tokens_out": 3})
        self.assertEqual([call.tool for call in calls], ["a", "b", "c"])
        self.assertEqual(len({call.provider_id for call in calls}), 3)
        message = self.store.messages(task.id)[-1]
        self.assertEqual([item["id"] for item in message.tool_calls], [call.provider_id for call in calls])
        after = self.store.get_task(task.id)
        self.assertEqual((after.steps, after.tokens_in, after.tokens_out), (1, 7, 3))

    def test_final_reply_ends_the_task(self):
        task = self.running()
        self.store.append_assistant(task.id, "done", [], {}, final=True)
        self.assertEqual(self.store.get_task(task.id).result, "done")

    def test_final_reply_after_cancel_does_not(self):
        task = self.running()
        self.store.request_cancel(task.id)
        self.store.append_assistant(task.id, "done", [], {}, final=True)
        self.assertEqual(self.store.get_task(task.id).status, TaskStatus.RUNNING)

    def test_broken_characters_in_arguments_do_not_become_a_wildcard(self):
        task = self.running()
        for arguments in ('{"command": "del a\ud800b"}', '{"command": "del a\\ud800b"}'):
            (call,) = self.store.append_assistant(task.id, "", [ToolCallRequest("", "run", arguments)], {})
            self.assertEqual(call.arguments, '{"command": "del a\\ud800b"}')

    def test_why_a_call_ran(self):
        task, (one, two) = self.with_calls(2)
        self.store.set_call_state(one.id, CallState.RUNNING, allowed_by="all_commands")
        self.store.set_call_state(two.id, CallState.RUNNING)
        self.assertEqual(self.store.allowed_by(task.id), {one.id: "all_commands"})
        self.store.finish_call(one.id, CallState.DONE, "ok", "ok")
        self.assertEqual(self.store.allowed_by(task.id), {one.id: "all_commands"})
        self.store.set_call_state(two.id, CallState.RUNNING, allowed_by="all_commands")
        self.store.set_call_state(two.id, CallState.RUNNING)  # run again, this time because the user said so
        self.assertEqual(self.store.allowed_by(task.id), {one.id: "all_commands"})
        self.assertEqual(self.store.allowed_by("none"), {})

    def test_a_database_from_before_it_was_noted(self):
        task, (call,) = self.with_calls()
        path = self.store.path
        self.store.close()
        with contextlib.closing(sqlite3.connect(path)) as con:
            con.execute("ALTER TABLE calls DROP COLUMN allowed_by")
            con.commit()
        for _ in range(2):
            store = Store(path)
            self.addCleanup(store.close)
            self.assertEqual((store.allowed_by(task.id), store.schema_version()), ({}, SCHEMA_VERSION))
            self.assertEqual(store.get_call(call.id), call)
        store.set_call_state(call.id, CallState.RUNNING, allowed_by="all_commands")
        self.assertEqual(store.allowed_by(task.id), {call.id: "all_commands"})

    def test_a_call_finishes_once(self):
        task, (call,) = self.with_calls()
        self.store.set_call_state(call.id, CallState.RUNNING, risk=Risk.READ, summary="s")
        results = together(6, lambda index: self.store.finish_call(call.id, CallState.DONE, "r", "r"))
        self.assertEqual(sum(result is None for result in results), 1)
        self.assertEqual(sum(isinstance(result, Conflict) for result in results), 5)
        self.assertEqual([message.role for message in self.store.messages(task.id)], ["user", "assistant", "tool"])
        with self.assertRaises(Conflict):
            self.store.set_call_state(call.id, CallState.RUNNING)

    def test_history_never_splits_a_call_from_its_result(self):
        task, calls = self.with_calls(2)
        for call in calls:
            self.store.finish_call(call.id, CallState.DONE, "r", "r")
        self.store.append_assistant(task.id, "more", [], {})
        for bad in ([2], [2, 3], [4], [3, 4]):
            with self.assertRaises(ValueError, msg=str(bad)):
                self.store.replace_history(task.id, bad, "sum")
        self.store.replace_history(task.id, [2, 3, 4], "sum")
        self.assertEqual([item.content for item in self.store.messages(task.id)], ["Do it", "sum", "more"])
        everything = self.store.messages(task.id, include_archived=True)
        self.assertEqual([item.archived for item in everything], [False, True, True, True, False, False])
        with self.assertRaises(Conflict):
            self.store.replace_history(task.id, [2, 3, 4], "again")

    def test_an_open_call_cannot_be_archived(self):
        task, _ = self.with_calls()
        with self.assertRaises(ValueError):
            self.store.replace_history(task.id, [2], "sum")


class InputTests(StoreCase):
    """What the user writes to a task, whatever the task does at that moment."""

    def texts(self, task):
        return [message.content for message in self.store.messages(task.id) if message.role == "user"]

    def states(self, task):
        return [event.payload["state"] for event in self.store.events_after(0, task_id=task.id) if event.kind == "input"]

    def test_it_waits_while_the_task_works(self):
        task = self.running()
        first = self.store.add_user_message(task.id, "one")
        second = self.store.add_user_message(task.id, "two", [{"path": "C:\\w\\a.txt", "name": "a.txt", "size": 3, "more": 1}])
        self.assertEqual((first.pending, first.seq, first.content, second.attachments),
                         (True, 0, "one", [{"path": "C:\\w\\a.txt", "name": "a.txt", "size": 3}]))
        self.assertEqual(self.store.pending_messages(task.id), [first, second])
        self.assertEqual(self.texts(task), ["Do it"])
        self.store.add_usage(task.id, steps=5, tokens_in=7, active_seconds=9.0)
        read = self.store.read_user_messages(task.id)
        self.assertEqual([(item.id, item.content, item.pending, item.seq) for item in read],
                         [(first.id, "one", False, 2), (second.id, "two", False, 3)])
        self.assertEqual(self.store.messages(task.id)[1:], read)
        self.assertEqual(read[1].attachments, second.attachments)
        self.assertEqual((self.store.read_user_messages(task.id), self.store.pending_messages(task.id)), ([], []))
        self.assertEqual(self.states(task), ["waiting", "waiting", "read", "read"])
        self.assertEqual(self.store.usage_since_prompt(task.id), {"seq": 3, "steps": 0, "tokens": 0, "active_seconds": 0.0})

    def test_never_between_a_call_and_its_result(self):
        task, calls = self.with_calls(2)
        self.store.add_user_message(task.id, "hello")
        for call in calls:
            self.assertEqual(self.store.read_user_messages(task.id), [])
            self.store.finish_call(call.id, CallState.DONE, "r", "r")
        self.assertEqual(len(self.store.read_user_messages(task.id)), 1)
        self.assertEqual([item.role for item in self.store.messages(task.id)], ["user", "assistant", "tool", "tool", "user"])

    def test_the_same_message_twice_is_one(self):
        """A reply was lost, so the page sends it again: at once, after it was read, and after the task ended."""
        task = self.running()
        files = [{"path": "C:\\w\\a", "name": "a", "size": 1}]
        first = self.store.add_user_message(task.id, "hello", files, key="k1")
        self.assertEqual(self.store.add_user_message(task.id, "hello", files, key="k1"), first)
        with self.assertRaises(Conflict):
            self.store.add_user_message(task.id, "other", files, key="k1")
        with self.assertRaises(Conflict):
            self.store.add_user_message(task.id, "hello", key="k1")
        self.store.add_user_message(task.id, "hello", files, key="k2")  # meant twice
        (read, _) = self.store.read_user_messages(task.id)
        self.assertEqual(self.store.add_user_message(task.id, "hello", files, key="k1"), read)
        self.store.append_assistant(task.id, "done", [], {}, final=True)
        self.assertEqual(self.store.add_user_message(task.id, "hello", files, key="k1"), read)
        self.assertEqual(self.store.get_task(task.id).status, TaskStatus.DONE)
        self.assertEqual(self.texts(task), ["Do it", "hello", "hello"])
        results = together(6, lambda index: self.store.add_user_message(task.id, "more", key="k3").id)
        self.assertEqual(len(set(results)), 1)
        self.assertEqual(self.texts(task)[3:], ["more"])

    def test_a_finished_task_goes_on(self):
        task = self.running()
        self.store.append_assistant(task.id, "done", [], {}, final=True)
        message = self.store.add_user_message(task.id, "and this", key="k")
        self.assertEqual((message.pending, message.seq), (False, 3))
        self.assertEqual((self.store.get_task(task.id).status, self.store.get_task(task.id).result), (TaskStatus.QUEUED, None))
        self.assertEqual(self.store.add_user_message(task.id, "and this", key="k"), message)
        self.assertEqual(self.texts(task), ["Do it", "and this"])

    def test_at_the_moment_the_task_ends(self):
        task = self.running()
        self.store.add_user_message(task.id, "wait")
        self.store.append_assistant(task.id, "all done", [], {}, final=True)
        self.assertEqual(self.store.get_task(task.id).status, TaskStatus.RUNNING)  # it has something to read first
        self.store.set_task_status(task.id, TaskStatus.FAILED, error="limit", expect=TaskStatus.RUNNING)
        after = self.store.get_task(task.id)
        self.assertEqual((after.status, after.error, after.finished_at), (TaskStatus.QUEUED, None, None))
        self.assertEqual([item.content for item in self.store.messages(task.id)], ["Do it", "all done", "wait"])
        self.store.claim_next_task()
        self.store.append_assistant(task.id, "now done", [], {}, final=True)
        self.assertEqual(self.store.get_task(task.id).status, TaskStatus.DONE)

    def test_a_message_races_the_end(self):
        """Whichever comes first, the message is read exactly once, and the task does not rest on it."""
        for index in range(25):
            task = self.running(f"task {index}")
            together(2, lambda who: self.store.append_assistant(task.id, "done", [], {}, final=True) if who else
                     self.store.add_user_message(task.id, "late", key="k"))
            status = self.store.get_task(task.id).status
            self.assertIn(status, (TaskStatus.RUNNING, TaskStatus.QUEUED))
            if status is TaskStatus.QUEUED:
                self.assertEqual(self.store.claim_next_task().id, task.id)
            self.store.read_user_messages(task.id)
            self.assertEqual(self.texts(task), [f"task {index}", "late"])
            self.store.append_assistant(task.id, "done", [], {}, final=True)

    def test_around_a_cancel(self):
        task = self.running()
        self.store.add_user_message(task.id, "before")
        self.store.request_cancel(task.id)
        self.store.set_task_status(task.id, TaskStatus.CANCELLED)
        self.assertEqual((self.store.get_task(task.id).status, self.texts(task)), (TaskStatus.CANCELLED, ["Do it", "before"]))
        self.store.add_user_message(task.id, "go on")  # the task reads both
        self.store.claim_next_task()
        self.store.request_cancel(task.id)
        self.store.add_user_message(task.id, "but do this")
        self.assertTrue(self.store.set_task_status(task.id, TaskStatus.CANCELLED))
        after = self.store.get_task(task.id)
        self.assertEqual((after.status, after.cancel_requested), (TaskStatus.QUEUED, False))
        note = "[Note from Buddy, not from the user] The user cancelled the task here."
        self.assertEqual([text.split(" What was")[0] for text in self.texts(task)], ["Do it", "before", note, "go on", note, "but do this"])

    def test_a_waiting_card_is_not_answered(self):
        for kind in (ApprovalKind.ACTION, ApprovalKind.QUESTION):
            task, call, approval = self.waiting(kind)
            self.store.add_user_message(task.id, "yes", urgent=True)
            self.assertEqual(self.store.get_approval(approval.id).status, ApprovalStatus.PENDING)
            self.assertTrue(self.store.get_task(task.id).status.waiting)
            self.assertEqual(self.store.read_user_messages(task.id), [])
            self.assertEqual(len(self.store.pending_messages(task.id)), 1)

    def test_deny_and_send_in_one_step(self):
        for kind in (ApprovalKind.ACTION, ApprovalKind.QUESTION, ApprovalKind.RECOVERY):
            task, call, approval = self.waiting(kind)
            message = self.store.deny_and_send(approval.id, "do this instead", key="k", by="page")
            decided = self.store.get_approval(approval.id)
            self.assertEqual((decided.status, decided.decided_by), (ApprovalStatus.DENIED, "page"))
            self.assertTrue(self.store.get_call(call.id).state.finished)
            self.assertEqual(self.store.get_task(task.id).status, TaskStatus.QUEUED)
            self.assertIsNotNone(self.store.urgent_since(task.id))
            self.assertEqual(self.store.deny_and_send(approval.id, "do this instead", key="k"), message)
            self.assertEqual(self.store.pending_messages(task.id), [message])
            with self.assertRaises(Conflict):
                self.store.deny_and_send(approval.id, "something else", key="k2")
            self.assertEqual(self.store.pending_messages(task.id), [message])
            self.store.request_cancel(task.id)
        task, call, approval = self.waiting()
        with self.assertRaises(ValueError):
            self.store.deny_and_send(approval.id, " ")
        self.assertEqual(self.store.get_approval(approval.id).status, ApprovalStatus.PENDING)  # all or nothing

    def test_a_repeat_still_denies_a_card_that_waits(self):
        """The page sent the text as a plain message first, and then with the card, under the same key."""
        task, call, approval = self.waiting()
        plain = self.store.add_user_message(task.id, "instead", key="k")
        self.assertEqual(self.store.deny_and_send(approval.id, "instead", key="k", by="page"), plain)
        self.assertEqual(self.store.get_approval(approval.id).status, ApprovalStatus.DENIED)
        self.assertIsNotNone(self.store.urgent_since(task.id))
        self.assertEqual(self.store.deny_and_send(approval.id, "instead", key="k"), plain)
        self.assertEqual(len(self.store.pending_messages(task.id)), 1)
        self.store.request_cancel(task.id)
        # An approved card was not denied, whatever the key says.
        task, call, approval = self.waiting()
        self.store.add_user_message(task.id, "instead", key="k")
        self.store.decide_approval(approval.id, ApprovalStatus.APPROVED, "user")
        with self.assertRaises(Conflict):
            self.store.deny_and_send(approval.id, "instead", key="k")
        self.assertEqual(self.store.get_call(call.id).state, CallState.APPROVED)

    def test_an_ordinary_card_from_an_older_buddy_after_a_crash_question(self):
        """0.1.0 asks a second time with an ordinary card. The user goes back to this version and denies it."""
        task, call, first = self.waiting(ApprovalKind.RECOVERY)
        self.store.decide_approval(first.id, ApprovalStatus.APPROVED, "user")
        self.store.claim_next_task()
        second = self.store.create_approval(task.id, call.id, ApprovalKind.ACTION, "Write a file", "detail")
        self.assertTrue(self.store.may_have_run(call.id))
        self.store.decide_approval(second.id, ApprovalStatus.DENIED, "user", "no")
        after = self.store.get_call(call.id)
        self.assertEqual(after.state, CallState.ERROR)
        self.assertIn("outcome is unknown", after.result)
        self.assertIn("comment: no", after.result)
        self.assertNotIn("did not run", after.result)

    def test_work_that_children_may_have_done(self):
        parent, (call,) = self.with_calls()
        self.store.set_call_state(call.id, CallState.RUNNING)
        self.store.create_children(parent.id, call.id, [{"prompt": "part"}])
        self.store.request_cancel(parent.id)
        self.assertIn("outcome is unknown", self.store.get_call(call.id).result)

    def test_a_message_that_nobody_answered(self):
        task = self.running()
        self.assertEqual(self.store.unanswered_tasks(), [])
        self.store.add_user_message(task.id, "hello?")
        self.assertEqual(self.store.unanswered_tasks(), [])  # it still works
        self.store.request_cancel(task.id)
        self.store.set_task_status(task.id, TaskStatus.CANCELLED)
        self.assertEqual(self.store.unanswered_tasks(), [task.id])
        self.assertEqual(self.store.answer_task(task.id).status, TaskStatus.QUEUED)
        self.assertEqual(self.store.unanswered_tasks(), [])
        with self.assertRaises(Conflict):
            self.store.answer_task(task.id)
        self.store.claim_next_task()
        self.store.append_assistant(task.id, "hi", [], {}, final=True)
        self.assertEqual(self.store.unanswered_tasks(), [])
        with self.assertRaises(Conflict):
            self.store.answer_task(task.id)

    def test_a_child_reads_and_its_parent_waits(self):
        parent, (call,) = self.with_calls()
        self.store.set_call_state(call.id, CallState.RUNNING)
        (child,) = self.store.create_children(parent.id, call.id, [{"prompt": "part"}])
        self.store.claim_next_task()
        self.store.add_user_message(parent.id, "to the parent", urgent=True)
        self.store.add_user_message(child.id, "to the child")
        self.store.set_task_status(child.id, TaskStatus.DONE, result="x")
        self.assertEqual(self.store.get_task(child.id).status, TaskStatus.QUEUED)
        self.assertEqual(self.store.get_task(parent.id).status, TaskStatus.WAITING_CHILDREN)
        self.assertEqual(self.texts(child), ["part", "to the child"])
        self.store.claim_next_task()
        self.store.set_task_status(child.id, TaskStatus.DONE, result="x")
        self.assertEqual(self.store.get_task(parent.id).status, TaskStatus.QUEUED)

    def test_urgent(self):
        task = self.running()
        self.assertFalse(self.store.mark_urgent(task.id))
        self.store.add_user_message(task.id, "calm")
        self.assertIsNone(self.store.urgent_since(task.id))
        before = time.time()
        self.assertTrue(self.store.mark_urgent(task.id))
        self.assertGreaterEqual(self.store.urgent_since(task.id), before)
        self.store.read_user_messages(task.id)
        self.assertIsNone(self.store.urgent_since(task.id))
        self.assertFalse(self.store.mark_urgent(task.id))

    def test_bad_messages(self):
        task = self.running()
        good = {"path": "C:\\w\\a", "name": "a", "size": 1}
        for text, files in (("", []), (" \n", []), ("x", [good] * 21), ("x", [{**good, "path": ""}]), ("x", [{**good, "name": None}]),
                            ("x", [{**good, "size": -1}]), ("x", [{**good, "size": True}]), ("x", [{**good, "path": "a\ud800"}])):
            with self.assertRaises(ValueError, msg=(text, files)):
                self.store.add_user_message(task.id, text, files)
        self.assertEqual(self.store.add_user_message(task.id, "", [good]).content, "")
        with self.assertRaises(NotFound):
            self.store.add_user_message("none", "x")
        self.assertEqual(len(self.store.pending_messages(task.id)), 1)

    def test_nothing_stays_behind_after_reading_and_deleting(self):
        task = self.running()
        self.store.add_user_message(task.id, "PRIVATE WORDS")
        self.store.read_user_messages(task.id)
        rows = self.store._con().execute("SELECT text, attachments FROM user_input").fetchall()
        self.assertEqual([tuple(row) for row in rows], [("", "[]")])
        self.store.append_assistant(task.id, "done", [], {}, final=True)
        self.store.delete_task(task.id)
        self.assertEqual(self.store._con().execute("SELECT COUNT(*) FROM user_input").fetchone()[0], 0)


class OlderBuddyTests(StoreCase):
    """The user goes back to Buddy 0.1.0, which knows neither the new columns nor the new tables, and returns."""

    def older(self, *statements):
        with contextlib.closing(sqlite3.connect(self.store.path)) as con:
            con.execute("PRAGMA foreign_keys=ON")
            for statement, values in statements:
                con.execute(statement, values)
            con.commit()

    def test_it_can_write_and_delete(self):
        task, (call,) = self.with_calls()
        self.store.add_user_message(task.id, "unread")
        note = self.store.add_note("n", "b", task_id=task.id)
        self.store.finish_call(call.id, CallState.DONE, "r", "r", files=[{"path": "C:\\w\\a", "change": "created"}], output="x.txt")
        # Its own statements, which count the columns of these tables:
        self.older(("INSERT INTO notes VALUES (?,?,?,?,?,?)", ("n2", "t", "b", "[]", 1.0, 1.0)),
                   ("INSERT INTO rules VALUES (?,?,?,?,?,?)", ("r", "t", "any", "", 1.0, "user")),
                   ("INSERT INTO schedules VALUES (?,?,?,?,?,?,?,?,NULL,?)", ("s", "t", "p", "w", "once", "x", 0, None, 1.0)),
                   ("INSERT OR REPLACE INTO skills VALUES (?,?,?)", ("s", "h", 1.0)),
                   ("INSERT OR REPLACE INTO settings VALUES (?,?)", ("k", "1")),
                   ("INSERT OR REPLACE INTO sessions VALUES (?,?,?,?)", ("h", 1.0, 2.0, "{}")),
                   ("INSERT INTO messages(task_id, seq, place, role, content, tool_calls, tool_call_id, created_at)"
                    " VALUES (?,?,?,?,?,?,?,?)", (task.id, 50, 50, "user", '"old words"', None, None, 1.0)),
                   ("DELETE FROM notes WHERE id=?", (note.id,)))
        self.assertEqual(self.store.schema_version(), 1)
        self.assertEqual(self.store.messages(task.id)[-1].attachments, [])
        self.older(*((f"DELETE FROM {table} WHERE task_id=?", (task.id,)) for table in ("approvals", "calls", "messages", "events")),
                   ("DELETE FROM tasks WHERE id=?", (task.id,)))
        self.store.close()
        store = Store(self.store.path)
        self.addCleanup(store.close)
        for table in ("user_input", "call_files", "call_records", "note_tasks"):
            self.assertEqual(store._con().execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0, table)
        self.assertIsNone(store.get_note("n2").task_id)

    def test_notes_from_before_and_from_a_time_with_an_older_one(self):
        """An older Buddy does not say whether there was a card. What it saved after going back is not taken for looked at."""
        ids = {}
        for name, made_by, changed in (("mine", None, None), ("its", "t1", None), ("its, by me", "t1", "me"), ("mine, by it", None, "t2")):
            ids[name] = self.store.add_note(name, "b", task_id=made_by).id
            if changed:
                time.sleep(0.03)
                with mock.patch.object(self.store, "_on_a_card", return_value=True):
                    self.store.update_note(ids[name], body="c", task_id=None if changed == "me" else changed)
        seen = lambda: {name: (note.looked, note.own) for name, id in ids.items() if (note := self.store.get_note(id))}

        def again(*statements):
            self.older(*statements)
            self.store.close()
            self.store = Store(self.store.path)
            self.addCleanup(self.store.close)

        again(("DROP TABLE note_checks", ()))  # the first start after 0.4.0: all count as looked at
        self.assertEqual(seen(), {"mine": (True, True), "its": (True, False), "its, by me": (True, True), "mine, by it": (True, True)})
        touch = "UPDATE notes SET updated_at=updated_at+5 WHERE id=?"
        by_task, by_user = ("INSERT OR REPLACE INTO note_tasks VALUES (?,?,'t9')", "INSERT OR REPLACE INTO note_tasks VALUES (?,?,NULL)")
        new = "INSERT INTO notes VALUES (?,?,?,?,?,?)"
        ids |= {"new by it": "n8", "new by me": "n9"}
        again((touch, (ids["mine"],)), (by_task, (ids["mine"], None)), (touch, (ids["its"],)), (by_user, (ids["its"], "t1")),
              (new, ("n8", "t", "b", "[]", 1.0, 1.0)), (by_user, ("n8", "t8")), (new, ("n9", "t", "b", "[]", 1.0, 1.0)))
        after = {"mine": (False, True), "its": (True, True), "its, by me": (True, True), "mine, by it": (True, True),
                 "new by it": (False, False), "new by me": (True, True)}
        self.assertEqual(seen(), after)
        again()
        self.assertEqual(seen(), after, "a further start changes nothing")
        again(("DELETE FROM notes WHERE id='n8'", ()))
        self.assertEqual(self.store._con().execute("SELECT COUNT(*) FROM note_checks WHERE note_id='n8'").fetchone()[0], 0)

    def test_words_of_older_notes_are_found_in_every_spelling(self):
        id = self.store.add_note("KAPI ölçüsü", "Isı yalıtımı", ["ışık"]).id
        if not self.store._fts:
            self.skipTest("no FTS5")
        for how in ("DROP TABLE note_checks", "UPDATE notes SET updated_at=updated_at+5"):  # before 0.5.0, and after going back
            self.older(("UPDATE notes_fts SET title='KAPI ölçüsü', body='Isı yalıtımı', tags='ışık'", ()), (how, ()))
            self.store.close()
            self.store = Store(self.store.path)
            self.addCleanup(self.store.close)
            for word in ("kapı", "KAPI", "ısı", "YALITIM", "işik"):
                self.assertEqual([note.id for note in self.store.fitting_notes(word)[0]], [id], (how, word))

    def test_the_words_of_a_note_are_folded_once(self):
        """Not at every start: that takes half a second for a thousand notes."""
        for number in range(3):
            self.store.add_note(f"Kapı {number}", "ışık")
        late = "INSERT INTO notes VALUES ('n9','Çatı','b','[]',1.0,1.0)"
        for statement, folded in ((None, 0), (late, 3), (None, 0), ("DROP TABLE note_checks", 3 * (4 if self.store._fts else 0))):
            if statement:
                self.older((statement, ()))
                if statement == late and self.store._fts:
                    self.older(("INSERT INTO notes_fts(id, title, body, tags) VALUES ('n9','Çatı','b','')", ()))
            self.store.close()
            with mock.patch("buddy.store._with_folded", side_effect=lambda text: text) as fold:
                self.store = Store(self.store.path)
            self.addCleanup(self.store.close)
            self.assertEqual(fold.call_count, folded if self.store._fts else 0, statement)

    def test_a_newer_one_may_add_columns_everywhere(self):
        """The next Buddy adds a column to every table, and the user comes back to this one."""
        names = [row[0] for row in self.store._con().execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name NOT LIKE '%_fts%'")]
        self.assertGreater(len(names), 13)
        self.older(*((f"ALTER TABLE {name} ADD COLUMN later TEXT DEFAULT 'x'", ()) for name in names))
        task, call, approval = self.waiting(offers=[RuleOffer("write", "any", "", "Always")])
        self.store.mark_for(task.id)
        self.store.add_user_message(task.id, "hello", [{"path": "C:\\w\\a", "name": "a", "size": 1}], key="k")
        self.store.decide_approval(approval.id, ApprovalStatus.APPROVED, "user", rule=approval.offers[0])
        self.store.claim_next_task()
        self.store.finish_call(call.id, CallState.DONE, "r", "r", files=[{"path": "C:\\w\\a", "change": "created"}], output="x")
        self.assertEqual(len(self.store.read_user_messages(task.id)), 1)
        self.assertEqual((len(self.store.task_files(task.id)), len(self.store.call_records(task.id))), (1, 1))
        for task_id in (None, task.id):
            note = self.store.add_note("n", "b", task_id=task_id)
            self.store.update_note(note.id, body="c", task_id=task_id)
        self.store.add_schedule("", "p", "C:\\w", "interval", "3600")
        self.store.approve_skill("s", "h")
        self.store.set_setting("a", 1)
        self.store.set_settings({"b": 2})
        self.assertTrue(self.store.add_session("h", time.time() + 50))
        rules = self.store.list_rules()
        self.store.distrust_restored_work()
        self.assertEqual(self.store.unconfirmed_rules(), rules)
        self.store.confirm_rule(rules[0].id)
        self.store.close()
        Store(self.store.path).close()

    def test_a_database_from_before(self):
        task, (call,) = self.with_calls()
        self.store.close()
        self.older(*((statement, ()) for statement in (
            "DROP TABLE user_input", "DROP TABLE call_files", "DROP TABLE call_records", "DROP TABLE note_tasks",
            "ALTER TABLE tasks DROP COLUMN pinned", "ALTER TABLE messages DROP COLUMN attachments",
            "ALTER TABLE messages DROP COLUMN input_id")))
        for _ in range(2):
            store = Store(self.store.path)
            self.addCleanup(store.close)
            self.assertEqual((store.get_task(task.id), store.get_call(call.id)), (task_now := store.get_task(task.id), call))
            self.assertFalse(task_now.pinned)
        store.add_user_message(task.id, "hello")
        self.assertEqual(len(store.pending_messages(task.id)), 1)

    def test_a_task_that_the_older_one_ended_still_gets_its_message(self):
        task, other = self.running(), self.store.create_task("other", "C:\\w")
        self.store.add_user_message(task.id, "unread")
        self.store.add_user_message(other.id, "for later")
        self.older(("UPDATE tasks SET status='done' WHERE id=?", (task.id,)))
        self.assertEqual(self.store.settle_messages(), 1)
        self.assertEqual([item.content for item in self.store.messages(task.id)], ["Do it", "unread"])
        self.assertEqual(self.store.get_task(task.id).status, TaskStatus.DONE)  # nothing starts by itself
        self.assertEqual(self.store.unanswered_tasks(), [task.id])  # but the page can say so
        self.assertEqual(len(self.store.pending_messages(other.id)), 1)
        self.assertEqual(self.store.settle_messages(), 0)


class LeftoverTests(StoreCase):
    """What steps leave for the user: files, full outputs, pictures."""

    def done(self, task, files=(), **options):
        (call,) = self.store.append_assistant(task.id, "", [ToolCallRequest("", "write", "{}")], {})
        self.store.finish_call(call.id, CallState.DONE, "r", "r", files=files, **options)
        return call.id

    def test_each_file_once_with_its_net_change(self):
        task = self.running()
        self.done(task, [{"path": "C:\\w\\new", "change": "created", "sha256": "1"}, {"path": "C:\\w\\old", "change": "changed", "kept": "k1"},
                         {"path": "C:\\w\\gone", "change": "deleted", "kept": "k2"}, {"path": "C:\\w\\back", "change": "deleted"}])
        last = self.done(task, [{"path": "C:\\W\\NEW", "change": "changed", "sha256": "2", "kept": "k3"},
                                {"path": "C:\\w\\old", "change": "changed", "kept": "k4"}, {"path": "C:\\w\\back", "change": "created"},
                                {"path": "C:\\w\\dir", "change": "created", "folder": True}])
        files = self.store.task_files(task.id)
        self.assertEqual([(item.path, item.change, item.kept, item.sha256, item.folder) for item in files], [
            ("C:\\W\\NEW", "created", "k3", "2", False), ("C:\\w\\old", "changed", "k1", None, False),
            ("C:\\w\\gone", "deleted", "k2", None, False), ("C:\\w\\back", "changed", None, None, False),
            ("C:\\w\\dir", "created", None, None, True)])
        numbers = [item.n for item in files]
        self.assertEqual((files[0].call_id, len(set(numbers))), (last, 5))
        self.done(task, [{"path": "C:\\w\\old", "change": "deleted"}])
        self.assertEqual([item.n for item in self.store.task_files(task.id)], numbers)  # an address stays right
        self.assertEqual(self.store.task_file(task.id, numbers[1]).change, "deleted")
        self.assertIsNone(self.store.task_file(task.id, 999))
        self.assertIsNone(self.store.task_file("other", numbers[1]))

    def test_nonsense_from_a_tool_loses_nothing(self):
        task = self.running()
        good = {"path": "C:\\w\\a", "change": "created", "kept": 5, "folder": "yes"}
        call = self.done(task, [None, "x", {}, {"path": 5, "change": "created"}, {"path": "a", "change": "moved"}, good])
        self.assertEqual(self.store.get_call(call).state, CallState.DONE)
        self.assertEqual([(item.path, item.kept, item.folder) for item in self.store.task_files(task.id)], [("C:\\w\\a", None, False)])
        for files in (None, 5, "abc", {"a": 1}):
            self.done(task, files)
        self.done(task, [good] * 1001)
        self.assertEqual(self.store._con().execute("SELECT COUNT(*) FROM call_files").fetchone()[0], 1001)

    def test_records_in_the_order_of_the_history(self):
        task = self.running()
        one, plain = self.done(task, output="one.txt"), self.done(task)
        two = self.done(task, images=["two-0.png", "two-1.png"])
        found = self.store.call_records(task.id)
        self.assertEqual(list(found), [one, two])
        self.assertEqual((found[one].output, found[one].images, found[two].output, found[two].images),
                         ("one.txt", [], None, ["two-0.png", "two-1.png"]))
        self.assertNotIn(plain, found)
        self.store.set_task_status(task.id, TaskStatus.DONE)
        self.store.delete_task(task.id)
        self.assertEqual((self.store.call_records(task.id), self.store.task_files(task.id)), ({}, []))


class SecretTests(StoreCase):
    KEY = 'fake"key-\\for-tests'

    def hide(self, key):
        from buddy.audit import AuditLog
        from buddy.config import Config
        config = Config(path=self.folder / "other" / "config.toml", data_dir=self.folder / "other")
        with mock.patch.dict(os.environ, {"BUDDY_API_KEY": key}):
            audit = AuditLog(config)
            audit.add_secret(key)
        self.store.hide_secrets(audit.mask_secrets)

    def test_the_key_is_never_saved(self):
        self.hide(self.KEY)
        task = self.running(f"use {self.KEY} please", title=f"title {self.KEY}")
        escaped = "".join(f"\\u{ord(char):04x}" for char in self.KEY)
        (one, two, three) = self.store.append_assistant(task.id, f"ok {self.KEY}", [
            ToolCallRequest("1", "run", json.dumps({"command": f"x {self.KEY} y"})),
            ToolCallRequest("2", "run", '{"command": ["x %s"], "n": 5}' % escaped),
            ToolCallRequest("3", "run", f"not json {self.KEY}")], {})
        for call in (one, two, three):  # never a changed call that could still run
            self.assertRegex(call.arguments, r"^\(held the API key: \d+ characters were left out\)$")
        self.store.set_call_state(one.id, CallState.RUNNING)
        question = self.store.create_approval(task.id, one.id, ApprovalKind.QUESTION, "?", self.KEY, (),
                                              TaskStatus.WAITING_INPUT)
        self.store.decide_approval(question.id, ApprovalStatus.ANSWERED, "user", f"it is {self.KEY}")
        self.store.finish_call(one.id, CallState.DONE, f"r {self.KEY}", f"m {self.KEY}")
        self.store.request_cancel(task.id)
        self.store.continue_task(task.id, f"again {self.KEY}")
        self.store.add_user_message(task.id, f"waiting {self.KEY}", [{"path": "C:\\w\\a", "name": self.KEY, "size": 1}])
        self.store.rename_task(task.id, f"named {self.KEY}")
        self.store.add_note(self.KEY, self.KEY, [self.KEY])
        self.store.add_schedule(self.KEY, self.KEY, "C:\\w", "interval", "3600")
        # While the store is open, its log still holds every version of every page that was written.
        files = {f"open {name}": data for name, data in read_all(self.folder, "buddy.db-wal").items()}
        self.assertEqual(len(files), 1)
        self.store.close()
        files.update(read_all(self.folder, "buddy.db*"))
        for name in ("open buddy.db-wal", "buddy.db"):
            self.assertIn(b"please", files[name])  # the right data was read
        for name, data in files.items():
            for form in (self.KEY, json.dumps(self.KEY)[1:-1], escaped):
                self.assertNotIn(form.encode(), data, name)

    def test_a_held_file_is_waited_for_and_never_taken_as_clean(self):
        self.store.create_task("please", "C:\\w")
        with held(self.folder / "buddy.db-wal"):
            self.store.close()
            with self.assertRaises(PermissionError):
                (self.folder / "buddy.db-wal").read_bytes()
            with self.assertRaises(PermissionError):
                read_all(self.folder, "buddy.db*", seconds=0.2)
            seen = []
            reader = threading.Thread(target=lambda: seen.append(read_all(self.folder, "buddy.db*")))
            reader.start()
            time.sleep(0.3)
            self.assertEqual(seen, [])
        reader.join(10)
        self.assertEqual(list(seen[0]), ["buddy.db"])
        self.assertIn(b"please", seen[0]["buddy.db"])

    def test_a_title_cut_from_the_prompt_holds_no_part_of_the_key(self):
        """The title ends after 77 characters, which is in the middle of the key here."""
        key = "fakekey" * 6
        self.hide(key)
        prompt = "x" * 60 + " " + key
        titles = [self.store.create_task(prompt, "C:\\w").title,
                  self.store.add_schedule("", prompt, "C:\\w", "interval", "3600").title]
        for title in titles:
            self.assertNotIn("fakekey", title)
            self.assertIn("[redacted]", title)


class RetentionTests(StoreCase):
    def test_only_old_finished_families_go(self):
        def end(task):
            self.store.set_task_status(task.id, TaskStatus.DONE)
            with self.store._tx() as con:
                con.execute("UPDATE tasks SET finished_at=? WHERE id=?", (time.time() - 100, task.id))
        finished, fresh, (waiting, _, approval) = self.running("old"), self.running("new"), self.waiting()
        end(finished)
        self.store.set_task_status(fresh.id, TaskStatus.DONE)
        parent, (call,) = self.with_calls()
        self.store.set_call_state(call.id, CallState.RUNNING)
        child, other = self.store.create_children(parent.id, call.id, [{"prompt": "c"}, {"prompt": "d"}])
        end(child)
        self.store.add_note("n", "b")
        self.assertEqual(self.store.delete_finished_tasks(time.time() - 50), [finished.id])
        self.assertIsNone(self.store.get_task(finished.id))
        self.assertEqual(self.store.messages(finished.id, include_archived=True), [])
        for task in (fresh, waiting, parent, child):
            self.assertIsNotNone(self.store.get_task(task.id))
            self.assertTrue(self.store.messages(task.id))
        self.assertEqual(self.store.list_approvals()[0].id, approval.id)
        self.assertEqual(len(self.store.search_notes("")), 1)
        end(other)
        end(parent)
        self.assertEqual(self.store.descendants(parent.id), [child.id, other.id])
        self.store.pin_task(child.id, True)  # one of them keeps its whole family
        self.assertEqual(self.store.delete_finished_tasks(time.time() - 50), [])
        self.store.pin_task(child.id, False)
        self.assertEqual(set(self.store.delete_finished_tasks(time.time() - 50)), {parent.id, child.id, other.id})

    def test_one_finished_task_goes_with_its_subtasks(self):
        other, (waiting, _, _) = self.running("other"), self.waiting()
        self.store.set_task_status(other.id, TaskStatus.DONE)
        parent, (call,) = self.with_calls()
        self.store.set_call_state(call.id, CallState.RUNNING)
        child, = self.store.create_children(parent.id, call.id, [{"prompt": "c"}])
        for unfinished in (parent, waiting):
            with self.assertRaisesRegex(Conflict, "Cancel it first"):
                self.store.delete_task(unfinished.id)
        self.store.set_task_status(parent.id, TaskStatus.FAILED)
        with self.assertRaisesRegex(Conflict, "Cancel it first"):
            self.store.delete_task(parent.id)  # its subtask still works
        self.store.set_task_status(child.id, TaskStatus.DONE)
        with self.assertRaisesRegex(Conflict, "main task"):
            self.store.delete_task(child.id)
        self.assertEqual(self.store.delete_task(parent.id), [parent.id, child.id])
        for gone in (parent, child):
            self.assertIsNone(self.store.get_task(gone.id))
            self.assertEqual(self.store.messages(gone.id, include_archived=True), [])
            self.assertEqual(self.store.events_after(0, task_id=gone.id), [])
        self.assertIsNone(self.store.get_call(call.id))
        for kept in (other, waiting):
            self.assertTrue(self.store.messages(kept.id))
        with self.assertRaises(NotFound):
            self.store.delete_task(parent.id)


class RestoredTests(StoreCase):
    def test_nothing_from_a_restored_copy_is_trusted(self):
        parked, call, approval = self.waiting()
        asked, question_call, question = self.waiting(ApprovalKind.QUESTION)
        queued = self.store.create_task("queued", "C:\\w")
        past = time.time() - 5000
        hourly = self.store.add_schedule("", "a", "C:\\w", "interval", "3600", next_run_at=past)
        once = self.store.add_schedule("", "b", "C:\\w", "once", "2020-01-01T00:00", next_run_at=past)
        later = self.store.add_schedule("", "c", "C:\\w", "interval", "3600")
        rule = self.store.add_rule("write", "any", "")
        self.store.approve_skill("s", "ab")
        self.store.set_setting(ALL_COMMANDS_KEY, {"on": True, "by": "page", "at": 1.0})
        for key in ("tray.icon", "tray.words", "context.instructions"):
            self.store.set_setting(key, {"text": "mine"})
        before = self.store.last_event_seq()

        self.assertTrue(self.store.distrust_restored_work())  # commands were allowed, and are not any more
        self.assertIsNone(self.store.get_setting(ALL_COMMANDS_KEY))
        self.assertEqual((self.store.get_setting("tray.icon"), self.store.get_setting("tray.words")), (None, None))
        self.assertEqual(self.store.get_setting("context.instructions"), {"text": "mine", "from_copy": True})  # they grant nothing
        changed = [event.payload.get("key") for event in self.store.events_after(before)]
        self.assertLessEqual({ALL_COMMANDS_KEY, "tray.icon", "tray.words"}, set(changed))
        self.assertEqual(self.store.get_call(call.id).state, CallState.RUNNING)
        self.assertEqual(self.store.get_approval(approval.id).status, ApprovalStatus.CANCELLED)
        self.assertEqual(self.store.get_task(parked.id).status, TaskStatus.QUEUED)
        self.assertEqual([item.id for item in self.store.list_approvals()], [question.id])
        self.assertEqual(self.store.get_task(asked.id).status, TaskStatus.WAITING_INPUT)
        self.assertEqual(self.store.get_task(queued.id).status, TaskStatus.QUEUED)
        self.assertTrue(self.store.get_setting("runner.paused"))
        self.assertGreater(self.store.get_schedule(hourly.id).next_run_at, time.time())
        self.assertFalse(self.store.get_schedule(once.id).enabled)
        self.assertEqual(self.store.get_schedule(later.id), later)
        self.assertEqual(self.store.due_schedules(time.time()), [])
        self.assertIsNone(self.store.skill_hash("s"))

        self.assertEqual(self.store.list_rules(), [])
        self.assertEqual(self.store.unconfirmed_rules(), [rule])
        other = self.store.add_rule("click", "any", "")
        self.assertFalse(self.store.distrust_restored_work())  # a second restore keeps what still waits
        self.assertEqual(self.store.unconfirmed_rules(), [rule, other])
        self.assertEqual(self.store.confirm_rule(rule.id).tool, "write")
        self.assertTrue(self.store.drop_unconfirmed_rule(other.id))
        self.assertFalse(self.store.drop_unconfirmed_rule(other.id))
        with self.assertRaises(NotFound):
            self.store.confirm_rule(other.id)
        self.assertEqual(([item.tool for item in self.store.list_rules()], self.store.unconfirmed_rules()), (["write"], []))


class ApprovalTests(StoreCase):
    def test_parks_and_queues_again(self):
        task, call, approval = self.waiting()
        self.assertEqual(self.store.get_task(task.id).status, TaskStatus.WAITING_APPROVAL)
        self.assertEqual(self.store.get_call(call.id).state, CallState.WAITING)
        self.assertEqual([item.id for item in self.store.list_approvals()], [approval.id])
        decided = self.store.decide_approval(approval.id, ApprovalStatus.APPROVED, "user")
        self.assertEqual((decided.status, decided.decided_by), (ApprovalStatus.APPROVED, "user"))
        self.assertEqual(self.store.get_call(call.id).state, CallState.APPROVED)
        self.assertEqual(self.store.claim_next_task().id, task.id)

    def test_denial_reaches_the_model(self):
        task, call, approval = self.waiting()
        self.store.decide_approval(approval.id, ApprovalStatus.DENIED, "user", answer="wrong folder")
        self.assertEqual(self.store.get_call(call.id).state, CallState.DENIED)
        self.assertIn("wrong folder", self.store.messages(task.id)[-1].content)

    def test_denied_recovery_says_unknown(self):
        task, call, approval = self.waiting(ApprovalKind.RECOVERY)
        self.store.decide_approval(approval.id, ApprovalStatus.DENIED, "user")
        self.assertEqual(self.store.get_call(call.id).state, CallState.ERROR)
        self.assertIn("outcome is unknown", self.store.messages(task.id)[-1].content)

    def test_question(self):
        task, call, approval = self.waiting(ApprovalKind.QUESTION)
        self.assertEqual(self.store.get_task(task.id).status, TaskStatus.WAITING_INPUT)
        for wrong in (ApprovalStatus.APPROVED, ApprovalStatus.CANCELLED, ApprovalStatus.PENDING):
            with self.assertRaises(ValueError):
                self.store.decide_approval(approval.id, wrong, "user")
        self.store.decide_approval(approval.id, ApprovalStatus.ANSWERED, "user", "blue")
        self.assertEqual(self.store.get_call(call.id).state, CallState.SUSPENDED)
        self.assertEqual(self.store.approval_for_call(call.id).answer, "blue")

    def test_only_one_of_many_decisions_counts(self):
        for _ in range(10):
            task, call, approval = self.waiting()
            choices = [ApprovalStatus.APPROVED, ApprovalStatus.DENIED] * 4
            results = together(8, lambda index: self.store.decide_approval(approval.id, choices[index], str(index)))
            winners = [result for result in results if not isinstance(result, Exception)]
            self.assertEqual(len(winners), 1)
            self.assertEqual(sum(isinstance(result, Conflict) for result in results), 7)
            expected = CallState.APPROVED if winners[0].status is ApprovalStatus.APPROVED else CallState.DENIED
            self.assertEqual(self.store.get_call(call.id).state, expected)
            self.store.request_cancel(task.id)

    def test_decision_racing_a_cancel(self):
        seen = Counter()
        for round_number in range(30):
            task, call, approval = self.waiting()

            def act(index):
                if index == round_number % 2:
                    return self.store.request_cancel(task.id)
                return self.store.decide_approval(approval.id, ApprovalStatus.APPROVED, "user")

            results = together(2, act)
            decision = results[1 - round_number % 2]
            seen[type(decision).__name__] += 1
            self.assertEqual(self.store.get_task(task.id).status, TaskStatus.CANCELLED)
            self.assertIsNone(self.store.claim_next_task())
            self.assertTrue(self.store.get_call(call.id).state.finished)
            self.assertEqual(self.store.list_approvals(), [])
        self.assertEqual(sum(seen.values()), 30)
        self.assertLessEqual(set(seen), {"Approval", "Conflict"})

    def test_one_pending_approval_per_call(self):
        task, (call,) = self.with_calls()
        results = together(5, lambda index: self.store.create_approval(
            task.id, call.id, ApprovalKind.ACTION, "s", "d"))
        self.assertEqual(sum(isinstance(result, Conflict) for result in results), 4)

    def test_rule_must_have_been_offered(self):
        offer = RuleOffer("write", "folder", "C:\\work", "Always allow writes in C:\\work")
        _, _, approval = self.waiting(offers=[offer])
        with self.assertRaises(ValueError):
            self.store.decide_approval(approval.id, ApprovalStatus.APPROVED, "user",
                                       rule=RuleOffer("write", "folder", "C:\\", offer.label))
        with self.assertRaises(ValueError):
            self.store.decide_approval(approval.id, ApprovalStatus.DENIED, "user", rule=offer)
        self.assertEqual(self.store.list_rules(), [])
        self.store.decide_approval(approval.id, ApprovalStatus.APPROVED, "user", rule=offer)
        (rule,) = self.store.list_rules()
        self.assertEqual((rule.tool, rule.match, rule.value), ("write", "folder", "C:\\work"))


class ChildrenTests(StoreCase):
    def parent(self):
        task, (call,) = self.with_calls()
        self.store.set_call_state(call.id, CallState.RUNNING)
        return task, call

    def test_atomic_children(self):
        task, call = self.parent()
        children = self.store.create_children(task.id, call.id, [{"prompt": "a"}, {"prompt": "b", "title": "B"}])
        self.assertEqual([child.depth for child in children], [1, 1])
        self.assertEqual(self.store.get_task(task.id).status, TaskStatus.WAITING_CHILDREN)
        again = self.store.create_children(task.id, call.id, [{"prompt": "a"}, {"prompt": "b"}])
        self.assertEqual([child.id for child in again], [child.id for child in children])
        self.assertEqual(self.store.suspend_call(call.id, TaskStatus.WAITING_CHILDREN), TaskStatus.WAITING_CHILDREN)
        self.store.set_task_status(children[0].id, TaskStatus.DONE)
        self.assertEqual(self.store.get_task(task.id).status, TaskStatus.WAITING_CHILDREN)
        self.store.set_task_status(children[1].id, TaskStatus.FAILED)
        self.assertEqual(self.store.get_task(task.id).status, TaskStatus.QUEUED)

    def test_repeating_with_ended_children_does_not_wait_for_ever(self):
        task, call = self.parent()
        child = self.store.create_task("c", "C:\\w", parent_id=task.id, parent_call_id=call.id)
        self.store.set_task_status(child.id, TaskStatus.DONE)
        self.assertEqual(len(self.store.create_children(task.id, call.id, [{"prompt": "c"}])), 1)
        self.assertEqual(self.store.get_task(task.id).status, TaskStatus.QUEUED)

    def test_a_parent_never_waits_for_ended_children(self):
        """Children end while the same call creates them again after a crash, at every possible moment."""
        for number in range(30):
            task, call = self.parent()
            items = [{"prompt": "a"}, {"prompt": "b"}]
            ids = [self.store.create_task(item["prompt"], "C:\\w", parent_id=task.id, parent_call_id=call.id).id
                   for item in items]
            if number % 2:
                self.store.set_task_status(ids.pop(), TaskStatus.DONE)

            def act(index):
                if index < len(ids):
                    return self.store.set_task_status(ids[index], TaskStatus.DONE)
                self.store.create_children(task.id, call.id, items)
                return self.store.suspend_call(call.id, TaskStatus.WAITING_CHILDREN)

            self.assertFalse([item for item in together(len(ids) + 1, act) if isinstance(item, Exception)])
            self.assertEqual(self.store.get_task(task.id).status, TaskStatus.QUEUED)
            self.assertEqual(len(self.store.children_of_call(call.id)), 2)
            self.store.set_task_status(self.store.claim_next_task().id, TaskStatus.DONE)

    def test_child_that_ends_before_the_parent_waits(self):
        task, call = self.parent()
        child = self.store.create_task("c", "C:\\w", parent_id=task.id, parent_call_id=call.id, source="agent")
        self.store.set_task_status(child.id, TaskStatus.DONE)
        self.assertEqual(self.store.suspend_call(call.id, TaskStatus.WAITING_CHILDREN), TaskStatus.QUEUED)

    def test_finishing_races_suspending(self):
        for _ in range(25):
            task, call = self.parent()
            children = [self.store.create_task(str(n), "C:\\w", parent_id=task.id, parent_call_id=call.id)
                        for n in range(3)]

            def act(index):
                if index == 3:
                    return self.store.suspend_call(call.id, TaskStatus.WAITING_CHILDREN)
                return self.store.set_task_status(children[index].id, TaskStatus.DONE)

            self.assertFalse([item for item in together(4, act) if isinstance(item, Exception)])
            self.assertEqual(self.store.get_task(task.id).status, TaskStatus.QUEUED)
            self.assertEqual(self.store.claim_next_task().id, task.id)
            self.store.set_task_status(task.id, TaskStatus.DONE)


class ScheduleTests(StoreCase):
    def due(self, **options):
        return self.store.add_schedule("Daily", "report", "C:\\w", "interval", "3600",
                                       next_run_at=time.time() - 10, **options)

    def test_fires_once(self):
        item = self.due()
        later = time.time() + 3600
        tasks = [task for task in together(6, lambda _: self.store.fire_schedule(item.id, later)) if task]
        self.assertEqual(len(tasks), 1)
        self.assertEqual((tasks[0].source, tasks[0].schedule_id), ("schedule", item.id))
        self.assertEqual(self.store.get_schedule(item.id).next_run_at, later)

    def test_not_while_the_previous_task_is_open(self):
        item = self.due()
        task = self.store.fire_schedule(item.id, time.time() - 1)
        self.assertEqual(self.store.due_schedules(time.time()), [])
        self.assertIsNone(self.store.fire_schedule(item.id, time.time() + 9))
        self.store.request_cancel(task.id)
        self.assertEqual([found.id for found in self.store.due_schedules(time.time())], [item.id])

    def test_last_run_turns_it_off(self):
        item = self.due()
        self.store.fire_schedule(item.id, None)
        self.assertFalse(self.store.get_schedule(item.id).enabled)

    def test_changes_plan_again(self):
        item = self.store.add_schedule("", "report", "C:\\w", "interval", "3600")
        self.assertAlmostEqual(item.next_run_at, time.time() + 3600, delta=5)
        self.assertIsNone(self.store.update_schedule(item.id, enabled=False).next_run_at)
        again = self.store.update_schedule(item.id, enabled=True, spec="7200")
        self.assertAlmostEqual(again.next_run_at, time.time() + 7200, delta=5)
        self.assertEqual(self.store.update_schedule(item.id, title="New").next_run_at, again.next_run_at)
        for bad in ({"spec": "x"}, {"kind": "yearly"}, {"prompt": " "}, {"created_at": 1}):
            with self.assertRaises(ValueError, msg=str(bad)):
                self.store.update_schedule(item.id, **bad)
        with self.assertRaises(ValueError):
            self.store.add_schedule("", "x", "C:\\w", "once", "2001-01-01T00:00")
        self.assertTrue(self.store.delete_schedule(item.id))


class OtherTests(StoreCase):
    def test_rename_and_pin(self):
        task, other = self.running(), self.store.create_task("other", "C:\\w")
        self.assertEqual(self.store.rename_task(task.id, "  A better\n name ").title, "A better name")
        self.assertEqual(len(self.store.rename_task(task.id, "x" * 500).title), 200)
        for empty in ("", " \n"):
            with self.assertRaises(ValueError):
                self.store.rename_task(task.id, empty)
        seq = self.store.last_event_seq()
        self.assertTrue(self.store.pin_task(task.id, True).pinned)
        (event,) = self.store.events_after(seq)
        self.assertEqual((event.kind, event.payload["pinned"], event.payload["title"]), ("task", True, "x" * 200))
        self.assertEqual([item.id for item in self.store.list_tasks(pinned=True)], [task.id])
        self.assertEqual([item.id for item in self.store.list_tasks(pinned=False)], [other.id])
        self.assertEqual(len(self.store.list_tasks()), 2)
        self.assertEqual(self.store.get_task(task.id).status, TaskStatus.RUNNING)
        for change in (lambda: self.store.pin_task("none", True), lambda: self.store.rename_task("none", "x")):
            with self.assertRaises(NotFound):
                change()

    def test_which_task_wrote_a_note(self):
        mine, its = self.store.add_note("mine", "b"), self.store.add_note("its", "b", task_id="t1")
        self.assertEqual([(note.task_id, note.changed_by) for note in (mine, its)], [(None, None), ("t1", None)])
        with self.assertRaisesRegex(Conflict, "only a yes on a card"):
            self.store.update_note(mine.id, body="c", task_id="t2")
        with mock.patch.object(self.store, "_on_a_card", return_value=True):
            self.store.update_note(mine.id, body="c", task_id="t2")
        self.store.update_note(its.id, body="c", task_id="t2")
        for found in (self.store.search_notes(""), self.store.search_notes("c"), [self.store.get_note(note.id) for note in (mine, its)]):
            self.assertEqual({note.title: (note.task_id, note.changed_by) for note in found}, {"mine": (None, "t2"), "its": ("t1", "t2")})
        self.assertEqual(self.store.update_note(its.id, title="now the user").changed_by, None)
        self.assertEqual((self.store.get_note(its.id).task_id, self.store.get_note(its.id).changed_by), ("t1", None))
        self.store.delete_note(its.id)
        self.assertEqual(self.store._con().execute("SELECT COUNT(*) FROM note_tasks").fetchone()[0], 1)

    def test_fitting_notes(self):
        report = self.store.add_note("Monthly report layout", "Use the blue template.", ["reports"])
        kitchen = self.store.add_note("Kitchen", "The word report stands here once, among many others about cooking.")
        self.store.add_note("Garden", "Roses and the like")
        turkish = self.store.add_note("Rapor biçimi", "Mavi şablon")
        for fts in (self.store._fts, False):
            self.store._fts = fts
            notes, total = self.store.fitting_notes("Please write the monthly reports for me and send it")
            self.assertEqual(([note.id for note in notes], total), ([report.id, kitchen.id], 4), fts)
            self.assertEqual([note.id for note in self.store.fitting_notes("Aylık raporlarını hazırla")[0]], [turkish.id], fts)
            for nothing in ("", "the and for", "zebra", '"; DROP * ( OR NEAR', "% _ ' --"):
                self.assertEqual(self.store.fitting_notes(nothing), ([], 4), nothing)
            self.assertEqual(len(self.store.fitting_notes("report monthly", 1)[0]), 1)

    def test_turkish_letters(self):
        """The four kinds of i, and capital letters whose small form is two characters."""
        ids = [self.store.add_note(title, "b", tags).id for title, tags in (("İhracat faturaları", []), ("ISPARTA", ["Şehir"]), ("Çığ", []))]
        for fts in (self.store._fts, False):
            self.store._fts = fts
            for number, texts in enumerate((("ihracat belgesi", "İHRACAT", "IHRACAT", "ıhracat"), ("ısparta", "Isparta gezisi", "isparta", "ŞEHİR"), ("ÇIĞ", "çığ", "cig"))):
                for text in texts:
                    self.assertEqual([note.id for note in self.store.fitting_notes(text)[0]], [ids[number]], (fts, text))
                    self.assertEqual(self.store.search_notes(text)[0].id, ids[number], (fts, text))

    def test_what_the_user_has_looked_at(self):
        """The store decides it from the card of this very call, never from what a tool says."""
        mine = self.store.add_note("alpha", "b")
        self.assertEqual((mine.looked, mine.own), (True, True))
        task, call, approval = self.waiting()
        by_rule = self.store.add_note("alpha", "b", task_id=task.id, call_id=call.id)
        self.assertEqual((by_rule.looked, by_rule.own), (False, False), "the card still waits")
        self.store.decide_approval(approval.id, ApprovalStatus.APPROVED, "user")
        for wrong in ({"task_id": "other", "call_id": call.id}, {"task_id": task.id, "call_id": "other"}, {"task_id": task.id}):
            self.assertFalse(self.store.add_note("alpha", "b", **wrong).looked, wrong)
        carded = self.store.add_note("alpha", "b", task_id=task.id, call_id=call.id)
        self.assertEqual((carded.looked, carded.own), (True, False))
        self.assertEqual({note.id for note in self.store.fitting_notes("alpha")[0]}, {mine.id, carded.id})
        self.assertEqual(self.store.fitting_notes("alpha")[1], 6, "but they are counted")
        self.assertEqual((len(self.store.search_notes("alpha")), len(self.store.notes_to_look_at()), self.store.count_notes_to_look_at()), (6, 4, 4))
        self.assertFalse(self.store.update_note(carded.id, body="by a rule", task_id=task.id).looked)
        for change in (lambda: self.store.update_note(mine.id, body="x", task_id=task.id), lambda: self.store.delete_note(mine.id, task_id=task.id)):
            with self.assertRaisesRegex(Conflict, "only a yes on a card"):
                change()
        changed = self.store.update_note(mine.id, body="x", task_id=task.id, call_id=call.id)
        self.assertEqual((changed.looked, changed.own), (True, True), "it stays the user's")
        self.assertEqual(self.store.get_note(mine.id), changed)

    def test_keeping_a_note(self):
        note = self.store.add_note("alpha", "one", task_id="t")
        seen = {name: getattr(note, name) for name in ("title", "body", "tags", "buddy_id")}
        self.store.update_note(note.id, body="two", task_id="t")
        with self.assertRaisesRegex(Conflict, "changed meanwhile"):
            self.store.keep_note(note.id, expect=seen)
        self.assertFalse(self.store.get_note(note.id).looked)
        kept = self.store.keep_note(note.id, expect={**seen, "body": "two"})
        self.assertEqual((kept, kept.looked, kept.own), (self.store.get_note(note.id), True, True))
        with self.assertRaises(Conflict):
            self.store.update_note(note.id, body="three", task_id="t")
        with self.assertRaises(NotFound):
            self.store.keep_note("none", expect={})
        self.assertTrue(self.store.delete_note(note.id))
        self.assertEqual(self.store._con().execute("SELECT COUNT(*) FROM note_checks").fetchone()[0], 0)

    def test_the_user_and_a_task_at_the_same_moment(self):
        """Keeping or saving against a change by a rule: one is refused, and the user's text never goes."""
        for round in range(15):
            note = self.store.add_note("t", "one", task_id="t")
            seen = {"body": "one"}
            user = (lambda: self.store.keep_note(note.id, expect=seen)) if round % 2 else (lambda: self.store.update_note(note.id, body="mine", expect=seen))
            task = lambda: self.store.update_note(note.id, body="its", task_id="t")
            results = together(2, lambda index: (user, task)[index]())
            now = self.store.get_note(note.id)
            self.assertEqual([isinstance(result, Conflict) for result in results].count(True), 1, results)
            if isinstance(results[0], Conflict):
                self.assertEqual((now.body, now.looked, now.own), ("its", False, False))
            else:
                self.assertEqual((now.body, now.looked, now.own), ("one" if round % 2 else "mine", True, True))

    def test_uses_of_skills(self):
        first, second = (self.store.create_task(text, "C:\\w") for text in "ab")
        self.store.approve_skill("tidy", "h")
        self.store.approve_skill("new", "h")
        for task, sha256 in ((first, "h"), (first, "h2"), (second, "h2")):
            self.store.use_skill("tidy", sha256, task.id)
        uses = self.store.skill_uses()
        self.assertEqual([(uses[name]["used"], uses[name]["failed"], uses[name]["last"] is None) for name in ("tidy", "new")], [(2, 0, False), (0, 0, True)])
        for task, status in ((first, TaskStatus.FAILED), (second, TaskStatus.DONE)):
            self.store.claim_next_task()
            self.store.set_task_status(task.id, status)
        self.assertEqual(self.store.skill_uses()["tidy"]["failed"], 1)
        self.store.delete_task(first.id)
        self.assertEqual({name: self.store.skill_uses()["tidy"][name] for name in ("used", "failed")}, {"used": 2, "failed": 1}, "it stays counted")
        self.store.use_skill("neat", "h", second.id)
        self.store.rename_skill("tidy", "neat", "h2")
        self.assertEqual((self.store.skill_uses()["neat"]["used"], "tidy" in self.store.skill_uses()), (2, False))
        self.store.forget_skill_uses("neat")
        self.assertEqual(self.store.skill_uses()["neat"]["used"], 0)
        # Nobody counted before the first start with this table, so an old approval is no sign of a skill that nobody needs.
        self.store._con().execute("UPDATE skills SET approved_at=1")
        self.assertGreater(self.store.skill_uses()["new"]["quiet"], time.time() - 100)

    def test_notes(self):
        first = self.store.add_note("Printer", "The printer is on floor two", ["office"])
        self.store.add_note("Lunch", "Soup on Monday")
        for query in ("print", "FLOOR two", "office", 'printer" OR *'):
            self.assertEqual(self.store.search_notes(query)[0].id, first.id, query)
        self.assertEqual(self.store.search_notes("nothing"), [])
        self.assertEqual(self.store.search_notes("!!!"), [])
        self.assertEqual(len(self.store.search_notes("")), 2)
        self.store.update_note(first.id, body="gone")
        self.assertEqual(self.store.search_notes("floor"), [])
        self.assertTrue(self.store.delete_note(first.id))
        self.assertIsNone(self.store.get_note(first.id))

    def test_note_search_without_fts(self):
        self.store._fts = False
        note = self.store.add_note("100% done", "x")
        self.store.add_note("other", "y")
        self.assertEqual([item.id for item in self.store.search_notes("100% done")], [note.id])
        self.assertEqual(self.store.search_notes("%"), [note])

    def test_events_are_in_the_same_transaction(self):
        task = self.store.create_task("x", "C:\\w")
        seen = self.store.last_event_seq()
        with self.assertRaises(RuntimeError):
            with self.store._tx() as con:
                self.store._queue(con, task.id)
                raise RuntimeError
        self.assertEqual(self.store.last_event_seq(), seen)
        self.store.claim_next_task()
        events = self.store.events_after(seen, task_id=task.id)
        self.assertEqual([(event.kind, event.payload["status"]) for event in events], [("task", "running")])

    def test_waiting_for_events(self):
        seen = self.store.last_event_seq()
        self.assertFalse(self.store.wait_for_event(seen, 0.05))
        threading.Timer(0.1, self.store.add_event, (None, "x", {})).start()
        self.assertTrue(self.store.wait_for_event(seen, 5))

    def test_settings_sessions_skills(self):
        self.store.set_setting("k", {"secret": "value"})
        self.assertEqual(self.store.get_setting("k"), {"secret": "value"})
        self.assertNotIn("value", str(self.store.events_after(0)))
        self.store.set_setting("k", None)
        self.assertEqual(self.store.get_setting("k", 5), 5)
        self.store.add_session("h1", time.time() + 50, {"a": 1})
        self.store.add_session("h2", time.time() - 1)
        self.assertEqual(self.store.get_session("h1")["data"], {"a": 1})
        self.assertIsNone(self.store.get_session("h2"))
        self.assertEqual(self.store.purge_sessions(), 1)
        self.assertEqual(self.store.purge_sessions(everyone=True), 1)
        self.store.approve_skill("s", "ab")
        self.assertEqual(self.store.skill_hash("s"), "ab")
        self.store.revoke_skill("s")
        self.assertIsNone(self.store.skill_hash("s"))

    def test_settings_and_sessions_with_a_condition(self):
        self.store.set_setting("password", "old")
        self.assertTrue(self.store.add_session("a", time.time() + 50, expect={"password": "old"}))
        self.assertFalse(self.store.set_settings({"password": "x", "other": 1}, expect={"password": "wrong"}))
        self.assertFalse(self.store.set_settings({"password": "x"}, expect={"password": "old", "other": 1}))
        self.assertEqual((self.store.get_setting("password"), self.store.get_setting("other")), ("old", None))
        self.assertIsNotNone(self.store.get_session("a"))
        seen = self.store.last_event_seq()
        self.assertTrue(self.store.set_settings({"password": "new", "other": None}, end_sessions=True,
                                                expect={"password": "old", "other": None}))
        self.assertIsNone(self.store.get_session("a"))
        self.assertEqual([event.payload for event in self.store.events_after(seen)], [{"key": "password"}, {"key": "other"}])
        self.assertFalse(self.store.add_session("b", time.time() + 50, expect={"password": "old"}))
        self.assertIsNone(self.store.get_session("b"))

    def test_no_session_survives_a_password_change_at_the_same_moment(self):
        for number in range(40):
            self.store.set_setting("password", number)
            def act(index):
                if index == 0:
                    return self.store.set_settings({"password": "new"}, expect={"password": number}, end_sessions=True)
                return self.store.add_session(f"s{index}", time.time() + 50, expect={"password": number})
            self.assertIs(together(4, act)[0], True)
            self.assertEqual([self.store.get_session(f"s{index}") for index in (1, 2, 3)], [None] * 3)

    def test_rules(self):
        first = self.store.add_rule("write", "any", "")
        self.assertEqual(self.store.add_rule("write", "any", "").id, first.id)
        for tool, match in (("write", "regex"), ("*", "any"), ("", "any")):
            with self.assertRaises(ValueError):
                self.store.add_rule(tool, match, "")
        self.assertTrue(self.store.delete_rule(first.id))
        self.assertFalse(self.store.delete_rule(first.id))

    def test_a_rule_is_stored_exactly_or_not_at_all(self):
        for value in ("del a\ud800b", "\udfff"):
            with self.assertRaises(ValueError):
                self.store.add_rule("run_command", "exact", value)
        self.assertEqual(self.store.list_rules(), [])

    def test_connections_of_ended_threads_are_closed(self):
        together(20, lambda _: self.store.list_tasks())
        self.assertLessEqual(len(self.store._open), 2)


if __name__ == "__main__":
    unittest.main()
