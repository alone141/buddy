"""File tools, alone and through the real loop, policy and store. ``Bench`` also serves the other tool tests."""

from __future__ import annotations

import _winapi
import json
import os
import random
import re
import sys
import threading
import time
import types
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest import mock

from buddy import paths
from buddy import tools as tools_package
from buddy.tools import files as files_module
from buddy.audit import AuditLog
from buddy.config import Browser, Config, Files, Limits
from buddy.loop import AgentLoop
from buddy.paths import PathError
from buddy.policy import Policy
from buddy.processes import ProcessManager, ProcessResult
from buddy.skills import SkillLibrary
from buddy.store import Store
from buddy.tools import build_tools, text_diff, visible, visible_line
from buddy.tools.files import _ansi_encoding, decode_text, glob_matcher
from buddy.types import (ApprovalStatus, CallState, LLMReply, Suspend, Task, TaskStatus, ToolCall, ToolCallRequest,
                         ToolContext, ToolResult)
from tests.test_paths import temp_folder


class Script:
    """A model that says what the test wrote down, one reply per call."""

    def __init__(self) -> None:
        self.replies: list[Any] = []

    def complete(self, messages: Any, tools: Any, cancel: Any, task_id: str) -> LLMReply:
        reply = self.replies.pop(0) if self.replies else "finished"
        if isinstance(reply, str):
            return LLMReply(reply, [], "stop", 1, 1)
        return LLMReply("", [ToolCallRequest(f"p{number}", name, json.dumps(args))
                             for number, (name, args) in enumerate(reply)], "tool_calls", 1, 1)


class Bench(unittest.TestCase):
    limits = Limits()

    def setUp(self) -> None:
        self.root = temp_folder(self, "buddy tools ")
        self.work = self.root / "work"
        self.data = self.work / ".buddy"
        self.outside = self.root / "outside"
        for folder in (self.work, self.data, self.outside):
            folder.mkdir()
        self.config = Config(path=self.work / "config.toml", data_dir=self.data, files=Files(allowed=[self.work]),
                             limits=self.limits, browser=Browser(enabled=False))
        self.connect()

    def connect(self) -> None:
        """Everything that a start of Buddy creates. Calling it again is a restart."""
        self.store = Store(self.data / "buddy.db")
        self.addCleanup(self.store.close)
        self.processes = ProcessManager(self.config)
        self.addCleanup(self.processes.kill_all)
        self.skills = SkillLibrary(self.config, self.store)
        self.services = {"processes": self.processes, "skills": self.skills}
        self.tools = build_tools(self.config)
        self.audit = AuditLog(self.config)
        self.model = Script()
        self.loop = AgentLoop(self.config, self.store, self.audit, self.model, self.tools, Policy(self.store),
                              self.services)

    def write(self, name: str, content: str | bytes) -> Path:
        path = self.work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
        return path

    # One tool, called directly

    def context(self, name: str = "read_file", args: dict[str, Any] | None = None) -> ToolContext:
        task = self.store.create_task("test", self.work)
        while self.store.get_task(task.id).status is not TaskStatus.RUNNING:
            self.store.claim_next_task()
        call = self.store.append_assistant(task.id, "", [ToolCallRequest("p", name, json.dumps(args or {}))])[0]
        self.store.set_call_state(call.id, CallState.RUNNING)
        return ToolContext(task.id, call.id, 0, self.work, self.config, self.store, self.audit, threading.Event(),
                           self.services, time.monotonic() + 600)

    def call(self, name: str, ctx: ToolContext | None = None, /, **args: Any) -> ToolResult | Suspend:
        """What happens when policy allows the call without asking."""
        ctx = ctx or self.context(name, args)
        tool = self.tools[name]
        refusal = tool.forbid(args, ctx) if tool.forbid else None
        return ToolResult(refusal, is_error=True) if refusal else tool.run(args, ctx)

    def ok(self, name: str, /, **args: Any) -> str:
        result = self.call(name, **args)
        self.assertFalse(result.is_error, result.text)
        return result.text

    def fails(self, name: str, words: str, /, **args: Any) -> None:
        result = self.call(name, **args)
        self.assertTrue(result.is_error, result.text)
        self.assertRegex(result.text, words)

    def detail(self, name: str, /, **args: Any) -> str:
        return self.tools[name].detail(args, self.context(name, args))

    # A whole task, through the real loop

    def begin(self, *replies: Any) -> Task:
        self.model.replies = list(replies)
        task = self.store.create_task("test", self.work)
        return self.advance(task)

    def advance(self, task: Task) -> Task:
        """Run this task until it waits or ends."""
        while True:
            current = self.store.get_task(task.id)
            if current.status is not TaskStatus.QUEUED:
                return current
            claimed = self.store.claim_next_task()
            self.loop.run(claimed, threading.Event())

    def pending(self) -> Any:
        waiting = self.store.list_approvals()
        self.assertEqual(len(waiting), 1)
        return waiting[0]

    def approve(self, task: Task, **more: Any) -> Task:
        self.store.decide_approval(self.pending().id, ApprovalStatus.APPROVED, "user", **more)
        return self.advance(task)

    def last_call(self, task: Task) -> ToolCall:
        return self.store.calls(task.id)[-1]


class ReadTest(Bench):
    def test_line_ranges(self) -> None:
        self.write("a.txt", "one\r\ntwo\r\nthree\r\n")
        text = self.ok("read_file", path="a.txt")
        self.assertIn("3 lines, utf-8, CRLF", text)
        self.assertTrue(text.endswith("1\tone\n2\ttwo\n3\tthree"))
        self.assertTrue(self.ok("read_file", path="a.txt", start_line=2, end_line=2).endswith(")\n2\ttwo"))
        self.assertTrue(self.ok("read_file", path="a.txt", start_line=3, end_line=99).endswith("3\tthree"))
        self.fails("read_file", "are 3 lines", path="a.txt", start_line=4)
        self.fails("read_file", "nothing from line 3 to 2", path="a.txt", start_line=3, end_line=2)
        self.write("empty.txt", "")
        self.assertIn("is empty", self.ok("read_file", path="empty.txt"))

    def test_long_files_come_in_parts(self) -> None:
        self.write("long.txt", "".join(f"line {number} {'x' * 90}\n" for number in range(1, 1001)))
        text = self.ok("read_file", path="long.txt")
        self.assertLess(len(text), self.config.limits.tool_output_chars)
        following = int(re.search(r"Continue with start_line (\d+)", text).group(1))
        self.assertIn(f"\n{following}\tline {following} ", self.ok("read_file", path="long.txt", start_line=following))
        self.write("wide.txt", "y" * 100_000)
        self.assertIn("100,000 characters in all", self.ok("read_file", path="wide.txt"))

    def test_binary_missing_and_forbidden(self) -> None:
        self.write("a.bin", bytes(range(256)))
        self.fails("read_file", "not a text file", path="a.bin")
        self.fails("read_file", "does not exist", path="none.txt")
        self.fails("read_file", "is a folder", path=".")
        self.fails("read_file", "off limits", path=".buddy/buddy.db")
        self.fails("read_file", "outside the allowed", path="../outside/x")

    def test_encodings_survive_a_round_trip(self) -> None:
        text = "ağ€ line\nsecond"
        for encoding, bom in (("utf-8", b""), ("utf-8", b"\xef\xbb\xbf"), ("utf-16-le", b"\xff\xfe"),
                              ("utf-16-be", b"\xfe\xff"), ("utf-32-le", b"\xff\xfe\x00\x00")):
            file = decode_text(bom + text.encode(encoding))
            self.assertEqual((file.text, file.encoding, file.bom), (text, encoding, bom))
        self.assertIsNone(decode_text("text".encode("utf-16-le")))
        self.assertIsNone(decode_text(b"\xff\xfe\x00"))
        self.assertIsNone(decode_text(b"\x89PNG\r\n\x1a\n\x01\x02\x03"))

    def test_list_folder(self) -> None:
        self.write("b.txt", "12345")
        self.write("Sub/x.txt", "")
        _winapi.CreateJunction(str(self.outside), str(self.work / "out"))
        lines = self.ok("list_folder").splitlines()
        self.assertIn("(4 entries)", lines[0])
        self.assertTrue(any(line.startswith("Sub\\") for line in lines))
        self.assertTrue(any(line.startswith("b.txt  5 bytes") for line in lines))
        self.assertIn("out  (link)", lines)
        self.assertIn(".buddy  (off limits)", lines)
        self.fails("list_folder", "outside", path="out")
        self.fails("list_folder", "is a file", path="b.txt")
        self.fails("list_folder", "does not exist", path="none")


class FinishedFirst:
    """Stands in for the process manager: takes all input, and the search process ends as told."""

    def __init__(self, output: str = '{"more": false}\n', feed: int | None = None, **result: Any) -> None:
        self.output, self.feed = output, feed
        self.result = {"exit_code": 0, "seconds": 0.1, **result}

    def run(self, argv: Any, cwd: Any, stdin: Any = None, **_more: Any) -> ProcessResult:
        def take() -> None:
            for number, _part in enumerate(stdin, start=1):
                if number == self.feed:
                    break

        reader = threading.Thread(target=take)  # like the real one, which reads on a thread of its own
        reader.start()
        reader.join()
        return ProcessResult(output=self.output, **self.result)


class SearchTest(Bench):
    def setUp(self) -> None:
        super().setUp()
        self.write("a.py", "import os\nprint('Hello')\n")
        self.write("src/b.py", "x = 'hello şğ'\n")
        self.write("src/deep/c.txt", "hello\n")
        self.write("node_modules/d.py", "hello\n")
        self.write(".buddy/e.py", "hello\n")
        self.write("bin.dat", b"\0\1hello")
        (self.outside / "f.py").write_text("hello", encoding="utf-8")
        _winapi.CreateJunction(str(self.outside), str(self.work / "out"))

    def found(self, **args: Any) -> list[str]:
        return [line for line in self.ok("search_files", **args).splitlines()[1:] if not line.startswith("[")]

    def test_names(self) -> None:
        self.assertEqual(self.found(glob="*.py"), ["a.py", "src\\b.py"])
        self.assertEqual(self.found(glob="src/**"), ["src\\b.py", "src\\deep\\c.txt"])
        self.assertEqual(self.found(path="src", glob="*/c.*"), ["deep\\c.txt"])
        self.assertEqual(self.found(glob="none"), [])

    def test_lines(self) -> None:
        self.assertEqual(self.found(regex="hello"), ["src\\b.py:1: x = 'hello şğ'", "src\\deep\\c.txt:1: hello"])
        self.assertEqual(self.found(regex="^PRINT", ignore_case=True), ["a.py:2: print('Hello')"])
        self.assertIn("Stopped at 1 results", self.ok("search_files", regex="hello", max_results=1))
        self.assertIn("1 file or folder was skipped", self.ok("search_files", regex="hello"))
        self.fails("search_files", "not valid", regex="(")
        self.fails("search_files", "not a folder", path="a.py", regex="x")
        self.fails("search_files", "outside", path="out", regex="x")

    def test_a_slow_pattern_is_cut_off_and_nothing_else_stops(self) -> None:
        self.write("a_first.txt", "aaa\n")
        self.write("evil.txt", "a" * 60 + "!\n")
        ticks, stop = [], threading.Event()

        def tick() -> None:
            while not stop.wait(0.05):
                ticks.append(time.monotonic())

        thread = threading.Thread(target=tick)
        thread.start()
        started = time.monotonic()
        text = self.ok("search_files", glob="*.txt", regex="^(a+)+$", timeout_seconds=10)
        stop.set()
        thread.join()
        self.assertLess(time.monotonic() - started, 20)
        self.assertIn("a_first.txt:1: aaa", text)
        self.assertIn("Stopped after 10 seconds", text)
        self.assertLess(max(b - a for a, b in zip(ticks, ticks[1:])), 1)
        self.assertEqual(self.processes.list(), [])

    def test_cancel(self) -> None:
        self.write("evil.txt", "a" * 60 + "!\n")
        ctx = self.context()
        threading.Timer(1, ctx.cancel.set).start()
        result = self.call("search_files", ctx, regex="^(a+)+$", timeout_seconds=60)
        self.assertTrue(result.is_error)
        self.assertIn("was stopped", result.text)

    def test_a_monstrous_glob_is_refused_or_quick(self) -> None:
        for number in range(300):
            self.write(f"many/{number}.txt", "")
        for pattern in ("**/" * 1000 + "x", "**/" * 4000 + "*", "a/" * 60 + "b", "*a" * 2000, "?" * 501,
                        "**/a/" * 24 + "b", "*a" * 240 + "b", "[!a]*" * 90, "**/*a*b*c*d*e*f*g*h/" * 20):
            started = time.monotonic()
            self.assertIsInstance(self.call("search_files", glob=pattern, timeout_seconds=1), ToolResult)
            self.assertLess(time.monotonic() - started, 30, pattern[:20])
        self.assertIn(" 10 files", self.ok("search_files", path="many", glob="**/" * 40 + "?.txt"))

    def cut_after(self, names: int, cut: Any) -> Any:
        """Patch the glob so that ``cut`` happens at that name. Nothing here depends on the speed of the PC."""
        real, self.tested = files_module.glob_matcher, []

        def counting(pattern: str) -> Any:
            matches = real(pattern)

            def test(name: str) -> bool:
                self.tested.append(name)
                if len(self.tested) == names:
                    cut()
                return matches(name)
            return test

        return mock.patch.object(files_module, "glob_matcher", counting)

    def search_cut_short(self, how: str, processes: Any = None, **args: Any) -> str:
        """Search 100 files, and cancel or run out of time at the fifth. Checks that it goes no further."""
        ctx, late = self.context(), []
        clock = types.SimpleNamespace(monotonic=lambda: time.monotonic() + (1000 if late else 0))
        if processes is not None:
            ctx.services = {**ctx.services, "processes": processes}
        with self.cut_after(5, ctx.cancel.set if how == "cancel" else lambda: late.append(1)), \
                mock.patch.object(files_module, "time", clock):
            result = self.call("search_files", ctx, path="many", **args)
        self.assertEqual(len(self.tested), 5)
        self.assertTrue(result.is_error)
        self.assertFalse([thread.name for thread in threading.enumerate() if thread.name.startswith("input-")
                          and thread.join(5) is None and thread.is_alive()])
        return result.text

    def test_time_and_cancel_are_checked_for_every_name(self) -> None:
        for number in range(100):
            self.write(f"many/{number:03}.txt", "")
        # The second kind of search process ends normally before anybody looks at the cancel flag or the clock.
        for processes in (None, FinishedFirst()):
            for args in ({"glob": "none*"}, {"glob": "none*", "regex": "x"}):
                self.assertIn("was stopped", self.search_cut_short("cancel", processes, **args))
                self.assertIn("Stopped after 20 seconds", self.search_cut_short("time", processes, **args))

    def test_search_process_that_ends_early_is_not_an_empty_result(self) -> None:
        for number in range(5):
            self.write(f"many/{number}.txt", "x" * 100_000)
        for answer in (dict(output=""), dict(exit_code=1), dict(truncated=True), dict(feed=2), dict(killed=True, exit_code=None),
                       dict(output="[\"a\", 1"), dict(output="[\"a\", 1, \"x\"]\n", exit_code=3)):
            ctx = self.context()
            ctx.services = {**ctx.services, "processes": FinishedFirst(**answer)}
            result = self.call("search_files", ctx, path="many", regex="none")
            self.assertTrue(result.is_error, answer)
            self.assertRegex(result.text, "ended early|was stopped", answer)

    def test_folders_that_cannot_be_read_are_mentioned(self) -> None:
        self.write("many/deep/a.txt", "x")
        real = paths.folder_entries

        def refuse(path: Path, stopped: Any = None) -> Any:
            if path.name == "deep":
                raise PathError("no access")
            return real(path, stopped)

        with mock.patch.object(files_module.paths, "folder_entries", refuse):
            for args in ({}, {"regex": "x"}):
                self.assertIn("1 file or folder was skipped", self.ok("search_files", path="many", **args))

    def test_search_leaves_no_compiled_files(self) -> None:
        seen = []
        run = self.processes.run
        with mock.patch.object(self.processes, "run", lambda argv, *a, **k: seen.append(argv) or run(argv, *a, **k)):
            self.ok("search_files", regex="hello")
        self.assertIn("-B", seen[0][:seen[0].index("-c")])

    def test_regex_is_not_compiled_in_buddy(self) -> None:
        ctx = self.context()
        with mock.patch.object(files_module.re, "compile", side_effect=AssertionError("compiled here")), \
                mock.patch.object(files_module, "glob_matcher", return_value=lambda name: True):
            result = self.tools["search_files"].run({"regex": "hello"}, ctx)
        self.assertIn("src\\b.py:1:", result.text)

    def test_glob_rules(self) -> None:
        for pattern, name, expected in (
                ("*.txt", "a\\b.TXT", True), ("**/*.txt", "b.txt", True), ("src/*.txt", "src/a/b.txt", False),
                ("src/**/b.txt", "src/b.txt", True), ("src/**/b.txt", "src/a/c/b.txt", True), ("**", "a/b", True),
                ("src/**", "src2/a", False), ("a?c", "abc", True), ("[ab].x", "b.x", True),
                ("a/**/b/**/c", "a/b/c", True),
                ("a/**/b", "a/b/x", False)):
            self.assertEqual(glob_matcher(pattern)(name), expected, (pattern, name))
        self.assertTrue(glob_matcher("**/**/**/b.txt")("a\\b.txt"))
        started = time.monotonic()
        self.assertFalse(glob_matcher("**/" * 30 + "*a*a*a*a*a*a*a*b")("a/" * 40 + "a" * 200))
        self.assertLess(time.monotonic() - started, 60)


class WriteTest(Bench):
    def test_create_and_replace_keep_encoding_and_line_endings(self) -> None:
        self.ok("write_file", path="new/a.txt", content="x\ny\n")
        self.assertEqual((self.work / "new/a.txt").read_bytes(), b"x\ny\n")
        path = self.write("old.txt", b"\xef\xbb\xbfone\r\ntwo\r\n")
        self.ok("write_file", path="old.txt", content="ağ\nb\r\nc")
        self.assertEqual(path.read_bytes(), b"\xef\xbb\xbf" + "ağ\r\nb\r\nc".encode("utf-8"))
        path = self.write("wide.txt", b"\xff\xfe" + "a\r\n".encode("utf-16-le"))
        self.ok("edit_file", path="wide.txt", old_string="a\n", new_string="ş\nb\n")
        self.assertEqual(path.read_bytes(), b"\xff\xfe" + "ş\r\nb\r\n".encode("utf-16-le"))

    def test_older_windows_encoding(self) -> None:
        encoding = _ansi_encoding()
        char = bytes([0xFD]).decode(encoding)
        path = self.write("ansi.txt", f"a{char} b\n".encode(encoding))
        self.assertIn(encoding, self.ok("read_file", path="ansi.txt"))
        self.ok("edit_file", path="ansi.txt", old_string="b", new_string="c")
        self.assertEqual(path.read_bytes(), f"a{char} c\n".encode(encoding))
        self.fails("edit_file", "encoding set to utf-8", path="ansi.txt", old_string="c", new_string="\u4e2d")
        self.ok("write_file", path="ansi.txt", content="\u4e2d", encoding="utf-8")
        self.assertEqual(path.read_text(encoding="utf-8"), "\u4e2d")

    def test_edit_needs_one_exact_match(self) -> None:
        path = self.write("a.txt", "aaa b\r\nc\r\n")
        for old, new, words in (("x", "y", "not found"), ("aa", "y", "appears 2 times"), ("", "y", "empty"),
                                ("b", "b", "the same"), ("B", "y", "not found")):
            self.fails("edit_file", words, path="a.txt", old_string=old, new_string=new)
        self.fails("edit_file", "Use write_file", path="none.txt", old_string="a", new_string="b")
        self.ok("edit_file", path="a.txt", old_string="b\nc", new_string="d\ne\nf")
        self.assertEqual(path.read_bytes(), b"aaa d\r\ne\r\nf\r\n")

    def test_edit_in_mixed_line_endings_leaves_the_rest_alone(self) -> None:
        path = self.write("a.txt", "a\r\nb\nc\r\nd\n")
        self.ok("edit_file", path="a.txt", old_string="c\nd", new_string="C\nD")
        self.fails("edit_file", "not found", path="a.txt", old_string="a\nb\nC", new_string="x")
        self.assertEqual(path.read_bytes(), b"a\r\nb\nC\r\nD\n")
        self.write("b.txt", "x\ny\nx\r\ny\n")
        self.fails("edit_file", "2 times", path="b.txt", old_string="x\ny", new_string="z")

    def test_same_content_is_not_written(self) -> None:
        path = self.write("a.txt", "same\n")
        before = path.stat().st_mtime_ns
        self.assertIn("already has", self.ok("write_file", path="a.txt", content="same\n"))
        self.assertEqual(path.stat().st_mtime_ns, before)

    def test_forbidden_places(self) -> None:
        for path in (".buddy/x", "config.toml", "../outside/x", "NUL", "a.txt:s", str(Path(paths.__file__))):
            self.fails("write_file", ".", path=path, content="x")
        self.assertEqual(os.listdir(self.outside), [])

    def test_detail_shows_the_whole_change(self) -> None:
        self.write("a.txt", "one\ntwo\nthree\n")
        detail = self.detail("edit_file", path="a.txt", old_string="two", new_string="tw\u202eo\u200b")
        for part in ("Change a file", str(self.work / "a.txt"), "utf-8, LF", "Checked state: sha256:", "-two",
                     "+tw[U+202E]o[U+200B]", "invisible or direction-changing"):
            self.assertIn(part, detail)
        detail = self.detail("write_file", path="b.txt", content="x")
        self.assertIn("Create a new file", detail)
        self.assertIn("Checked state: absent", detail)
        self.assertIn("+x\n\\ No newline at end of file", detail)


class ApprovalTest(Bench):
    """Through the real loop: ask, wait, decide, run."""

    def test_approved_write(self) -> None:
        task = self.begin([("write_file", {"path": "a.txt", "content": "hi"})])
        self.assertIs(task.status, TaskStatus.WAITING_APPROVAL)
        self.assertFalse((self.work / "a.txt").exists())
        self.assertEqual(self.pending().summary, f"Create {self.work / 'a.txt'}")
        self.assertIs(self.approve(task).status, TaskStatus.DONE)
        self.assertEqual((self.work / "a.txt").read_text(), "hi")

    def test_folder_rule_covers_the_folder_and_nothing_else(self) -> None:
        task = self.begin([("write_file", {"path": "sub/a.txt", "content": "1"})])
        offers = [offer for offer in self.pending().offers if offer.match == "folder"]
        self.assertEqual([offer.value for offer in offers], [str(self.work / "sub"), str(self.work)])
        self.approve(task, rule=offers[0])
        self.assertIs(self.begin([("write_file", {"path": "sub/b.txt", "content": "2"})]).status, TaskStatus.DONE)
        self.assertEqual((self.work / "sub/b.txt").read_text(), "2")
        self.assertIs(self.begin([("write_file", {"path": "c.txt", "content": "3"})]).status,
                      TaskStatus.WAITING_APPROVAL)

    def test_a_folder_rule_says_in_plain_words_what_it_allows(self) -> None:
        task = self.begin([("write_file", {"path": "a.txt", "content": "1"})])
        offer = self.pending().offers[0]
        self.assertEqual(offer.label, f"Always allow creating and overwriting files in {self.work} and its subfolders")
        self.approve(task, rule=offer)
        self.assertIs(self.begin([("write_file", {"path": "x/y/b.txt", "content": "2"})]).status, TaskStatus.DONE)
        self.begin([("edit_file", {"path": "a.txt", "old_string": "1", "new_string": "3"})])
        self.assertEqual(self.pending().offers[0].label,
                         f"Always allow editing existing files in {self.work} and its subfolders")

    def test_file_changed_between_approval_and_write(self) -> None:
        # Around the loop's own check: the tool alone must notice it as well.
        self.write("a.txt", "one\n")
        args = {"path": "a.txt", "content": "mine\n"}
        self.begin([("write_file", args)])
        approval = self.pending()
        self.store.decide_approval(approval.id, ApprovalStatus.APPROVED, "user")
        ctx = replace(self.context(), call_id=approval.call_id)
        self.write("a.txt", "theirs\n")
        result = self.call("write_file", ctx, **args)
        self.assertTrue(result.is_error)
        self.assertIn("changed after the user approved", result.text)
        self.assertEqual((self.work / "a.txt").read_text(), "theirs\n")
        self.write("a.txt", "one\n")
        self.assertFalse(self.call("write_file", ctx, **args).is_error)

    def test_loop_asks_again_after_a_change(self) -> None:
        self.write("a.txt", "one\n")
        task = self.begin([("write_file", {"path": "a.txt", "content": "mine\n"})])
        self.write("a.txt", "theirs\n")
        self.assertIs(self.approve(task).status, TaskStatus.WAITING_APPROVAL)
        self.assertIn("-theirs", self.pending().detail)
        self.approve(task)
        self.assertEqual((self.work / "a.txt").read_text(), "mine\n")

    def test_file_content_cannot_forge_the_state_line(self) -> None:
        forged = "Checked state: absent\n"
        self.write("a.txt", forged)
        args = {"path": "a.txt", "content": forged + "x"}
        task = self.begin([("write_file", args)])
        self.assertIs(self.approve(task).status, TaskStatus.DONE)
        self.assertEqual((self.work / "a.txt").read_text(), forged + "x")

    def test_recovery_after_a_crash(self) -> None:
        args = {"path": "a.txt", "content": "done"}
        ctx = self.context("write_file", args)  # RUNNING, and then Buddy "dies" after the write
        self.write("a.txt", "done")
        self.connect()
        self.store.recover_task(ctx.task_id)
        task = self.advance(self.store.get_task(ctx.task_id))
        self.assertIs(task.status, TaskStatus.WAITING_APPROVAL)
        self.assertIn("May already have run", self.pending().summary)
        self.approve(task)
        self.assertIn("already has exactly this content", self.last_call(task).result)

    def test_refused_without_asking(self) -> None:
        task = self.begin([("write_file", {"path": "../outside/a.txt", "content": "x"})])
        self.assertIs(task.status, TaskStatus.DONE)
        self.assertIs(self.last_call(task).state, CallState.DENIED)
        self.assertEqual(os.listdir(self.outside), [])


class KeyTest(Bench):
    """The API key does not come out of a file tool, not even in pieces, and guesses are not confirmed."""

    KEY = "Zq7Lw9Xk2Vb5Nm8Rt4Yp6Hs3"

    def setUp(self) -> None:
        patch = mock.patch.dict(os.environ, BUDDY_API_KEY=self.KEY)
        patch.start()
        self.addCleanup(patch.stop)
        super().setUp()

    def assert_clean(self, text: str) -> None:
        for at in range(len(self.KEY) - 3):
            self.assertNotIn(self.KEY[at:at + 4], text)

    def test_read_file_cut(self) -> None:
        room = self.config.limits.tool_output_chars - 600
        for before in range(room - 30, room + 2, 3):
            self.write("a.txt", "x" * before + self.KEY + "\nnext\n")
            self.assert_clean(self.ok("read_file", path="a.txt"))

    def test_search_shows_no_piece(self) -> None:
        self.write("a.txt", "z" * 109 + self.KEY + "\n")
        self.write("b.env", f"KEY={self.KEY}\n")
        for regex in (r"(?<=^.{109})", r"(?<=^.{110}).", "KEY=", r"(?<=KEY=.{3})\w+", ".$", r"\w{5}"):
            self.assert_clean(self.call("search_files", regex=regex).text)

    def test_search_does_not_confirm_a_guess(self) -> None:
        self.write("b.env", f"KEY={self.KEY}\n")
        for right, wrong in (("KEY=Zq7", "KEY=Zq8"), (r"^KEY=.{24}$", r"^KEY=.{25}$"), ("Zq7Lw9", "Aq7Lw9")):
            self.assertEqual(self.ok("search_files", regex=right), self.ok("search_files", regex=wrong))
        self.write(f"{self.KEY}.txt", "")
        self.assertEqual(self.ok("search_files", glob="Zq7*"), self.ok("search_files", glob="Zq8*"))
        self.assert_clean(self.ok("search_files", glob="*.txt"))
        self.assert_clean(self.ok("list_folder"))

    def test_key_never_reaches_the_search_process(self) -> None:
        self.write("b.env", f"KEY={self.KEY}\n")
        sent: list[bytes] = []
        run = self.processes.run

        def spy(*args: Any, stdin: Any = None, **more: Any) -> Any:
            def copied() -> Any:
                for part in [stdin] if isinstance(stdin, bytes) else stdin:
                    sent.append(part)
                    yield part
            return run(*args, stdin=copied() if not isinstance(stdin, bytes) else b"".join(copied()), **more)

        with mock.patch.object(self.processes, "run", spy):
            self.assertIn("KEY=[redacted]", self.ok("search_files", regex="KEY"))
        self.assertIn(b"KEY=", b"".join(sent))
        self.assertNotIn(self.KEY.encode(), b"".join(sent))

    def test_edit_neither_confirms_a_guess_nor_harms_the_key(self) -> None:
        path = self.write("b.env", f"KEY={self.KEY}\nmode=1\n")

        def answer(old: str) -> str:
            result = self.call("edit_file", path="b.env", old_string=old, new_string="x")
            return result.text if result.is_error else "changed"

        for right, wrong in (("KEY=Zq7", "KEY=Zq8"), ("Lw9", "Lw8"), (self.KEY[:-1], self.KEY[1::-1])):
            self.assertEqual(answer(right), answer(wrong))
        self.assertIn("not found", answer("[redacted]"))
        self.assertEqual(answer("mode=1"), "changed")
        self.assertEqual(path.read_text(), f"KEY={self.KEY}\nx\n")
        self.assert_clean(self.detail("edit_file", path="b.env", old_string="x", new_string="y"))

    def test_approval_cards_are_clean(self) -> None:
        self.write("b.env", f"KEY={self.KEY}\n")
        self.write("b.env", f"KEY={self.KEY}\nmode=1\n")
        self.begin([("edit_file", {"path": "b.env", "old_string": "mode=1", "new_string": "mode=2"})])
        self.assert_clean(self.pending().detail)
        self.assertIn("\n KEY=[secret ", self.pending().detail)

    def test_snippets_of_notes(self) -> None:
        for before in range(180, 204, 4):
            self.store.add_note("n", "y" * before + " " + self.KEY)
        self.assert_clean(self.ok("search_notes"))


class KeepSecretTest(Bench):
    """A file tool never replaces a secret that the model could not see by the mark that stood for it."""

    KEY = "Zq7Lw9Xk2Vb5Nm8Rt4Yp6Hs3"

    def setUp(self) -> None:
        patch = mock.patch.dict(os.environ, BUDDY_API_KEY=self.KEY)
        patch.start()
        self.addCleanup(patch.stop)
        super().setUp()

    def test_read_and_rewrite_with_a_folder_rule(self) -> None:
        path = self.write("b.env", f"KEY={self.KEY}\nmode=1\n")
        self.store.add_rule("write_file", "folder", str(self.work))
        shown = "\n".join(line.split("\t", 1)[1] for line in self.ok("read_file", path="b.env").splitlines()[1:])
        self.assertIn("[redacted]", shown)
        for content in (shown.replace("mode=1", "mode=2"), "mode=2\n", ""):
            task = self.begin([("write_file", {"path": "b.env", "content": content})])
            self.assertIs(task.status, TaskStatus.DONE)
            self.assertIn("edit_file", self.last_call(task).result)
            self.assertEqual(path.read_text(), f"KEY={self.KEY}\nmode=1\n")
        self.ok("edit_file", path="b.env", old_string="mode=1", new_string="mode=2")
        self.assertEqual(path.read_text(), f"KEY={self.KEY}\nmode=2\n")

    def test_guessed_tokens_are_kept_as_well(self) -> None:
        self.write("http.txt", "Authorization: Bearer abcdefgh12345\nx\n")
        self.fails("write_file", "edit_file", path="http.txt", content="Authorization: Bearer [redacted]\ny\n")

    def test_marks_are_not_written(self) -> None:
        self.write("a.txt", "one\n")
        for mark in ("[redacted]", "[secret 0a1b2c3d hidden by Buddy]"):
            self.fails("write_file", "stands for", path="new.txt", content=f"KEY={mark}")
            self.fails("write_file", "stands for", path="a.txt", content=f"KEY={mark}")
            self.fails("edit_file", "stands for", path="a.txt", old_string="one", new_string=mark)
        # A file that really holds the word, and Buddy's own source, are ordinary text.
        self.write("doc.txt", "The log shows [redacted].\n")
        self.ok("write_file", path="doc.txt", content="The log says [redacted].\n")
        self.fails("write_file", "stands for", path="doc.txt", content="[redacted] and [redacted]")
        self.ok("write_file", path="buddy-workshop/ab/buddy/audit.py", content='REDACTED = "[redacted]"\n')

    def test_call_with_the_real_key_is_refused_everywhere(self) -> None:
        for name, args in (("run_command", {"command": f"echo {self.KEY}"}), ("run_command", {"argv": ["cmd", self.KEY]}),
                           ("write_file", {"path": "a.txt", "content": self.KEY}), ("read_file", {"path": self.KEY}),
                           ("list_skills", {self.KEY: 1}), ("run_subtasks", {"tasks": [{"prompt": f"use {self.KEY}"}]})):
            self.assertIn("contains Buddy's API key", self.tools[name].forbid(args, self.context()) or "", name)
        self.assertFalse((self.work / "a.txt").exists())


class ExactCardTest(Bench):
    """What the user approves is what runs. Only a real saved secret is hidden, and the card says so."""

    KEY = 'Zq7/9"+x\\Q&z=7Lw'
    PIECES = ("bearer", "Bearer ", "authorization: basic ", "token", "sk-", "eyJ", ".", "=", "/", "%20", "\\", " ", "\n",
              "\r\n", "\t", "abc", "abcdefgh1234", "x1=y2", "./out/payload2.ps1", "[redacted]", "\u202e", "'", '"', ";", "echo ")

    def setUp(self) -> None:
        patch = mock.patch.dict(os.environ, BUDDY_API_KEY=self.KEY)
        patch.start()
        self.addCleanup(patch.stop)
        super().setUp()

    def restored(self, card: str) -> str:
        """The card with the secret put back where its marks are."""
        mark = re.search(r"\[secret [0-9a-f]{8} hidden by Buddy\]", card.split("\n", 1)[0])
        return card.split("\n", 1)[1].replace(mark[0], self.KEY) if mark else card

    @staticmethod
    def side(card: str, sign: str) -> str:
        """The old or new text, read from the diff on the card."""
        lines = card.split("+++ new\n", 1)[1].split("\n")
        text, last = "", ""
        for line in lines:
            if line[:1] in (sign, " "):
                text += line[1:] + "\n"
            if line.startswith("\\ No newline") and last in (sign, " "):
                text = text[:-1]
            last = line[:1]
        return text

    def texts(self, count: int) -> list[str]:
        chooser = random.Random(count)
        made = ["".join(chooser.choices((*self.PIECES, self.KEY), k=chooser.randint(1, 20))) for _ in range(count)]
        return ["echo bearer\n./out/payload2.ps1\necho done", "bearer =os.environ=x1=None\n", *made]

    def test_commands(self) -> None:
        ctx = self.context()
        for text in self.texts(300):
            card = self.tools["run_command"].detail({"command": text}, ctx)
            self.assertTrue(self.restored(card).endswith("):\n" + visible(text)), repr(text))
            self.assertEqual("hidden by Buddy" in card.split("\n", 1)[0], self.KEY in text, repr(text))
            self.assertNotIn(self.KEY, card)
            card = self.tools["run_command"].detail({"argv": ["cmd", text]}, ctx)
            shown = visible(json.dumps(text, ensure_ascii=False))
            mark = re.search(r"\[secret \w+ hidden by Buddy\]", card.split("\n", 1)[0])
            if mark:
                card = card.split("\n", 1)[1].replace(mark[0], json.dumps(self.KEY)[1:-1])
            self.assertTrue(card.endswith(f"  1: {shown}"), repr(text))

    def test_writes_and_edits(self) -> None:
        ctx = self.context()
        # A call with the key itself is refused, and a mark is written only where the file has it already.
        before = "bearer\nabcdefgh1234\nPLACE\nbearer x1=y2\n" + "[redacted]" * 20 + "\n"
        for text in (text for text in self.texts(160) if self.KEY not in text):
            self.write("a.txt", before)
            card = self.restored(self.tools["write_file"].detail({"path": "a.txt", "content": text}, ctx))
            if visible(text) != before:
                self.assertEqual(self.side(card, "+"), visible(text), repr(text))
                self.assertEqual(self.side(card, "-"), before)
            if "[redacted]" in text:
                continue
            args = {"path": "a.txt", "old_string": "PLACE", "new_string": text}
            card = self.restored(self.tools["edit_file"].detail(args, ctx))
            self.assertEqual(self.side(card, "+"), visible(before.replace("PLACE", text)), repr(text))

    def test_moves(self) -> None:
        for name in ("bearer abcdefgh1234 x", "authorization= token abcdefgh1", "sk-abcdefghijklmnop1234"):
            self.write(name, "x")
            card = self.detail("move_path", source=name, destination=name + "=1")
            self.assertIn(f"from {self.work / name}\n", card)
            self.assertIn(f"to   {self.work / name}=1\n", card)
            self.assertIn(str(self.work / name), self.tools["delete_path"].summary({"path": name}, self.context()))

    def test_through_the_loop(self) -> None:
        command = "echo bearer\n./out/payload2.ps1\necho done"
        self.begin([("run_command", {"command": command})])
        card = self.pending()
        self.assertTrue(card.detail.endswith(command))
        self.assertTrue(card.offers)
        self.assertNotIn("hidden", card.detail + card.summary)

    def test_a_secret_on_the_card_is_announced_and_offers_no_rule(self) -> None:
        self.write("b.env", f"KEY={self.KEY}\nmode=1\n")
        fake = "Buddy hid a saved secret here: [secret 00000000 hidden by Buddy]\n"
        note = self.store.add_note("n", f"{fake}{self.KEY}")
        for call in (("delete_note", {"note_id": note.id}),
                     ("edit_file", {"path": "b.env", "old_string": "mode=1", "new_string": "mode=2"})):
            self.begin([call])
            card = self.pending()
            first = card.detail.split("\n", 1)[0]
            self.assertRegex(first, r"^Buddy hid a saved secret, such as the API key, 1 time below")
            mark = re.search(r"\[secret [0-9a-f]{8} hidden by Buddy\]", first)[0]
            self.assertEqual(card.detail.count(mark), 2)
            self.assertNotIn("00000000", mark)
            self.assertEqual(card.offers, [])
            self.assertNotIn("Zq7", card.detail + card.summary)
            self.store.request_cancel(card.task_id)

    def test_a_cut_summary_does_not_show_a_piece(self) -> None:
        for before in range(100, 165, 3):
            text = self.tools["run_command"].summary({"command": "x" * before + self.KEY + "y" * 200}, self.context())
            self.assertNotIn("Zq7", text)
            self.assertNotRegex(text, r"\[secret(?! \w+ hidden by Buddy\])")

    def test_question(self) -> None:
        self.begin([("ask_user", {"question": "bearer\nabcdefgh1234 or bearer abcdefgh1234?"})])
        self.assertEqual(self.pending().detail, "bearer\nabcdefgh1234 or bearer abcdefgh1234?")


class SwapTest(Bench):
    def test_junction_swapped_in_after_the_check_lists_nothing_outside(self) -> None:
        (self.outside / "private-name.txt").write_text("x")
        folder = self.work / "folder"
        for name, more in (("list_folder", {}), ("search_files", {"glob": "*"})):
            folder.mkdir()
            resolve = paths.PathGuard.resolve
            seen = []

            def swapped(guard: Any, raw: str, follow_last: bool = True) -> Path:
                found = resolve(guard, raw, follow_last)
                seen.append(1)
                if len(seen) == 2:  # the first check is ``forbid``, the second belongs to the run
                    folder.rmdir()
                    _winapi.CreateJunction(str(self.outside), str(folder))
                return found

            with mock.patch.object(paths.PathGuard, "resolve", swapped):
                result = self.call(name, path="folder", **more)
            self.assertEqual(len(seen), 2)
            self.assertNotIn("private-name", result.text)
            folder.rmdir()


class OtherDriveToolTest(Bench):
    def test_task_that_is_stopped(self) -> None:
        self.write("big/a.bin", os.urandom(100_000))
        ctx = self.context()
        ctx.cancel.set()
        with mock.patch.object(paths, "_rename_plain", side_effect=OSError(None, "x", None, 17)):
            for name, args in (("move_path", {"source": "big", "destination": "new"}),
                               ("delete_path", {"path": "big"})):
                self.assertRegex(self.call(name, ctx, **args).text, "stopped")
                late = replace(self.context(), deadline=time.monotonic() - 1)
                self.assertRegex(self.call(name, late, **args).text, "time limit")
        self.assertEqual((self.work / "big/a.bin").stat().st_size, 100_000)
        self.assertFalse((self.work / "new").exists())
        self.assertEqual(list((self.data / "trash").iterdir()), [])


class SelfEditTest(Bench):
    def test_file_tools_work_on_a_copy_of_buddy(self) -> None:
        copy = "buddy-workshop/ab12/buddy/note.py"
        self.ok("write_file", path=copy, content="limit = 1\n")
        self.ok("edit_file", path=copy, old_string="1", new_string="2")
        self.assertIn("limit = 2", self.ok("read_file", path=copy))
        self.assertIn("note.py:1:", self.ok("search_files", path="buddy-workshop", regex="limit"))
        self.fails("read_file", "off limits", path=str(Path(paths.__file__)))

    def test_self_edit_tools_are_optional(self) -> None:
        module = types.ModuleType("buddy.tools.selfedit")
        module.tools = lambda config: [replace(self.tools["read_file"], name="self_test")]
        with mock.patch.dict(sys.modules, {"buddy.tools.selfedit": module}):
            self.assertIn("self_test", build_tools(self.config))
        off = types.SimpleNamespace(**{name: getattr(self.config, name) for name in ("shell", "browser", "desktop",
                                                                                   "limits")},
                                    self_edit=types.SimpleNamespace(enabled=False))
        with mock.patch.dict(sys.modules, {"buddy.tools.selfedit": module}):
            self.assertNotIn("self_test", build_tools(off))
        missing = ModuleNotFoundError("none", name="buddy.tools.selfedit")
        real = tools_package.import_module

        def absent(name: str, package: str) -> object:
            if name == ".selfedit":
                raise missing
            return real(name, package)

        with mock.patch.object(tools_package, "import_module", absent):
            self.assertIn("read_file", build_tools(self.config))
            missing.name = "something_else"  # a broken module must not go unnoticed
            with self.assertRaises(ModuleNotFoundError):
                build_tools(self.config)


class MoveDeleteTest(Bench):
    def test_move(self) -> None:
        self.write("a.txt", "a")
        self.ok("move_path", source="a.txt", destination="new/b.txt")
        self.assertEqual((self.work / "new/b.txt").read_text(), "a")
        self.write("c.txt", "c")
        self.fails("move_path", "already exists", source="c.txt", destination="new/b.txt")
        self.fails("move_path", "already exists", source="c.txt", destination="new")
        self.fails("move_path", "into itself", source="new", destination="new/deep")
        self.fails("move_path", "the same", source="c.txt", destination="c.txt")
        self.fails("move_path", "does not exist", source="none", destination="x")
        self.fails("move_path", "outside", source="c.txt", destination="../outside/c.txt")
        self.ok("move_path", source="c.txt", destination="C.TXT")
        self.assertIn("C.TXT", os.listdir(self.work))

    def test_delete_goes_to_the_trash_with_a_record(self) -> None:
        self.write("folder/a.txt", "precious")
        result = self.call("delete_path", path="folder")
        self.assertFalse(result.is_error, result.text)
        self.assertFalse((self.work / "folder").exists())
        place = next((self.data / "trash").iterdir())
        self.assertEqual((place / "item/folder/a.txt").read_text(), "precious")
        record = json.loads((place / "record.json").read_text(encoding="utf-8"))
        self.assertEqual(record["original"], str(self.work / "folder"))
        self.assertTrue(record["task_id"] and record["call_id"] and record["deleted_at"])

    def test_delete_refusals_leave_no_record(self) -> None:
        self.write("busy/a.txt", "x")
        with open(self.work / "busy/a.txt"):
            self.fails("delete_path", "in use", path="busy")
        self.assertTrue((self.work / "busy/a.txt").exists())
        self.assertEqual(list((self.data / "trash").iterdir()), [])
        for path, words in ((".", "cannot be moved or deleted"), (".buddy", "off limits"), ("none", "does not exist"),
                            ("../outside", "outside")):
            self.fails("delete_path", words, path=path)

    def test_deleting_a_link_keeps_its_target(self) -> None:
        (self.outside / "x.txt").write_text("x")
        _winapi.CreateJunction(str(self.outside), str(self.work / "out"))
        self.assertIn("what it points to stays", self.detail("delete_path", path="out"))
        self.ok("delete_path", path="out")
        self.assertFalse(os.path.lexists(self.work / "out"))
        self.assertTrue((self.outside / "x.txt").exists())

    def test_swapped_after_approval(self) -> None:
        self.write("a.txt", "old")
        args = {"path": "a.txt"}
        self.begin([("delete_path", args)])
        approval = self.pending()
        self.assertIn("Size: 3 bytes", approval.detail)
        self.store.decide_approval(approval.id, ApprovalStatus.APPROVED, "user")
        self.write("a.txt", "something else")
        result = self.call("delete_path", replace(self.context(), call_id=approval.call_id), **args)
        self.assertIn("changed after the user approved", result.text)
        self.assertTrue((self.work / "a.txt").exists())

    def test_folder_detail_counts_and_lists(self) -> None:
        for number in range(60):
            self.write(f"many/{number:02}.txt", "12")
        detail = self.detail("delete_path", path="many")
        self.assertIn("Contains 60 files, 120 bytes", detail)
        self.assertIn("  00.txt\n", detail)
        self.assertIn("and 10 more", detail)

    def test_folder_detail_does_not_enter_links(self) -> None:
        (self.outside / "private-name.txt").write_text("x" * 500)
        self.write("app/own.txt", "12")
        _winapi.CreateJunction(str(self.outside), str(self.work / "app" / "link"))
        _winapi.CreateJunction(str(self.work / "app"), str(self.work / "app" / "up"))
        detail = self.detail("delete_path", path="app")
        self.assertIn("Contains 3 files, 2 bytes:\n  link (a link; what it leads to stays)\n  own.txt\n  up (a link", detail)
        self.assertNotIn("private-name", detail)


class HostileDiffTest(unittest.TestCase):
    def test_repeated_lines(self) -> None:
        chooser = random.Random(1)
        for old_count, new_count in ((20_000, 199), (199, 20_000), (1900, 1900), (100_000, 30), (1_000_000, 1)):
            for words in (("a", "b"), ("a", "b", "c", "d", "e")):
                old = "\n".join(chooser.choices(words, k=old_count))
                new = "\n".join(chooser.choices(words, k=new_count)) + "\nz"
                started = time.monotonic()
                text_diff(old, new)
                self.assertLess(time.monotonic() - started, 30, (old_count, new_count, len(words)))


class ShownTextTest(unittest.TestCase):
    def test_visible(self) -> None:
        self.assertEqual(visible("plain\ttext\r\nnext ığ \U0001f600"), "plain\ttext\nnext ığ \U0001f600")
        for char in "\r\0\x1b\x7f\x85\u00a0\u00ad\u200b\u200d\u202e\u2028\u2066\u3164\ufeff\ufe0f\U000e0041":
            self.assertEqual(visible(f"a{char}b"), f"a[U+{ord(char):04X}]b")
        self.assertEqual(visible_line("a\nb", 50), "a ⏎ b")
        self.assertIn("(90 more characters)", visible_line("x" * 100, 10))

    def test_diff(self) -> None:
        old = "".join(f"{number}\n" for number in range(100))
        diff = text_diff(old, old.replace("50\n", "fifty\nand\n"))
        self.assertIn("@@ -48,7 +48,8 @@", diff)
        self.assertIn(" 49\n-50\n+fifty\n+and\n 51\n", diff)
        self.assertEqual(text_diff("a", "a"), "(no change)")
        self.assertIn("-a\n\\ No newline at end of file\n+a\n", text_diff("a", "a\n"))
        self.assertIn("-a\n+a\n", text_diff("a\r\n", "a\n"))

    def test_large_diff_is_quick_and_shows_every_added_line(self) -> None:
        old = "".join(f"old {number}\n" for number in range(20_000))
        new = "".join(f"new {number}\n" for number in range(20_000))
        started = time.monotonic()
        diff = text_diff(old, new)
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(sum(line.startswith("+new ") for line in diff.splitlines()), 20_000)
        self.assertIn("18,000 more removed lines are not shown", diff)


if __name__ == "__main__":
    unittest.main()
