"""processes.py: real child processes, and proof that whole trees die."""

from __future__ import annotations

import contextlib
import ctypes
import os
import subprocess
import sys
import threading
import time
import unittest
from collections.abc import Iterator
from ctypes import wintypes
from pathlib import Path
from unittest import mock

from buddy import processes
from buddy.config import Api, Config, Shell
from buddy.processes import OutputDecoder, ProcessError, ProcessManager, child_environment
from tests.test_paths import temp_folder

ROOT = Path(__file__).resolve().parents[1]
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

# A child that starts a grandchild, writes both ids to a file, and then waits.
TREE = r"""
import os, subprocess, sys, time
nap = [sys.executable, "-I", "-c", "import time; time.sleep(120)"]
grandchild = subprocess.Popen(nap)
print("ready", flush=True)
with open(sys.argv[1] + ".new", "w") as file:
    file.write(f"{os.getpid()} {grandchild.pid}")
os.replace(sys.argv[1] + ".new", sys.argv[1])
time.sleep(float(sys.argv[2]))
"""

# A second Buddy process that owns such a tree, for the hard kill test.
OWNER = r"""
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from buddy.config import Config
from buddy.processes import ProcessManager
folder = Path(sys.argv[2])
manager = ProcessManager(Config(path=folder / "c.toml", data_dir=folder / "data"))
manager.start([sys.executable, "-I", "-c", sys.argv[3], str(folder / "pids"), "120"], folder)
time.sleep(120)
"""

# A second Buddy process that stands still just after Windows has created its child, for the hard kill test.
STALLED = r"""
import os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from buddy import processes
from buddy.config import Config
folder = Path(sys.argv[2])
create = processes._kernel32.CreateProcessW

def create_and_stall(*arguments):
    created = create(*arguments)
    if created:
        (folder / "pids.new").write_text(str(arguments[-1]._obj.dwProcessId))
        os.replace(folder / "pids.new", folder / "pids")
        time.sleep(120)
    return created

processes._kernel32.CreateProcessW = create_and_stall
manager = processes.ProcessManager(Config(path=folder / "c.toml", data_dir=folder / "data"))
manager.run([sys.executable, "-I", "-c", "import time; time.sleep(120)"], folder)
"""


class Watched:
    """Holds handles to processes, so that a reused process id cannot fool the test."""

    def __init__(self, test: unittest.TestCase, pids: list[int]) -> None:
        self.handles = [kernel32.OpenProcess(0x100001, False, pid) for pid in pids]
        test.assertTrue(all(self.handles), "the processes should be alive here")
        for handle in self.handles:
            test.addCleanup(kernel32.CloseHandle, handle)
            test.addCleanup(kernel32.TerminateProcess, handle, 1)

    def alive(self) -> int:
        return sum(kernel32.WaitForSingleObject(handle, 0) != 0 for handle in self.handles)

    def all_dead(self, seconds: float = 5) -> bool:
        limit = time.monotonic() + seconds
        while self.alive() and time.monotonic() < limit:
            time.sleep(0.02)
        return not self.alive()


class ProcessCase(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = temp_folder(self, "buddy processes ")
        self.config = Config(path=self.folder / "c.toml", data_dir=self.folder / "data")
        self.manager = ProcessManager(self.config)
        self.addCleanup(self.manager.kill_all)
        self.pids = self.folder / "pids"

    def python(self, code: str, *arguments: str) -> list[str]:
        return [sys.executable, "-I", "-c", code, *arguments]

    def tree(self, seconds: float = 120) -> list[str]:
        return self.python(TREE, str(self.pids), str(seconds))

    def watch_tree(self) -> Watched:
        limit = time.monotonic() + 20
        while not self.pids.exists():
            self.assertLess(time.monotonic(), limit, "the tree did not start")
            time.sleep(0.02)
        return Watched(self, [int(pid) for pid in self.pids.read_text().split()])

    def in_background(self, call: object) -> tuple[threading.Thread, list[object]]:
        results: list[object] = []
        thread = threading.Thread(target=lambda: results.append(call()))  # type: ignore[operator]
        thread.start()
        self.addCleanup(thread.join, 20)
        return thread, results


class TreeTest(ProcessCase):
    def test_timeout_kills_grandchildren(self) -> None:
        thread, results = self.in_background(lambda: self.manager.run(self.tree(), self.folder, timeout=15))
        tree = self.watch_tree()
        self.assertEqual(tree.alive(), 2)
        thread.join(30)
        self.assertTrue(tree.all_dead(1))
        self.assertTrue(results[0].timed_out)
        self.assertIsNone(results[0].exit_code)
        self.assertEqual(results[0].output, "ready\r\n")

    def test_cancel_kills_grandchildren(self) -> None:
        cancel = threading.Event()
        thread, results = self.in_background(
            lambda: self.manager.run(self.tree(), self.folder, timeout=60, cancel=cancel))
        tree = self.watch_tree()
        cancel.set()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertTrue(tree.all_dead(1))
        self.assertTrue(results[0].cancelled)

    def test_cancel_before_the_start_runs_nothing(self) -> None:
        cancel = threading.Event()
        cancel.set()
        self.assertTrue(self.manager.run(self.tree(), self.folder, cancel=cancel).cancelled)
        self.assertFalse(self.pids.exists())

    def test_kill_all_kills_foreground_and_background(self) -> None:
        thread, results = self.in_background(lambda: self.manager.run(self.tree(), self.folder, timeout=60))
        first = self.watch_tree()
        self.pids = self.folder / "pids2"
        info = self.manager.start(self.tree(), self.folder)
        second = self.watch_tree()
        self.assertEqual(self.manager.kill_all(), 2)
        self.assertTrue(first.all_dead(1) and second.all_dead(1))
        thread.join(5)
        self.assertTrue(results[0].killed)
        after = self.manager.get(info.id)
        self.assertFalse(after.running)
        self.assertIsNone(after.exit_code)
        self.assertEqual(self.manager.kill_all(), 0)

    def test_hard_kill_of_buddy_kills_the_tree(self) -> None:
        owner = subprocess.Popen([sys.executable, "-c", OWNER, str(ROOT), str(self.folder), TREE],
                                 creationflags=subprocess.CREATE_NO_WINDOW)
        self.addCleanup(owner.wait)
        self.addCleanup(owner.kill)
        tree = self.watch_tree()
        self.assertEqual(tree.alive(), 2)
        owner.kill()  # TerminateProcess: no clean-up code runs
        self.assertTrue(tree.all_dead())

    def test_hard_kill_just_after_the_creation_leaves_no_child(self) -> None:
        owner = subprocess.Popen([sys.executable, "-c", STALLED, str(ROOT), str(self.folder)],
                                 creationflags=subprocess.CREATE_NO_WINDOW)
        self.addCleanup(owner.wait)
        self.addCleanup(owner.kill)
        child = self.watch_tree()
        self.assertEqual(child.alive(), 1)
        owner.kill()
        self.assertTrue(child.all_dead(), "a suspended child stayed behind")

    def test_nothing_outlives_a_foreground_command(self) -> None:
        started = time.monotonic()
        result = self.manager.run(self.tree(0), self.folder, timeout=60)
        self.assertEqual(result.exit_code, 0)
        self.assertLess(time.monotonic() - started, 20)
        pid = int(self.pids.read_text().split()[1])
        handle = kernel32.OpenProcess(0x100000, False, pid)
        if handle:
            self.assertEqual(kernel32.WaitForSingleObject(handle, 1000), 0)
            kernel32.CloseHandle(handle)

    def test_a_child_cannot_leave_the_job(self) -> None:
        code = ("import subprocess, sys\n"
                "try: subprocess.Popen([sys.executable, '-c', ''], creationflags=0x01000000)\n"
                "except PermissionError: print('refused')")
        # Not the launcher of a virtual environment: it runs Python in a job of its own, and leaving that one is allowed.
        python = getattr(sys, "_base_executable", sys.executable)
        self.assertEqual(self.manager.run([python, "-I", "-c", code], self.folder, timeout=30).output.strip(), "refused")

    def test_a_child_that_tries_to_leave_still_ends(self) -> None:
        """Also in a virtual environment, where Windows lets it leave the inner job but not ours."""
        start = "grandchild = subprocess.Popen(nap)\n"
        self.assertIn(start, TREE)
        code = TREE.replace(start, "try: grandchild = subprocess.Popen(nap, creationflags=0x01000000)\n"
                                   "except PermissionError: grandchild = subprocess.Popen(nap)\n")
        info = self.manager.start(self.python(code, str(self.pids), "120"), self.folder)
        tree = self.watch_tree()
        self.assertTrue(self.manager.kill(info.id))
        self.assertTrue(tree.all_dead(5))

    def test_works_inside_another_job(self) -> None:
        # A child of ours is in a job. It makes a manager of its own, whose children are in a nested one.
        code = ("import sys\nfrom pathlib import Path\nsys.path.insert(0, sys.argv[1])\n"
                "from buddy.config import Config\nfrom buddy.processes import ProcessManager\n"
                "m = ProcessManager(Config(path=Path('c'), data_dir=Path('d')))\n"
                "r = m.run([sys.executable, '-c', 'print(42); raise SystemExit(3)'], '.', timeout=30)\n"
                "print(r.output.strip(), r.exit_code)")
        self.assertEqual(self.manager.run(self.python(code, str(ROOT)), self.folder, timeout=60).output.strip(), "42 3")

    @contextlib.contextmanager
    def without_job_attribute(self) -> Iterator[mock.Mock]:
        """Windows refuses to create a process inside a job, so it has to be put there afterwards."""
        update = processes._kernel32.UpdateProcThreadAttribute

        def refuse(attributes: object, flags: int, attribute: int, *rest: object) -> int:
            return 0 if attribute == processes._ATTRIBUTE_JOB_LIST else update(attributes, flags, attribute, *rest)

        with mock.patch.object(processes, "_kernel32", wraps=processes._kernel32) as api:
            api.UpdateProcThreadAttribute = mock.Mock(side_effect=refuse)
            yield api

    def test_without_the_job_attribute_the_child_is_assigned(self) -> None:
        with self.without_job_attribute() as api:
            info = self.manager.start(self.tree(), self.folder)
            tree = self.watch_tree()
            self.assertEqual(api.AssignProcessToJobObject.call_count, 1)
            self.assertTrue(self.manager.kill(info.id))
        self.assertTrue(tree.all_dead(1))

    def test_failure_before_the_job_leaves_nothing_behind(self) -> None:
        seen: list[int] = []
        create = processes._create_suspended

        def spy(*arguments: object) -> object:
            created = create(*arguments)
            seen.append(kernel32.OpenProcess(0x100000, False, created.dwProcessId))
            return created

        with mock.patch.object(processes, "_create_suspended", spy), self.without_job_attribute() as api:
            api.AssignProcessToJobObject = mock.Mock(return_value=0)
            with self.assertRaises(ProcessError):
                self.manager.run(self.tree(), self.folder, timeout=30)
        self.assertEqual(kernel32.WaitForSingleObject(seen[0], 5000), 0)
        kernel32.CloseHandle(seen[0])
        self.assertFalse(self.pids.exists())
        self.assertEqual(self.manager.list(), [])


class PowerShellTest(ProcessCase):
    def exit_code(self, script: str) -> int | None:
        return self.manager.run(script, self.folder, timeout=60).exit_code

    def test_exit_codes(self) -> None:
        for script, code in (("cmd /c exit 5", 5), ("exit 7", 7), ("'fine'", 0), ("cmd /c exit 5; 'on'", 0),
                             ("Get-Item none", 1), ("throw 'x'", 1), ("if (", 1), ("'x' `", 0), ("'x' # note", 0),
                             ("cmd /c exit 0; Get-Item none", 1), ("$x = cmd /c exit 4", 4),
                             ("cmd /c 'echo e 1>&2 & exit 0' 2>&1", 0)):
            self.assertEqual(self.exit_code(script), code, script)

    def test_unicode_quotes_and_lines(self) -> None:
        script = "Write-Output 'şğİı €\U0001f600'\n'he said \"hi\" \\\"'\n'\\'; '%PATH%'"
        result = self.manager.run(script, self.folder, timeout=60)
        self.assertEqual(result.output.splitlines(), ["şğİı €\U0001f600", 'he said "hi" \\"', "\\", "%PATH%"])

    def test_folder_and_no_input(self) -> None:
        result = self.manager.run("(Get-Location).Path; $null -eq [Console]::In.ReadLine()", self.folder, timeout=60)
        self.assertEqual(result.output.splitlines(), [str(self.folder), "True"])

    def test_too_long_command(self) -> None:
        with self.assertRaisesRegex(ProcessError, "too long"):
            self.manager.run("#" * 33_000, self.folder)


class ProgramTest(ProcessCase):
    def test_arguments_arrive_unchanged(self) -> None:
        arguments = ["", "a b", 'q"uote', "back\\", 'mix\\"', "%PATH%", "^&|<>", "ığ", "*"]
        code = "import sys, json; print(json.dumps(sys.argv[1:]))"
        result = self.manager.run(self.python(code, *arguments), self.folder, timeout=30)
        self.assertEqual(__import__("json").loads(result.output), arguments)

    def test_input_is_delivered(self) -> None:
        code = "import sys; data = sys.stdin.buffer.read(); print(len(data), data[-1])"
        result = self.manager.run(self.python(code), self.folder, timeout=30, stdin=b"x" * 500_000 + b"y")
        self.assertEqual(result.output.split(), ["500001", "121"])

    def test_unknown_programs_folders_and_batch_files(self) -> None:
        (self.folder / "tool.cmd").write_text("@echo hi", encoding="ascii")
        (self.folder / "notepad.exe").write_bytes(b"not a program")
        for command, folder, words in ((["no-such-program"], self.folder, "not found"),
                                       ([], self.folder, "empty"),
                                       ([r".\tool"], self.folder, "batch file"),
                                       (["tool.cmd"], self.folder, "not found"),
                                       ([r".\notepad.exe"], self.folder, "could not be started"),
                                       (["cmd"], self.folder / "none", "does not exist")):
            with self.assertRaisesRegex(ProcessError, words):
                self.manager.run(command, folder)
        env = child_environment(self.config)
        self.assertNotEqual(Path(processes.find_program("notepad", self.folder, env)).parent, self.folder)

    def test_windows_opens_no_box_about_a_broken_program(self) -> None:
        """Such a box waits for a click, and a task that nobody watches would wait with it."""
        (self.folder / "broken.exe").write_bytes(b"not a program")
        create, during = processes._kernel32.CreateProcessW, []

        def spy(*arguments: object) -> int:
            during.append(kernel32.GetThreadErrorMode())
            return create(*arguments)

        before = kernel32.GetThreadErrorMode()
        with mock.patch.object(processes, "_kernel32", wraps=processes._kernel32) as api:
            api.CreateProcessW = spy
            with self.assertRaisesRegex(ProcessError, "could not be started"):
                self.manager.run([r".\broken.exe"], self.folder)
        self.assertEqual((set(during), kernel32.GetThreadErrorMode()), ({0x8003}, before))  # a failure is tried twice

    def test_programs_that_buddy_starts_open_no_such_box_either(self) -> None:
        # As from the shortcut: nothing is set at first. Buddy sets it, and its program's program inherits it.
        code = ("import ctypes, subprocess, sys\nctypes.windll.kernel32.SetErrorMode(0)\n"
                "sys.path.insert(0, sys.argv[2])\nimport buddy.__main__ as command\ncommand.main(['--config', sys.argv[1], 'init'])\n"
                "print(subprocess.run([sys.executable, '-I', '-c', "
                "'import ctypes; print(ctypes.windll.kernel32.GetErrorMode())'], capture_output=True, text=True).stdout)")
        ended = subprocess.run([sys.executable, "-c", code, str(self.folder / "new" / "c.toml"), str(ROOT)],
                               capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=60)
        self.assertEqual(int(ended.stdout.split()[-1]) & 0x8003, 0x8003, ended.stderr)

    def test_secrets_are_stripped(self) -> None:
        config = Config(path=self.folder / "c.toml", data_dir=self.folder / "data", api=Api(key_env="My_Key"),
                        shell=Shell(env_block=["OTHER_TOKEN"]))
        values = {"MY_KEY": "k-1234567890", "Other_Token": "t", "BUDDY_API_KEY": "z", "BUDDY_CONFIG": "c",
                  "BUDDY_NO_WINDOW": "1",
                  "COPY_OF_KEY": "Bearer k-1234567890", "KEEP_ME": "yes"}
        with mock.patch.dict(os.environ, values):
            # Only the answers are printed. The real environment must not end up in a test log.
            code = ("import os; e = os.environ; print(e.get('KEEP_ME'), ascii(e.get('EXTRA')), "
                    "[n for n in e if '12345678' in e[n] or n in ('BUDDY_API_KEY', 'BUDDY_CONFIG') "
                    "or n in ('MY_KEY', 'OTHER_TOKEN')])")
            output = ProcessManager(config).run(self.python(code), self.folder, {"EXTRA": "ş"}, timeout=30).output
            chosen = child_environment(config, {"BUDDY_CONFIG": "mine", "BUDDY_API_KEY": "z", "X": "k-1234567890"})
        self.assertEqual(output.strip(), r"yes '\u015f' []")
        self.assertEqual({name: value for name, value in chosen.items() if name.startswith(("BUDDY_", "X"))},
                         {"BUDDY_CONFIG": "mine", "BUDDY_NO_WINDOW": "1"})

    def test_a_short_key_does_not_take_other_variables_along(self) -> None:
        with mock.patch.dict(os.environ, {"BUDDY_API_KEY": "test", "SOME_PATH": "C:\\test\\bin", "COPY": "test"}):
            environment = child_environment(self.config)
        self.assertEqual(environment.get("SOME_PATH"), "C:\\test\\bin")
        self.assertNotIn("COPY", environment)

    def test_other_handles_are_not_inherited(self) -> None:
        read, write = os.pipe()
        os.set_inheritable(write, True)
        try:
            self.manager.start(self.python("import time; time.sleep(60)"), self.folder)
            os.close(write)
            self.assertEqual(os.read(read, 1), b"")  # would block if the child held the other end
        finally:
            os.close(read)

    def test_no_window_and_no_handle_leak(self) -> None:
        count = wintypes.DWORD()

        def handles() -> int:
            kernel32.GetProcessHandleCount(wintypes.HANDLE(-1), ctypes.byref(count))
            return count.value

        quick = self.python("import ctypes; print(ctypes.windll.kernel32.GetConsoleWindow() and "
                            "ctypes.windll.user32.IsWindowVisible(ctypes.windll.kernel32.GetConsoleWindow()))")
        self.assertEqual(self.manager.run(quick, self.folder, timeout=30).output.strip(), "0")
        before = handles()
        for _ in range(15):
            self.manager.run(["cmd", "/c", "exit"], self.folder, timeout=30)
        self.assertLessEqual(handles() - before, 5)


class OutputTest(ProcessCase):
    def test_streaming_and_cap(self) -> None:
        manager = ProcessManager(self.config, output_limit=1000)
        chunks: list[str] = []
        code = "import sys; sys.stdout.write('start' + 'x' * 50000 + 'end')"
        result = manager.run(self.python(code), self.folder, timeout=30, on_output=chunks.append)
        self.assertTrue(result.truncated)
        self.assertTrue(result.output.startswith("startx") and result.output.endswith("xend"))
        self.assertIn("49,008 characters were not kept", result.output)
        self.assertLess(len(result.output), 1100)
        self.assertEqual(len("".join(chunks)), 50008)

    def test_broken_listener_does_not_stop_the_program(self) -> None:
        def broken(_text: str) -> None:
            raise ValueError("no")

        result = self.manager.run(["cmd", "/c", "echo hi"], self.folder, timeout=30, on_output=broken)
        self.assertEqual((result.exit_code, result.output), (0, "hi\r\n"))

    def test_background_output_is_read_in_pieces(self) -> None:
        code = "print('one', flush=True); import time; time.sleep(0.5); print('two'); raise SystemExit(3)"
        info = self.manager.start(self.python(code), self.folder, task_id="t1")
        self.assertTrue(info.running and info.background)
        self.assertTrue(self.manager.wait(info.id, 20))
        text, offset = self.manager.read(info.id, 0, 5)
        self.assertEqual((text, offset), ("one\r\n", 5))
        self.assertEqual(self.manager.read(info.id, offset), ("two\r\n", 10))
        after = self.manager.get(info.id)
        self.assertEqual((after.running, after.exit_code, after.task_id), (False, 3, "t1"))
        self.assertFalse(self.manager.kill(info.id))
        self.assertFalse(self.manager.kill("unknown"))
        with self.assertRaises(KeyError):
            self.manager.read("unknown")

    def test_background_launcher_counts_as_running_until_its_tree_ends(self) -> None:
        info = self.manager.start(self.tree(0), self.folder)
        tree = Watched(self, [int(self._grandchild())])
        time.sleep(0.5)
        self.assertTrue(self.manager.get(info.id).running)
        self.assertTrue(self.manager.kill(info.id))
        self.assertTrue(tree.all_dead(1))

    def _grandchild(self) -> str:
        limit = time.monotonic() + 20
        while not self.pids.exists() and time.monotonic() < limit:
            time.sleep(0.01)
        return self.pids.read_text().split()[1]

    def test_kill_task_leaves_other_tasks_alone(self) -> None:
        sleep = self.python("import time; time.sleep(60)")
        mine = self.manager.start(sleep, self.folder, task_id="a")
        other = self.manager.start(sleep, self.folder, task_id="b")
        self.assertEqual(self.manager.kill_task("a"), 1)
        self.assertFalse(self.manager.get(mine.id).running)
        self.assertTrue(self.manager.get(other.id).running)

    def test_background_limit(self) -> None:
        with mock.patch.object(processes, "MAX_BACKGROUND", 1):
            self.manager.start(self.python("import time; time.sleep(60)"), self.folder)
            with self.assertRaisesRegex(ProcessError, "already running"):
                self.manager.start(["cmd", "/c", "exit"], self.folder)


class SecretTest(ProcessCase):
    """The key never gets into the kept output, however it is cut."""

    KEY = "Zq7Lw9Xk2Vb5Nm8Rt4Yp6Hs3"

    def setUp(self) -> None:
        patch = mock.patch.dict(os.environ, BUDDY_API_KEY=self.KEY)
        patch.start()
        self.addCleanup(patch.stop)
        super().setUp()

    def assert_clean(self, text: str) -> None:
        for at in range(len(self.KEY) - 5):
            self.assertNotIn(self.KEY[at:at + 6], text)

    def test_key_split_across_chunks(self) -> None:
        code = ("import sys, time\nk = sys.argv[1]\n"
                "for part in ('a ', k[:9], k[9:], ' b ' + k[:5], k[5:], '\\nc'):\n"
                "    sys.stdout.write(part); sys.stdout.flush(); time.sleep(0.15)\n")
        chunks: list[str] = []
        result = self.manager.run(self.python(code, self.KEY), self.folder, timeout=30, on_output=chunks.append)
        self.assertGreater(len(chunks), 1)
        self.assertEqual(result.output, "a [redacted] b [redacted]\r\nc")
        self.assertEqual("".join(chunks), result.output)

    def test_key_at_the_place_where_long_output_is_cut(self) -> None:
        manager = ProcessManager(self.config, output_limit=1000)
        for before in (490, 495, 3000):
            code = "import sys; sys.stdout.write('x ' * (int(sys.argv[2]) // 2) + sys.argv[1] + ' y' * 5000)"
            self.assert_clean(manager.run(self.python(code, self.KEY, str(before)), self.folder, timeout=30).output)

    def test_key_inside_a_very_long_word(self) -> None:
        code = "import sys; [sys.stdout.write('x' * n + sys.argv[1]) for n in range(60_000, 66_000, 500)]"
        result = self.manager.run(self.python(code, self.KEY), self.folder, timeout=60)
        self.assert_clean(result.output)
        self.assertEqual(result.output.count("[redacted]"), 12)

    def test_bearer_token_split_across_chunks(self) -> None:
        code = ("import sys, time\n"
                "for part in ('Authorization: Bearer ', 'abcdef12', '3456', '\\n'):\n"
                "    sys.stdout.write(part); sys.stdout.flush(); time.sleep(0.15)\n")
        chunks: list[str] = []
        self.manager.run(self.python(code), self.folder, timeout=30, on_output=chunks.append)
        self.assertEqual("".join(chunks), "Authorization: Bearer [redacted]\r\n")

    def test_a_question_without_a_line_end_is_still_seen(self) -> None:
        code = "import sys, time; sys.stdout.write('Your name: '); sys.stdout.flush(); time.sleep(60)"
        info = self.manager.start(self.python(code), self.folder)
        limit = time.monotonic() + 20
        while not self.manager.read(info.id)[0] and time.monotonic() < limit:
            time.sleep(0.05)
        self.assertEqual(self.manager.read(info.id)[0], "Your name: ")


class LimitTest(ProcessCase):
    def test_memory_of_the_whole_tree(self) -> None:
        code = ("import subprocess, sys\nif len(sys.argv) > 1:\n    subprocess.run([sys.executable, '-c', sys.argv[1]])\n"
                "try: x = bytearray(150_000_000); print('got it')\nexcept MemoryError: print('refused')")
        run = self.manager.run
        self.assertEqual(run(self.python(code), self.folder, timeout=60).output.strip(), "got it")
        self.assertEqual(run(self.python(code), self.folder, timeout=60, memory=100_000_000).output.strip(), "refused")
        both = run(self.python(code, code), self.folder, timeout=60, memory=100_000_000)
        self.assertEqual(both.output.split(), ["refused", "refused"])

    def test_output_limit_of_one_run(self) -> None:
        code = "print('x' * 3_000_000)"
        self.assertTrue(self.manager.run(self.python(code), self.folder, timeout=60).truncated)
        result = self.manager.run(self.python(code), self.folder, timeout=60, output_limit=10_000_000)
        self.assertEqual((result.truncated, len(result.output.strip())), (False, 3_000_000))


class DecoderTest(unittest.TestCase):
    def test_every_split_of_utf8(self) -> None:
        text = "aş€\U0001f600b\r\nsecond ığ"
        data = text.encode("utf-8")
        for size in range(1, len(data) + 1):
            decoder = OutputDecoder()
            pieces = [decoder.feed(data[at:at + size]) for at in range(0, len(data), size)]
            self.assertEqual("".join(pieces) + decoder.feed(b"", final=True), text, size)

    def test_falls_back_to_the_console_code_page_per_line(self) -> None:
        console = next(char for char in "şéжü" if len(char.encode("oem", "ignore")) == 1)
        data = ("utf ş€\n".encode("utf-8") + f"old {console}\n".encode("oem") + "utf ğ".encode("utf-8"))
        for size in (1, 3, len(data)):
            decoder = OutputDecoder()
            text = "".join(decoder.feed(data[at:at + size]) for at in range(0, len(data), size))
            self.assertEqual(text + decoder.feed(b"", final=True), f"utf ş€\nold {console}\nutf ğ")

    def test_plain_text_is_not_held_back(self) -> None:
        self.assertEqual(OutputDecoder().feed(b"Password: "), "Password: ")

    def test_very_long_line(self) -> None:
        text = "ş" * 200_000
        data = text.encode("utf-8")
        decoder = OutputDecoder()
        pieces = [decoder.feed(data[at:at + 65_535]) for at in range(0, len(data), 65_535)]
        self.assertGreater(len(pieces[1]), 0)
        self.assertEqual("".join(pieces) + decoder.feed(b"", final=True), text)

    def test_wide_text_and_garbage(self) -> None:
        self.assertEqual(OutputDecoder().feed("ok\r\n".encode("utf-16-le"), final=True), "ok\r\n")
        self.assertIsInstance(OutputDecoder().feed(bytes(range(256)), final=True), str)


if __name__ == "__main__":
    unittest.main()
