"""The launcher with small stand-in versions. ``test_launcher.py crash N ...`` is a helper process that dies
just before its Nth file operation, like a power cut."""

import ast
import contextlib
import ctypes
import importlib.util
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:  # as a helper process, this file starts by its path
    sys.path.insert(0, str(ROOT))

from tests.test_store import remove_folder  # noqa: E402

# Beside the source folder's packages, or beside "versions" in an installed copy.
PLACES = (ROOT / "launcher" / "launcher.py", ROOT.parents[1] / "launcher" / "launcher.py")
LAUNCHER = next((path for path in PLACES if path.is_file()), None)
NO_WINDOW = subprocess.CREATE_NO_WINDOW


@contextlib.contextmanager
def exclusively(path):
    """Hold a file so that nobody else may open, change or delete it."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = ctypes.c_void_p
    handle = ctypes.c_void_p(kernel32.CreateFileW(str(path), 0x80000000, 0, None, 3, 0, None))
    try:
        yield
    finally:
        kernel32.CloseHandle(handle)


def load_launcher():
    spec = importlib.util.spec_from_file_location("launcher_under_test", LAUNCHER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


launcher = load_launcher() if LAUNCHER else None

# A stand-in for Buddy. The plan is Python code that uses these helpers.
FAKE = '''
import json, msvcrt, os, sqlite3, sys, time
VERSION, ROOT = os.environ["BUDDY_VERSION"], os.environ["BUDDY_ROOT"]
DATA = os.path.dirname(sys.argv[sys.argv.index("--config") + 1])
only_open = bool(os.environ.get("BUDDY_ONLY_OPEN"))
def note(text):
    with open(os.path.join(DATA, "runs.txt"), "a") as file:
        file.write(text + "\\n")
note(VERSION + (" opens" if only_open else " " + sys.argv[-1]))
if only_open:
    sys.exit(0)
lock = os.open(os.path.join(DATA, "buddy.lock"), os.O_RDWR | os.O_CREAT)
msvcrt.locking(lock, msvcrt.LK_NBLCK, 1)
def report(**facts):
    place = os.environ["BUDDY_LAUNCHER_STATUS"]
    with open(place + ".tmp", "w") as file:
        json.dump(facts, file)
    os.replace(place + ".tmp", place)
def healthy(seconds=0.6, **more):
    report(healthy=True, **more)
    time.sleep(seconds)
def runs():
    with open(os.path.join(DATA, "runs.txt")) as file:
        return sum(line.startswith(VERSION + " ") for line in file)
def database(schema=None, event=None):
    con = sqlite3.connect(os.path.join(DATA, "buddy.db"), isolation_level=None)
    con.execute("PRAGMA journal_mode=WAL")
    if schema: con.execute(f"PRAGMA user_version={schema}")
    if event: con.execute("INSERT INTO events(text) VALUES (?)", (event,))
    os._exit(9) if event == "die" else con.close()
'''


@unittest.skipIf(launcher is None, "this copy of the source comes without the launcher")
class LauncherCase(unittest.TestCase):
    def setUp(self):
        self.top = Path(os.path.realpath(tempfile.mkdtemp(prefix="buddy-launcher-")))
        self.addCleanup(remove_folder, self.top)
        self.root, self.data = self.top / "root", self.top / "data"
        (self.root / "versions").mkdir(parents=True)
        self.data.mkdir()
        self.arguments = ["--config", str(self.data / "config.toml")]

    def make_database(self, schema=1):
        with contextlib.closing(sqlite3.connect(self.data / "buddy.db")) as con:
            con.execute("CREATE TABLE events (seq INTEGER PRIMARY KEY, text TEXT)")
            con.execute("INSERT INTO events(text) VALUES ('first')")
            con.execute(f"PRAGMA user_version={schema}")
            con.commit()

    def events(self, path=None):
        with contextlib.closing(sqlite3.connect(path or self.data / "buddy.db")) as con:
            return (con.execute("PRAGMA user_version").fetchone()[0],
                    [row[0] for row in con.execute("SELECT text FROM events ORDER BY seq")])

    def staged(self, plan, schema=1):
        folder = Path(tempfile.mkdtemp(prefix="staged-", dir=self.top))
        for name, text in (("buddy/__init__.py", ""), ("buddy/__main__.py", FAKE + plan),
                           ("buddy/store.py", f"SCHEMA_VERSION = {schema}\n"), ("tests/test_x.py", ""), ("docs/A.md", "")):
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(text, encoding="utf-8")
        return folder

    def add(self, name, plan, schema=1, good=False):
        """Install a stand-in version. ``good`` marks it as one that has worked for a long time."""
        version = launcher.install(self.root, self.staged(f"# {name}\n{plan}", schema), name)["id"]
        if good:
            self.change(healthy=True, healthy_since=1.0)
        return version

    def change(self, **values):
        launcher.change_state(self.root, lambda state: state.update(values))

    def state(self):
        return launcher.read_state(self.root)

    def start(self, command="start", **options):
        """Run the launcher in this process, with short waits. The versions are real child processes."""
        class Quick(launcher.Launcher):
            def __init__(inner, root, arguments):
                super().__init__(root, arguments)
                inner.health_seconds, inner.crash_pauses, inner.trial_pause = 60.0, (0.0,), 0.0
                for name, value in options.items():
                    setattr(inner, name, value)

            def log(inner, text):
                self.said.append(text)
                with contextlib.redirect_stderr(None):
                    super().log(text)

        self.said = []
        with mock.patch.object(launcher, "Launcher", Quick), mock.patch.dict(os.environ, {"BUDDY_NO_WINDOW": "1"}):
            return launcher.main([*self.arguments, *command.split()], self.root)

    def runs(self):
        path = self.data / "runs.txt"
        return path.read_text().splitlines() if path.exists() else []


# A launcher that stands still just after Windows has created the version's process, whichever call did it.
STALLED = '''
import _winapi, importlib.util, os, sys, time
from pathlib import Path
place, root, pids, *arguments = sys.argv[1:]
spec = importlib.util.spec_from_file_location("launcher_under_test", place)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
def stall(pid):
    with open(pids + ".new", "w") as file:
        file.write(str(pid))
    os.replace(pids + ".new", pids)
    time.sleep(120)
standard, own = _winapi.CreateProcess, module._kernel32.CreateProcessW
def by_standard_library(*given):
    made = standard(*given)
    stall(made[2])
    return made
def by_launcher(*given):
    made = own(*given)
    if made:
        stall(given[-1]._obj.dwProcessId)
    return made
_winapi.CreateProcess, module._kernel32.CreateProcessW = by_standard_library, by_launcher
module.main(arguments, Path(root))
'''

STOP = "healthy(); sys.exit(76)"
QUIT = "report(quit=True); sys.exit(76)"


class TrialTests(LauncherCase):
    def test_a_first_version_works_and_stops(self):
        one = self.add("1", STOP)
        self.assertEqual(self.start(), 0)
        self.assertEqual(self.runs(), [f"{one} start"])
        state = self.state()
        self.assertTrue(state["healthy"])
        self.assertAlmostEqual(state["healthy_since"], time.time(), delta=30)

    def test_a_good_update_stays(self):
        one, two = self.add("1", STOP, good=True), self.add("2", STOP)
        for _ in range(2):
            self.assertEqual(self.start(), 0)
        self.assertEqual(self.runs(), [f"{two} start"] * 2)
        self.assertEqual((self.state()["version"], self.state()["previous"]["version"]), (two, one))

    def test_bad_updates_go_back_once(self):
        plans = {"crash": "sys.exit(1)", "import error": "import no_such_module", "says nothing": "time.sleep(60)",
                 "leaves quietly": "sys.exit(0)", "says stopped": "sys.exit(76)", "says elsewhere": "sys.exit(77)", "cannot start": "sys.exit(78)", "killed": "os._exit(3)"}
        for name, plan in plans.items():
            with self.subTest(name):
                self.setUp()
                one, two = self.add("1", STOP, good=True), self.add("2", plan)
                self.assertEqual(self.start(health_seconds=8.0 if name == "says nothing" else 60.0), 0)
                tries = 1 if name.startswith("says") else 2  # one that could not start may have met a held file
                self.assertEqual(self.runs(), [f"{two} start"] * tries + [f"{one} start"])
                state = self.state()
                self.assertEqual((state["version"], state["healthy"], state["previous"]), (one, True, None))
                self.assertIn(two, state["bad"])
                self.assertEqual((state["notice"]["failed_version"], state["notice"]["running_version"]), (two, one))
                self.assertEqual(self.start(), 0)
                self.assertEqual(self.runs()[tries + 1:], [f"{one} start"])
                self.assertIn("Went back", (self.root / "versions" / "launcher.log").read_text())

    def test_the_way_back_skips_a_damaged_version(self):
        one = self.add("1", STOP, good=True)
        two = self.add("2", STOP, good=True)
        three = self.add("3", "sys.exit(1)")
        (self.root / "versions" / two / "buddy" / "store.py").write_text("changed")
        self.assertEqual(self.start(), 0)
        self.assertEqual(self.runs(), [f"{three} start"] * 2 + [f"{one} start"])

    def test_the_user_stops_during_the_trial(self):
        self.add("1", STOP, good=True)
        one, two = self.state()["version"], self.add("2", QUIT)
        for count in (1, 2, 3):
            self.assertEqual(self.start(), 0)
            self.assertEqual((self.state()["version"], self.state()["attempts"]), (two, count))
        # It ended as the user wished each time, but it never showed that it works.
        self.assertEqual(self.start(), 0)
        self.assertEqual((self.state()["version"], self.runs()[-1]), (one, f"{one} start"))

    def test_interrupted_trials_do_not_go_on_for_ever(self):
        one, two = self.add("1", STOP, good=True), self.add("2", STOP)
        self.change(attempts=3)
        self.assertEqual(self.start(), 0)
        self.assertEqual(self.runs(), [f"{one} start"])
        self.assertIn("3 times", self.state()["bad"][two]["reason"])

    KEY = "sk_" + "A1b2C3d4" * 4  # made up. It could be the name of a function, too.

    # Every way that we could think of. The key itself is not in the source, else it would rightly be in the version's folder.
    LEAKS = f"""k = bytes.fromhex('{KEY.encode().hex()}').decode()
import buddy.store
def write(text): print(text, file=sys.stderr, flush=True)
def fail(name, file, text):
    try: exec(compile(f"def {{name}}(): raise ValueError({{text!r}})\\n{{name}}()", file, "exec"), {{}})
    except ValueError:
        import traceback; traceback.print_exc()
def database_error(): return sqlite3.connect(DATA).execute(k)
write(k); write('before ' + k + ' after'); write('Bearer ' + k); write(k[:15]); write(k[15:]); write(' '.join(k)); write(k[::-1])
fail(k, k + '.py', k); fail(k, __file__, k); fail('write', k, k); fail('write', __file__, k)
write('Traceback (most recent call last):'); write('  File "' + __file__ + '", line 1, in ' + k); write('    ' + k); write(k + ': ' + k)
write('Traceback (most recent call last):'); write('  File "' + k + '", line 1, in write'); write('buddy.' + k + ': x')
write('Traceback (most recent call last):'); write('  File "buddy/../buddy/' + k + '/../store.py", line 1'); write('ValueError.' + k)
write('Buddy: ' + k + ' is not valid TOML'); write('[WinError 5] ' + k); write('Buddy: [WinError ' + k + ']')
sys.stderr.flush(); sys.stderr.buffer.write((k + chr(10) + 'ValueError: ' + k + chr(10)).encode('utf-16')); sys.stderr.flush(); write('')
"""

    def assertNoKey(self):
        """In no file at all, however it was written. ``launcher.log``, ``current.json`` and the records are among them."""
        files = [path for path in self.top.rglob("*") if path.is_file()]
        names = {path.name for path in files if path.parent == self.root / "versions" or path.parent == self.root}
        self.assertLessEqual({"current.json", "launcher.json"}, names)
        spread = " ".join(self.KEY)
        wanted = [word.encode(code) for word in (self.KEY, self.KEY[3:15], self.KEY[-15:], self.KEY[::-1], spread, "A1b2C3d4")
                  for code in ("utf-8", "utf-16-le")]
        self.assertEqual([path for path in files for word in wanted if word in path.read_bytes()], [])

    def test_nothing_that_a_version_wrote_is_kept_but_known_places(self):
        self.add("1", STOP, good=True)
        two = self.add("2", self.LEAKS + "raise database_error()")
        said, shown = io.StringIO(), []
        with contextlib.redirect_stderr(said), mock.patch.object(launcher, "_box", lambda text, style: shown.append(text) or 0):
            self.assertEqual(self.start(), 0)
        output = self.state()["notice"]["last_output"]
        self.assertEqual(launcher.read_record(self.root, two)["failed"]["output"], output)
        lines = output.splitlines()
        self.assertEqual(lines[-1], "More text was left out, because it may contain a key.")
        self.assertEqual(lines[-2], "sqlite3.OperationalError")
        self.assertRegex(lines[-3], r'^  File "buddy/__main__\.py", line \d+, in database_error$')
        self.assertRegex(lines[-4], r'^  File "buddy/__main__\.py", line \d+, in <module>$')
        self.assertIn("ValueError", lines)
        self.assertIn('  File "buddy/store.py", line 1', lines)
        self.assertIn("The settings file could not be read, because it is not written correctly.", lines)
        self.assertNoKey()
        self.assertNotIn("A1b2C3d4", said.getvalue() + "".join(shown) + "".join(self.said))
        self.assertIn('File "buddy/__main__.py"', said.getvalue())
        self.assertIn("Updates page", self.state()["notice"]["advice"])
        self.assertEqual(launcher.recognise(output, self.root / "versions" / two), output)  # it comes out unchanged

    def test_a_flood_of_output_takes_no_time(self):
        two = self.root / "versions" / self.add("2", STOP)
        frames = [f'  File "{two}\\buddy\\__main__.py", line {number}, in note' for number in range(1, 9)]
        floods = {"one line": "Buddy: " + "key " * 60_000, "frames": "\n".join(frames * 3000), "names": "\n".join(
            f'  File "{two}\\buddy\\{number}.py", line 1' for number in range(3000)), "quotes": '  File "' * 30_000,
            "exceptions": "\n".join(f"{launcher._TRACEBACK}\n" + "a." * 8 + f"B{number}" for number in range(3000)), "dots": launcher._TRACEBACK + "\n" + "a." * 100_000}
        for name, text in floods.items():
            with self.subTest(name):
                began = time.monotonic()
                self.assertLess(len(launcher.recognise(text, two)), 20_000)
                self.assertLess(time.monotonic() - began, 5)

        lines = launcher.recognise("\n".join(f'  File "{two}\\buddy\\__main__.py", line 1, in f{number}\n  File "{number}.py", line 1'
                                             for number in range(900)) + f"\n{launcher._TRACEBACK}\n{frames[7]}\nValueError: x", two).splitlines()
        self.assertEqual(lines[-3:-1], ['  File "buddy/__main__.py", line 8, in note', "ValueError"])  # the end counts

    def test_names_that_are_no_files_of_buddy_are_never_opened(self):
        """Devices would wait for ever, and a share could be on another PC."""
        two = self.root / "versions" / self.add("2", STOP)
        opened, real = [], launcher.read_patiently
        with mock.patch.object(launcher, "read_patiently", lambda path: opened.append(Path(path)) or real(path)):
            for name in ("CON.py", "CONIN$.py", "NUL.py", "buddy/CON.py", r"\\127.0.0.1\none\a.py", "//127.0.0.1/none/a.py", r"\\.\pipe\a.py",
                         r"\\?\UNC\127.0.0.1\none\a.py", "../../../secret.py", str(two) + "x/a.py", "buddy/__main__.py:a.py", "C:a.py"):
                for text in (f'  File "{name}", line 1', f'  File "{two}\\{name}", line 1'):
                    began = time.monotonic()
                    self.assertEqual(launcher.recognise(text, two), launcher._LEFT_OUT, name)
                    self.assertLess(time.monotonic() - began, 2, name)
        self.assertEqual(opened, [])

    def test_the_kinds_of_errors(self):
        two = self.root / "versions" / self.add("2", "class OwnError(Exception): pass")
        loaded = set(sys.modules)
        for name, kept in (("ValueError", True), ("sqlite3.OperationalError", True), ("ssl.SSLError", True), ("NoSuchError", False),
                           ("buddy.__main__.OwnError", True), ("buddy.__main__.OtherError", False), ("ssl.sk_A1b2", False),
                           ("xmlrpc.client.Fault", None), ("not a name", False)):
            with self.subTest(name):
                lines = launcher.recognise(f"{launcher._TRACEBACK}\n{name}: {self.KEY}", two).splitlines()
                if kept is not None:  # else it depends on whether this Python has its library as files
                    self.assertEqual(lines[1], name if kept else "An error of another kind.")
                self.assertEqual(launcher.recognise("\n".join(lines), two).splitlines(), lines)
        self.assertEqual(set(sys.modules) - loaded, set())  # nothing is loaded for it

    def test_trouble_with_the_output_never_stops_buddy(self):
        """Each step of the recognition fails, for the output of a new version and for what an older launcher kept."""
        raw = f"{launcher._TRACEBACK}\\n  File \"buddy/store.py\", line 1, in note\\nssl.SSLError: x"
        steps = [(launcher, name) for name in ("_recognised", "_place", "_source", "_is_exception", "_FRAME", "_CLASS", "_SENTENCES", "_ERRORS")]
        steps += [(launcher.os.path, "isfile"), (launcher, "recognise")]
        for owner, step in steps:
            for error in (ImportError("held"), MemoryError(), launcher.PcProblem("held"), PermissionError(13, "held"), RecursionError()):
                if type(error) is not MemoryError and step not in ("_recognised", "_source"):
                    continue
                with self.subTest(step, error=type(error).__name__):
                    self.setUp()
                    one = self.add("1", STOP, good=True)
                    self.change(notice={"kind": "stopped", "running_version": one, "last_output": raw.replace("\\n", "\n")})
                    two = self.add("2", f"print('{raw}', file=sys.stderr); sys.exit(1)")
                    broken = mock.MagicMock(side_effect=error)
                    for name in ("fullmatch", "items", "values", "__contains__"):
                        getattr(broken, name).side_effect = error
                    fails = launcher.recognise if step == "recognise" else None
                    if fails:  # only for what an older launcher kept; in ``_watch`` it is the outermost step itself
                        broken.side_effect = lambda text, version: fails(text, version) if version.name == two else exec("raise MemoryError")
                    with mock.patch.object(owner, step, broken):
                        self.assertEqual(self.start(), 0)
                    self.assertEqual(self.runs(), [f"{two} start"] * 2 + [f"{one} start"])
                    if not fails:
                        self.assertEqual(self.state()["notice"]["last_output"].splitlines()[-1], launcher._LEFT_OUT)
                    self.assertNotIn("SSLError: x", (self.root / "current.json").read_text())

    def test_a_proven_version_that_cannot_start_says_no_key_either(self):
        two = self.add("2", self.LEAKS + "write('Buddy: api.model must be text.'); sys.exit(78)", good=True)
        said = io.StringIO()
        with contextlib.redirect_stderr(said):
            self.assertEqual(self.start(), 1)
        self.assertEqual(self.runs(), [f"{two} start"] * 2)
        self.assertIn("One of the settings is not correct.", self.said[-1])
        self.assertIn('buddy.cmd" probe', self.said[-1])
        self.assertNotIn("A1b2C3d4", said.getvalue() + "".join(self.said))
        self.assertNoKey()

    def test_what_an_older_launcher_kept_is_shortened(self):
        """Up to 0.3.0: ``failing_output`` and ``notice.last_output`` in current.json, ``failed.output`` in versions\\<id>.json."""
        one, two, three = self.add("1", STOP, good=True), self.add("2", STOP), self.add("3", STOP)
        raw = {version: f'{self.KEY}\nTraceback (most recent call last):\n  File "{self.root / "versions" / version / "buddy" / "__main__.py"}", line 9, in note\n    x = "{self.KEY}"\nKeyError: {self.KEY}\n'
               for version in (two, three)}
        short = ('Traceback (most recent call last):\n  File "buddy/__main__.py", line 9, in note\nKeyError\n'
                 "More text was left out, because it may contain a key.")
        for held in (False, True):
            with self.subTest(held=held):
                for version in (two, three):
                    launcher.change_record(self.root, version, failed={"reason": "r", "at": 1.0, "output": raw[version]})
                launcher.select(self.root, one)
                self.change(short_output=None, failing_output=raw[two], healthy=True, notice={
                    "kind": "failed", "failed_version": two, "running_version": one, "reason": "r", "last_output": raw[two]})
                with exclusively(self.root / "versions" / f"{three}.json") if held else contextlib.nullcontext():
                    self.assertEqual(self.start(), 0)
                self.assertEqual(self.state()["short_output"], not held)
                self.assertEqual(self.start(), 0)
                self.assertTrue(self.state()["short_output"])
                self.assertEqual(self.state()["notice"]["last_output"], short)
                for version in (two, three):
                    failed = launcher.read_record(self.root, version)["failed"]
                    self.assertEqual((failed["output"], failed["reason"]), (short, "r"))
                self.assertNoKey()

    def test_a_full_disk_is_not_a_bad_version(self):
        self.make_database()
        self.add("1", STOP, good=True)
        two = self.add("2", STOP)
        full = OSError(28, "No space left on device")
        with mock.patch.object(launcher, "copy_database", side_effect=full):
            self.assertEqual(self.start(), 1)
        self.assertIn("disk is full", self.said[-1])
        state = self.state()
        self.assertEqual((state["version"], state["bad"], state.get("failing"), state["attempts"]), (two, {}, None, 0))
        with mock.patch.object(launcher.Launcher, "_disk_is_full", return_value=True):
            three = self.add("3", "sys.exit(1)")
            for count in (1, 2, 3):
                self.assertEqual(self.start(), 1)
                self.assertIn("almost full", self.said[-1])
                self.assertEqual((self.state()["bad"], self.state()["attempts"]), ({}, count))
            self.assertEqual(self.start(), 0)  # it had its chances
            self.assertIn(three, self.state()["bad"])
            self.add("4", "healthy(0.4); sys.exit(1 if runs() == 1 else 76)", good=True)
            self.assertEqual(self.start(), 0)  # a version that worked is started again as always
        launcher.select(self.root, two)
        self.assertEqual(self.start(), 0)
        self.assertTrue(self.state()["healthy"])

    def test_no_version_to_go_back_to(self):
        one = self.add("1", "sys.exit(1)")
        for count in (1, 2):
            self.assertEqual(self.start(), 1)
            self.assertEqual(self.runs(), [f"{one} start"] * 2 * count)
            self.assertIn("no other version", self.said[-1])

    def test_a_typing_mistake_is_not_a_failure(self):
        self.add("1", STOP, good=True)
        two = self.add("2", STOP)
        self.assertEqual(self.start("start --windw"), 1)
        self.assertEqual((self.runs(), self.state()["version"], self.state()["attempts"]), ([], two, 0))

    def test_the_window_opens_once(self):
        one = self.add("1", "healthy(window=True); sys.exit(75 if runs() == 1 else 76)")
        self.assertEqual(self.start(), 0)
        self.assertEqual(self.runs(), [f"{one} start", f"{one} run"])


class CrashLoopTests(LauncherCase):
    def test_slow_loops_end_within_a_day(self):
        """Crashes and restarts too far apart for the quick limits, and over several starts by hand."""
        for plan, kind, most in (("healthy(0.3); sys.exit(1)", "crash", 4), ("healthy(0.1); sys.exit(75)", "restart", 4)):
            self.setUp()
            one = self.add("1", plan, good=True)
            self.change(notice={"kind": "database", "kept_work": "C:\\kept.db", "logged": True})
            limits = {"day_limits": {"crash": most, "restart": most}, "crash_window": 0.0, "quick_restart": 0.0}
            self.assertEqual(self.start(**limits), 1)
            self.assertEqual(len(self.runs()), most)
            self.assertIn("within a day", self.state()["notice"]["reason"])
            notice = self.state()["notice"]
            self.assertIn("Start Menu", notice["advice"])
            self.assertEqual((notice["kind"], notice["kept_work"], notice["running_version"]), ("stopped", "C:\\kept.db", one))
            self.assertEqual(self.start(**limits), 1)
            self.assertEqual(len(self.runs()), most + 1, kind)  # the user may try, but only once each time
            self.change(ends=[[time.time() - 90_000, kind, one]] * 50)
            self.assertEqual(self.start(**limits), 1)
            self.assertEqual(len(self.runs()), 2 * most + 1)

    def test_a_new_version_that_crashes_slowly_is_replaced(self):
        one, two = self.add("1", STOP, good=True), self.add("2", "healthy(0.4); sys.exit(1)")
        limits = {"day_limits": {"crash": 4, "restart": 50}, "crash_window": 0.0}
        self.assertEqual(self.start(**limits), 0)
        self.assertEqual(self.runs(), [f"{two} start"] * 4 + [f"{one} start"])
        self.assertEqual(self.state()["notice"]["kind"], "failed")

    def test_each_version_has_its_own_count(self):
        one = self.add("1", "healthy(0.4); sys.exit(1 if runs() == 1 else 76)", good=True)
        self.change(ends=[[time.time(), "crash", "another"]] * 9)
        self.assertEqual(self.start(), 0)
        self.assertEqual(self.runs(), [f"{one} start"] * 2)

    def test_restarts_that_the_user_asked_for_do_not_count(self):
        self.add("1", "report(healthy=True, restart='user'); time.sleep(0.4); sys.exit(75 if runs() < 6 else 76)", good=True)
        self.assertEqual(self.start(day_limits={"crash": 9, "restart": 3, "user restart": 200}, quick_restart=0.0), 0)
        self.assertEqual(len(self.runs()), 6)

    def test_restarts_by_the_user_have_a_high_limit_of_their_own(self):
        """A version could claim for ever that the user asked for its restarts."""
        self.assertGreaterEqual(launcher.Launcher(self.root, self.arguments).day_limits["user restart"], 100)
        one = self.add("1", "report(healthy=True, restart='user'); time.sleep(0.4); sys.exit(75)", good=True)
        limits = {"day_limits": {"crash": 9, "restart": 9, "user restart": 4}, "quick_restart": 0.0}
        self.assertEqual(self.start(**limits), 1)
        self.assertEqual(len(self.runs()), 4)
        notice = self.state()["notice"]
        self.assertEqual((notice["kind"], notice["running_version"]), ("stopped", one))
        self.assertIn("on request", notice["reason"])

    def test_a_proven_version_is_started_again_but_not_for_ever(self):
        self.add("0", STOP, good=True)
        one = self.add("1", "healthy(0.4); sys.exit(1)", good=True)
        self.assertEqual(self.start(), 1)
        self.assertEqual(self.runs(), [f"{one} start"] * 3)
        self.assertEqual(self.state()["version"], one)

    def test_a_single_crash_is_survived(self):
        self.add("1", "healthy(0.4); sys.exit(1 if runs() == 1 else 76)", good=True)
        self.assertEqual(self.start(), 0)
        self.assertEqual(len(self.runs()), 2)
        self.assertEqual(self.state()["bad"], {})

    def test_a_new_version_that_keeps_crashing_is_replaced(self):
        one, two = self.add("1", STOP, good=True), self.add("2", "healthy(0.4); sys.exit(1)")
        self.assertEqual(self.start(), 0)
        self.assertEqual(self.runs(), [f"{two} start"] * 3 + [f"{one} start"])

    def test_endless_restarts_are_stopped(self):
        self.add("1", "healthy(0.05); sys.exit(75)", good=True)
        self.assertEqual(self.start(), 1)
        self.assertEqual(len(self.runs()), 5)

    def test_wrong_surroundings_are_tried_once_more(self):
        self.add("1", "sys.exit(78)", good=True)
        self.assertEqual(self.start(), 1)
        self.assertEqual(len(self.runs()), 2)
        self.setUp()
        self.add("1", "if runs() == 1: sys.exit(78)\n" + STOP, good=True)
        self.assertEqual(self.start(), 0)
        self.assertEqual(len(self.runs()), 2)

    def test_a_restart_uses_the_newly_selected_version(self):
        two = self.add("2", STOP, good=True)
        one = self.add("1", f"""
import importlib.util
from pathlib import Path
spec = importlib.util.spec_from_file_location("l", {str(LAUNCHER)!r})
l = importlib.util.module_from_spec(spec)
spec.loader.exec_module(l)
healthy()
l.select(Path(ROOT), {two!r})
sys.exit(75)""", good=True)
        self.assertEqual(self.start(), 0)
        self.assertEqual(self.runs(), [f"{one} start", f"{two} start"])


class DamageTests(LauncherCase):
    def damage(self, version, how):
        folder = self.root / "versions" / version
        if how == "missing":
            remove_folder(folder)
        elif how == "altered":
            (folder / "docs" / "A.md").write_text("x")
        elif how == "extra":
            (folder / "json.py").write_text("")
        elif how == "loose cache":
            (folder / "buddy" / "store.pyc").write_bytes(b"")
        else:
            subprocess.run(["cmd", "/c", "mklink", "/J", str(folder / "more"), str(self.data)], check=True,
                           capture_output=True, creationflags=NO_WINDOW)
            self.addCleanup(os.rmdir, folder / "more")

    def test_the_selected_version_is_damaged(self):
        for how in ("missing", "altered", "extra", "loose cache", "link"):
            with self.subTest(how):
                self.setUp()
                one, two = self.add("1", STOP, good=True), self.add("2", STOP, good=True)
                self.damage(two, how)
                self.assertEqual(self.start(), 0)
                self.assertEqual(self.runs(), [f"{one} start"])

    def test_a_held_current_json_is_not_a_damaged_one(self):
        one, two = self.add("1", STOP, good=True), self.add("2", STOP, good=True)
        launcher.select(self.root, one)
        self.change(healthy=True)
        path = self.root / "current.json"
        before = path.read_bytes()
        with exclusively(path):
            with self.assertRaises(launcher.PcProblem), launcher.patience(0.2):
                launcher.read_patiently(path)
            with mock.patch.object(launcher, "HELD_SECONDS", 0.3):
                self.assertEqual(self.start(), 1)
        self.assertIn("Another program holds it", self.said[-1])
        self.assertEqual((path.read_bytes(), self.runs()), (before, []))
        holder = threading.Thread(target=self.hold_for, args=(path, 1.0))
        holder.start()
        time.sleep(0.2)
        self.assertEqual(launcher.read_state(self.root)["version"], one)
        holder.join()
        self.assertNotEqual(one, two)

    @staticmethod
    def hold_for(path, seconds):
        with exclusively(path):
            time.sleep(seconds)

    def test_the_record_of_another_version_cannot_stop_buddy(self):
        zero, one, two = [self.add(name, STOP, good=True) for name in "012"]
        for version in (zero, one, two):
            launcher.change_record(self.root, version, healthy_since=1.0)
        with exclusively(self.root / "versions" / f"{zero}.json"), mock.patch.object(launcher, "HELD_SECONDS", 0.2):
            self.assertEqual(self.start(), 0)
            self.assertEqual(self.start("go-back"), 0)
        self.assertEqual(self.runs(), [f"{two} start", f"{one} start"])

    def test_the_right_version_is_not_replaced_by_an_older_one_while_it_is_held(self):
        self.make_database()
        one, two = self.add("1", STOP, good=True), self.add("2", STOP, good=True)
        three = self.add("3", "database(3, 'x'); sys.exit(1)", schema=3)
        for version, at in ((one, 1.0), (two, 2.0)):
            launcher.change_record(self.root, version, healthy_since=at)
        self.assertEqual(self.state()["previous"]["version"], two)
        with exclusively(self.root / "versions" / f"{two}.json"), mock.patch.object(launcher, "HELD_SECONDS", 0.2):
            for command in ("start", "go-back"):
                self.assertEqual(self.start(command), 1)
                self.assertIn(f"cannot read what it knows about version {two}", self.said[-1])
                self.assertEqual((self.state()["version"], self.state()["bad"]), (three, {}))
        self.assertEqual(self.runs(), [f"{three} start"] * 2)
        self.assertEqual(self.start(), 0)
        self.assertEqual((self.state()["version"], self.runs()[-1]), (two, f"{two} start"))
        self.assertEqual(self.events(), (1, ["first"]))

    def test_a_healthy_report_clears_what_an_interrupted_way_back_left(self):
        one = self.add("1", STOP, good=True)
        two = self.add("2", STOP, good=True)
        launcher.change_record(self.root, two, taken_back=5.0, healthy_since=None)  # a power cut came right after this
        self.assertEqual(self.start(), 0)
        record = launcher.read_record(self.root, two)
        self.assertEqual((self.state()["version"], record["taken_back"]), (two, None))
        self.assertIsNotNone(record["healthy_since"], one)

    def test_a_repair_never_picks_a_rejected_version(self):
        zero, one = self.add("0", STOP, good=True), self.add("1", STOP, good=True)
        bad = self.add("2", "sys.exit(1)")
        self.assertEqual(self.start(), 0)
        self.assertEqual(self.state()["version"], one)
        three = self.add("3", STOP)
        launcher.select(self.root, zero)  # the user takes 3 back
        self.assertTrue(launcher.read_record(self.root, three)["taken_back"])
        self.assertTrue(launcher.read_record(self.root, bad)["failed"])
        (self.root / "current.json").unlink()
        self.assertEqual(self.start(), 0)
        self.assertEqual(self.state()["version"], one)
        launcher.select(self.root, three)  # asked for by name, it is wanted again
        self.assertIsNone(launcher.read_record(self.root, three)["taken_back"])

    def test_a_cache_that_stays_is_a_problem(self):
        one, two = self.add("1", STOP, good=True), self.add("2", STOP, good=True)
        cache = self.root / "versions" / two / "buddy" / "__pycache__"
        cache.mkdir()
        (cache / "store.cpython-313.pyc").write_bytes(b"x")
        with exclusively(cache / "store.cpython-313.pyc"), mock.patch.object(launcher, "HELD_SECONDS", 0.1):
            for _ in range(2):
                self.assertEqual(self.start(), 1)
            self.assertEqual((self.runs(), self.state()["bad"]), ([], {}))
            self.assertEqual(self.start(), 0)
        self.assertEqual(self.runs(), [f"{one} start"])
        self.assertIn("__pycache__", self.state()["bad"][two]["reason"])

    def test_python_neither_reads_nor_writes_caches_there(self):
        plan = "import buddy.store as s, importlib.util as u; note(str(sys.dont_write_bytecode) + ' ' + "
        plan += "u.cache_from_source(s.__file__)); " + STOP
        planted = self.root / "versions" / ".no-cache"
        planted.mkdir()
        one = self.add("1", plan, good=True)
        self.assertEqual(self.start(), 0)
        wrote, _, place = self.runs()[-1].partition(" ")
        self.assertEqual(wrote, "True")
        # The place for cached files lies below a file, so nobody can ever put anything there.
        self.assertTrue(any(parent.is_file() for parent in Path(place).parents), place)
        self.assertFalse(planted.exists(), one)
        self.assertEqual(list(self.root.rglob("*.pyc")), [])

    def test_python_caches_do_not_count_and_are_removed(self):
        one = self.add("1", STOP, good=True)
        cache = self.root / "versions" / one / "buddy" / "__pycache__"
        cache.mkdir()
        (cache / "store.cpython-313.pyc").write_bytes(b"old")
        self.assertEqual(self.start(), 0)
        self.assertFalse(cache.exists())

    def test_everything_but_an_old_version_is_damaged(self):
        zero, one, two = [self.add(name, STOP, good=True) for name in "012"]
        self.damage(one, "missing")
        self.damage(two, "altered")
        self.assertEqual(self.start(), 0)
        self.assertEqual(self.runs(), [f"{zero} start"])

    def test_nothing_is_left(self):
        for version in [self.add(name, STOP, good=True) for name in "12"]:
            self.damage(version, "altered")
        self.assertEqual(self.start(), 1)
        self.assertEqual(self.runs(), [])

    def test_current_json_is_damaged_or_missing(self):
        self.add("1", STOP, good=True)
        two = self.add("2", STOP, good=True)
        for text in ("", "{", "[]", '{"version": 5}', None):
            path = self.root / "current.json"
            path.unlink() if text is None else path.write_text(text)
            self.assertEqual(self.start(), 0)
            self.assertEqual(self.runs()[-1], f"{two} start")

    def test_a_newer_format_is_left_alone(self):
        self.add("1", STOP, good=True)
        text = json.dumps({**self.state(), "format": 99})
        (self.root / "current.json").write_text(text)
        self.assertEqual(self.start(), 1)
        self.assertEqual((self.root / "current.json").read_text(), text)


class DatabaseTests(LauncherCase):
    def setUp(self):
        super().setUp()
        self.make_database()

    def test_a_broken_version_changed_the_database(self):
        one = self.add("1", STOP, good=True)
        self.add("2", "database(schema=2); sys.exit(1)", schema=2)
        self.assertEqual(self.start(), 0)
        self.assertEqual(self.runs()[-1], f"{one} start")
        self.assertEqual(self.events(), (1, ["first"]))
        state = self.state()
        self.assertFalse(state["restored"]["work_lost"])
        self.assertEqual(self.events(state["notice"]["kept_work"]), (2, ["first"]))

    def test_later_work_is_kept_apart_and_reported(self):
        one = self.add("1", STOP, good=True)
        self.add("2", "database(2, 'second'); healthy(); sys.exit(76)", schema=2)
        self.start()
        self.assertEqual(self.start("rollback"), 0)
        self.assertEqual(self.start(), 0)
        self.assertEqual(self.runs()[-1], f"{one} start")
        self.assertEqual(self.events(), (1, ["first"]))
        state = self.state()
        self.assertTrue(state["restored"]["work_lost"])
        self.assertEqual(self.events(state["restored"]["kept"]), (2, ["first", "second"]))
        self.assertEqual(state["notice"]["kept_work"], state["restored"]["kept"])

    def test_the_same_schema_keeps_the_work(self):
        self.add("1", STOP, good=True)
        self.add("2", "database(event='second'); database(event='die')")
        self.assertEqual(self.start(), 0)
        self.assertEqual(self.events(), (1, ["first", "second", "die", "second", "die"]))
        self.assertIsNone(self.state().get("restored"))

    def test_an_older_version_without_a_copy_is_not_started(self):
        old = self.add("1", STOP, good=True)
        new = self.add("2", STOP, schema=2, good=True)
        with contextlib.closing(sqlite3.connect(self.data / "buddy.db")) as con:
            con.execute("PRAGMA user_version=2")
        self.assertEqual(self.start("rollback"), 0)
        self.assertEqual(self.start(), 0)
        self.assertEqual(self.runs(), [f"{new} start"])
        self.assertIn("no older copy", self.state()["bad"][old]["reason"])

    def test_copies_are_bounded_and_the_needed_one_stays(self):
        self.add("0", STOP, good=True)
        for number in range(9):
            schema = 2 if number else 1
            self.add(f"1.{number}", f"database({schema}, 'x'); healthy(0.3); sys.exit(76)", schema=schema)
            self.start()
            time.sleep(1.05)  # copies are named by the second
        copies = sorted(path.name for path in (self.data / "db-copies").iterdir())
        self.assertLessEqual(len(copies), 7)
        self.assertTrue(any("schema1" in name for name in copies), copies)


class HeldFileTests(LauncherCase):
    """A virus scanner keeps files to itself for a while. That must not cost a good version, nor let a bad one in."""

    def setUp(self):
        super().setUp()
        self.make_database()
        (self.data / "config.toml").write_text("")
        self.one, self.two = self.add("1", STOP, good=True), self.add("2", STOP)
        self.file = self.root / "versions" / self.two / "docs" / "A.md"

    def held_for(self, path, seconds):
        """Hold it from now on, on another thread."""
        ready = threading.Event()

        def hold():
            with exclusively(path):
                ready.set()
                time.sleep(seconds)
        thread = threading.Thread(target=hold)
        thread.start()
        self.addCleanup(thread.join)
        ready.wait(5)

    def test_a_held_file_is_waited_for(self):
        for name in ("a file of the version", "buddy.db", "config.toml"):
            for proven in (False, True):
                with self.subTest(name, proven=proven):
                    self.setUp()
                    self.change(healthy=proven)
                    self.held_for(self.file if name.startswith("a file") else self.data / name, 1.5)
                    self.assertEqual(self.start(), 0)
                    state = self.state()
                    self.assertEqual((self.runs(), state["version"], state["bad"]), ([f"{self.two} start"], self.two, {}))

    def test_the_report_of_a_version_that_ended_is_not_lost(self):
        """It said that it works and ended a moment later. Meanwhile that could not be saved, or not be read."""
        real, read = launcher.Launcher._mark_healthy, launcher.read_patiently
        for what in ("current.json", "status"):
            with self.subTest(what):
                self.setUp()
                self.change(healthy=False)
                held = []

                def mark(inner, version):
                    if what == "current.json" and not held:
                        held.append(self.held_for(self.root / "current.json", 3.0))
                    real(inner, version)

                def reading(path):
                    if what == "status" and Path(path).name.startswith(".status") and Path(path).exists() and not held:
                        held.append(self.held_for(path, 1.5))
                    return read(path)
                with mock.patch.object(launcher.Launcher, "_mark_healthy", mark), \
                        mock.patch.object(launcher, "read_patiently", reading):
                    self.assertEqual(self.start(), 0)
                state = self.state()
                self.assertEqual((len(held), self.runs(), state["version"], state["healthy"], state["bad"]),
                                 (1, [f"{self.two} start"], self.two, True, {}))

    def test_a_key_file_that_cannot_be_read_does_not_keep_buddy_from_starting(self):
        for name in ("a folder", "held"):
            with self.subTest(name):
                self.setUp()
                key = self.data / "key.txt"
                key.mkdir() if name == "a folder" else key.write_text("fake-key-for-tests-only-123")
                (self.data / "config.toml").write_text(f"[api]\nkey_file = '{key}'\n")
                with exclusively(key) if name == "held" else contextlib.nullcontext():
                    began = time.monotonic()
                    self.assertEqual(self.start(), 0)
                    self.assertLess(time.monotonic() - began, 20)
                self.assertEqual((self.runs(), self.state()["healthy"], self.state()["bad"]), ([f"{self.two} start"], True, {}))

    def test_go_back_is_heard_while_a_locked_database_is_copied(self):
        with contextlib.closing(sqlite3.connect(self.data / "buddy.db", isolation_level=None)) as other:
            real, began = launcher.copy_database, []

            def copy(*given):
                other.execute("BEGIN EXCLUSIVE")
                began.append(time.monotonic())
                real(*given)
            with mock.patch.object(launcher, "copy_database", copy), \
                    mock.patch.object(launcher.Launcher, "_stop_wanted", lambda inner: bool(began) and time.monotonic() - began[0] > 1.0):
                self.assertEqual(self.start(), 0)
            self.assertLess(time.monotonic() - began[0], 6)
            self.assertEqual((self.runs(), self.state()["version"], self.state()["bad"]), ([], self.two, {}))
            began.clear()
            with mock.patch.object(launcher, "copy_database", copy), mock.patch.object(launcher, "HELD_SECONDS", 1.0):
                other.execute("ROLLBACK")
                self.assertEqual(self.start(), 1)
            self.assertLess(time.monotonic() - began[0], 8)
            self.assertIn("Another program holds it", self.said[-1])
            self.assertEqual((self.runs(), list((self.data / "db-copies").glob(".new-*"))), ([], []))
            other.execute("ROLLBACK")
        self.assertEqual(self.start(), 0)
        self.assertEqual((self.runs(), self.state()["healthy"]), ([f"{self.two} start"], True))

    def test_what_is_wrong_counts_at_once_also_after_waiting(self):
        self.file.write_text("changed")
        self.held_for(self.file, 1.5)
        self.assertEqual(self.start(), 0)
        self.assertEqual(self.runs(), [f"{self.one} start"])
        self.assertIn("not the ones that were installed", self.state()["bad"][self.two]["reason"])
        for change in (lambda: self.file.unlink(), lambda: remove_folder(self.file.parents[1])):
            self.setUp()
            change()
            with mock.patch.object(launcher.time, "sleep", side_effect=AssertionError("it waited")):
                self.assertIsNotNone(launcher.problem_with(self.root, self.two, self.state()["sha256"]))

    def test_what_changes_during_the_wait_is_noticed(self):
        """The files were good when they were checked. Then something else was waited for."""
        for name in ("A.md", "buddy.db", "config.toml"):
            with self.subTest(name):
                self.setUp()
                held = self.file if name == "A.md" else self.data / name
                other = self.root / "versions" / self.two / "buddy" / "__main__.py"  # comes before docs in the check
                real, changed = launcher.Launcher._waits, []

                def change(inner, error, waited):
                    if waited > 0.5 and not changed:
                        changed.append(other.write_text(other.read_text("utf-8") + chr(10) + "note('not checked')", "utf-8"))
                    real(inner, error, waited)
                self.held_for(held, 1.5)
                with mock.patch.object(launcher.Launcher, "_waits", change):
                    self.assertEqual(self.start(), 0)
                self.assertEqual((len(changed), self.runs()), (1, [f"{self.one} start"]))

    def test_a_file_that_stays_held_is_the_versions_fault_only_after_three_starts(self):
        with exclusively(self.file), mock.patch.object(launcher, "HELD_SECONDS", 0.1):
            for count in (1, 2):
                self.assertEqual(self.start(), 1)
                self.assertIn("Another program holds it", self.said[-1])
                state = launcher.read_state(self.root)  # from the disk, so the PC may be switched off in between
                self.assertEqual((state["version"], state["held"], state["bad"], self.runs()), (self.two, count, {}, []))
            self.assertEqual(self.start(), 0)
        self.assertEqual((self.state()["version"], self.state()["held"], self.runs()), (self.one, 0, [f"{self.one} start"]))
        self.assertIn("3 starts in a row", self.state()["bad"][self.two]["reason"])

    def test_the_count_ends_with_a_good_start_and_belongs_to_one_version(self):
        with exclusively(self.file), mock.patch.object(launcher, "HELD_SECONDS", 0.1):
            self.assertEqual([self.start(), self.start()], [1, 1])
        self.assertEqual(self.start(), 0)
        self.assertEqual((self.state()["version"], self.state()["held"]), (self.two, 0))
        self.change(held=2)
        launcher.select(self.root, self.one)
        self.assertEqual(self.state()["held"], 0)

    def test_nothing_to_use_ends_and_never_runs_for_ever(self):
        with exclusively(self.file), exclusively(self.root / "versions" / self.one / "docs" / "A.md"), \
                mock.patch.object(launcher, "HELD_SECONDS", 0.1):
            self.assertEqual([self.start() for _ in range(5)], [1] * 5)
        self.assertEqual(self.runs(), [])
        self.assertEqual(self.start(), 0)

    def test_the_second_try(self):
        two = self.add("3", "if runs() == 1: sys.exit(1)\n" + STOP)
        self.assertEqual(self.start(), 0)
        self.assertEqual((self.runs(), self.state()["version"], self.state()["healthy"]), ([f"{two} start"] * 2, two, True))

    def test_the_second_try_keeps_the_copy_from_before_the_first(self):
        for plan in ("database(2, 'x'); sys.exit(1)", "database(2 if runs() == 1 else 3, 'x'); sys.exit(1)"):
            with self.subTest(plan):
                self.setUp()
                three = self.add("3", plan, schema=3)
                self.assertEqual(self.start(), 0)
                self.assertEqual(self.runs(), [f"{three} start"] * 2 + [f"{self.one} start"])
                self.assertEqual(self.events(), (1, ["first"]))
                copies = [path for path in (self.data / "db-copies").glob("*-before-*.db") if three in path.name]
                self.assertEqual([self.events(path) for path in copies], [(1, ["first"])])
                self.assertEqual(self.events(self.state()["notice"]["kept_work"])[1], ["first", "x", "x"])
                self.assertEqual((self.data / "config.toml").read_text(), "")

    def test_switched_off_between_the_two_tries(self):
        three = self.add("3", "database(2, 'x'); sys.exit(1)", schema=2)
        with mock.patch.object(launcher.Launcher, "_pause", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.start()
        self.assertEqual((launcher.read_state(self.root)["attempts"], self.runs()), (1, [f"{three} start"]))
        self.assertEqual(self.start(), 0)
        self.assertEqual((self.runs(), self.events()), ([f"{three} start"] * 2 + [f"{self.one} start"], (1, ["first"])))

    def waiting(self, text="holds a file"):
        """A launcher of its own that waits for a file."""
        (self.root / "launcher").mkdir(exist_ok=True)
        place = self.root / "launcher" / "launcher.py"
        place.write_bytes(LAUNCHER.read_bytes().replace(b"TELL_AFTER = 5.0", b"TELL_AFTER = 0.1"))
        first = subprocess.Popen([sys.executable, str(place), *self.arguments, "run"], creationflags=NO_WINDOW,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(first.wait, 20)
        self.addCleanup(first.kill)
        log, end = self.root / "versions" / "launcher.log", time.monotonic() + 20
        while not (log.exists() and "Buddy is waiting" in log.read_text("utf-8")) and time.monotonic() < end:
            time.sleep(0.05)
        self.assertIn("Buddy is waiting", log.read_text("utf-8"))
        return first

    def test_go_back_works_while_it_waits(self):
        launcher.change_record(self.root, self.one, healthy_since=1.0)
        with exclusively(self.file):
            first = self.waiting()
            self.assertEqual(self.start("go-back"), 0)
            self.assertEqual(first.wait(20), 0)
        self.assertEqual(self.runs(), [f"{self.one} start"])

    def test_a_second_click_while_it_waits_starts_no_second_buddy(self):
        with exclusively(self.file):
            first = self.waiting()
            self.assertEqual([self.start(), self.start("run")], [0, 0])
            self.assertEqual(self.runs(), [f"{self.one} opens"])  # which only looks for the page
        self.assertEqual(first.wait(20), 0)
        self.assertEqual(self.runs()[1:], [f"{self.two} run"])

    def test_the_user_is_told_why(self):
        for command, shown in (("start", 1), ("run", 0)):
            with self.subTest(command):
                self.setUp()
                self.held_for(self.file, 1.5)
                boxes = []
                with mock.patch.object(launcher, "TELL_AFTER", 0.2), mock.patch.object(launcher.sys, "stderr", None), \
                        mock.patch.object(launcher, "_box", side_effect=lambda text, style: boxes.append(text) or 0):
                    self.assertEqual(launcher.main([*self.arguments, command], self.root), 0)
                self.assertEqual(len(boxes), shown)
                self.assertTrue(all("another program holds one of its files" in text for text in boxes))

    def test_the_small_window_goes_away_by_itself(self):
        user32 = ctypes.WinDLL("user32")
        user32.CreateWindowExW.restype = ctypes.c_void_p
        made = threading.Event()

        def box(text, style):
            window = ctypes.c_void_p(user32.CreateWindowExW(0, "Static", text, 0, 0, 0, 1, 1, None, None, None, None))  # never shown
            made.set()
            message = ctypes.create_string_buffer(64)
            while user32.IsWindow(window) and user32.GetMessageW(message, None, 0, 0) > 0:
                user32.DispatchMessageW(message)
        with mock.patch.object(launcher, "_box", side_effect=box):
            hint = launcher._Hint("Buddy is waiting", True)
            self.assertTrue(made.wait(10))
            hint.close()
        self.assertFalse(hint._thread.is_alive())

    def test_every_file_is_used_in_the_one_way(self):
        """What touches a file goes through ``patiently``, or a comment "Not waited for" says why not."""
        text = LAUNCHER.read_text("utf-8")
        lines, tree = text.splitlines(), ast.parse(text)
        touching = {"open", "replace", "rename", "unlink", "mkdir", "rmdir", "remove", "stat", "lstat", "exists", "is_file", "is_dir", "touch",
                    "read_text", "read_bytes", "write_text", "write_bytes", "glob", "rglob", "iterdir", "walk", "scandir", "rmtree",
                    "copyfile", "copy", "move", "disk_usage", "connect", "_connect", "_to_the_disk"}
        waited, parents = {"_connect", "_to_the_disk"}, {}  # these two are only called by what is waited for
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                parents[child] = node
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "patiently":
                waited |= {item if isinstance(item, ast.Lambda) else getattr(item, "id", "") for item in node.args[1:]}
                waited |= {getattr(inner.func, "id", "") for item in node.args[1:] for inner in ast.walk(item) if isinstance(inner, ast.Call)}
        found = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            owner = getattr(getattr(node.func, "value", None), "id", "")
            name = getattr(node.func, "attr", None) or getattr(node.func, "id", "")
            words = isinstance(node.func, ast.Attribute) and name == "replace" and owner != "os"  # of a text
            if name not in touching or words or name in ("exists", "move") and isinstance(node.func, ast.Name):
                continue
            above, covered = node, False
            while above in parents and not covered:
                above = parents[above]
                covered = above in waited or getattr(above, "name", None) in waited
            if not covered and "Not waited for" not in "".join(lines[max(0, node.lineno - 5):node.lineno]):
                found.append(f"{node.lineno}: {lines[node.lineno - 1].strip()}")
        self.assertEqual(found, [])

    def test_settings_that_stay_held(self):
        with exclusively(self.data / "config.toml"), mock.patch.object(launcher, "HELD_SECONDS", 0.1):
            self.assertEqual(self.start(), 1)
        self.assertEqual((self.runs(), self.state()["bad"], self.state()["held"]), ([], {}, 0))
        self.assertEqual(self.start(), 0)
        self.assertEqual(self.runs(), [f"{self.two} start"])


class HealthReportTests(LauncherCase):
    def test_a_report_that_cannot_be_saved_does_not_end_buddy(self):
        one = self.add("1", "healthy(3); sys.exit(75 if runs() == 1 else 76)", good=True)
        two = self.add("2", "healthy(3); note('still alive'); sys.exit(76)")
        real, calls = launcher.Launcher._mark_healthy, []

        def held(self, version):
            calls.append(version)
            if len(calls) < 2:
                raise launcher.PcProblem("held")
            real(self, version)
        with mock.patch.object(launcher.Launcher, "_mark_healthy", held):
            self.assertEqual(self.start(), 0)
        self.assertEqual(self.runs(), [f"{two} start", "still alive"])
        self.assertTrue(self.state()["healthy"])
        self.assertEqual(self.state()["previous"]["version"], one)


class GoBackTests(LauncherCase):
    WAIT = "\nwhile not os.path.exists(os.environ['BUDDY_LAUNCHER_STATUS'] + '.stop'): time.sleep(0.05)\n"

    def go_back(self, **options):
        return self.start("go-back", **options)

    def test_step_by_step_and_never_forward(self):
        one, two, three = [self.add(name, STOP, good=True) for name in "123"]
        for version in (one, two, three):
            launcher.change_record(self.root, version, healthy_since=1.0)
        self.assertEqual(self.go_back(), 0)
        self.assertEqual(self.go_back(), 0)
        self.assertEqual(self.runs(), [f"{two} start", f"{one} start"])
        before = (self.root / "current.json").read_bytes()
        self.assertEqual(self.go_back(), 3)
        self.assertIn("no earlier version", self.said[-1])
        self.assertEqual(((self.root / "current.json").read_bytes(), len(self.runs())), (before, 2))
        self.assertIsNone(self.state()["previous"])

    def test_only_a_version_that_worked(self):
        one = self.add("1", STOP, good=True)
        launcher.change_record(self.root, one, healthy_since=1.0)
        self.add("2", STOP)  # never started
        three = self.add("3", STOP, good=True)
        self.assertEqual(self.go_back(), 0)
        self.assertEqual(self.runs(), [f"{one} start"])
        self.assertTrue(launcher.read_record(self.root, three)["taken_back"])

    def running(self, plan):
        one = self.add("1", STOP, good=True)
        launcher.change_record(self.root, one, healthy_since=1.0)
        two = self.add("2", plan, good=True)
        place = self.root / "launcher" / "launcher.py"
        place.parent.mkdir()
        place.write_bytes(LAUNCHER.read_bytes())
        first = subprocess.Popen([sys.executable, str(place), *self.arguments, "run"], creationflags=NO_WINDOW,
                                 env={**os.environ, "BUDDY_NO_WINDOW": "1"}, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        self.addCleanup(first.wait, 20)
        self.addCleanup(first.kill)
        end = time.monotonic() + 30
        while not self.runs() and time.monotonic() < end:
            time.sleep(0.05)
        return one, two, first

    def test_it_closes_a_running_buddy(self):
        one, two, first = self.running("healthy(0)" + self.WAIT + "note('closed cleanly'); sys.exit(76)")
        self.assertEqual(self.go_back(), 0)
        self.assertEqual(first.wait(20), 0)
        self.assertEqual(self.runs(), [f"{two} run", "closed cleanly", f"{one} start"])
        self.assertEqual(self.state()["bad"], {})
        self.assertFalse((self.root / "versions" / "stop.request").exists())

    def test_it_ends_a_buddy_that_does_not_listen(self):
        one, two, first = self.running("healthy(120)")
        # The first launcher is a program of its own with the usual 20 seconds.
        self.assertEqual(self.go_back(), 0)
        self.assertEqual(first.wait(20), 0)
        self.assertEqual(self.runs(), [f"{two} run", f"{one} start"])

    def test_with_an_update_waiting_it_goes_back_from_the_running_version(self):
        one, two, three = [self.add(name, STOP, good=True) for name in "123"]
        for version in (one, two):
            launcher.change_record(self.root, version, healthy_since=1.0)
        launcher.select(self.root, two)
        self.change(healthy=True, healthy_since=1.0)
        launcher.select(self.root, three)  # approved while 2 runs, and not started yet
        self.assertEqual(self.go_back(), 0)
        self.assertEqual((self.runs(), self.state()["version"]), ([f"{one} start"], one))
        self.assertTrue(launcher.read_record(self.root, three)["taken_back"])
        self.assertTrue(launcher.read_record(self.root, two)["taken_back"])

    def test_a_leftover_request_stops_nobody_else(self):
        one = self.add("1", "healthy(2.5); note('asked') if os.path.exists(os.environ['BUDDY_LAUNCHER_STATUS'] + '.stop') "
                            "else None; sys.exit(76)", good=True)
        request = self.root / "versions" / "stop.request"
        request.write_text(json.dumps({"launcher": "another"}))
        holder = threading.Thread(target=DamageTests.hold_for, args=(request, 2.0))
        holder.start()
        time.sleep(0.1)
        self.assertEqual(self.start(), 0)
        holder.join()
        self.assertEqual(self.runs(), [f"{one} start"])
        self.assertNotIn("ended", " ".join(self.said))

    SYSTEM, NOBODY = "S-1-5-18", "S-1-5-21-1-2-3-9999"  # an account of every PC, and one that does not exist

    def used_by(self, sid):
        note = self.root / "versions" / "launcher.json"
        note.write_text(json.dumps({"id": "x", "pid": 1, "sid": sid, "data": str(self.data)}))

    def test_another_windows_account_uses_this_buddy(self):
        one, two = self.add("1", STOP, good=True), self.add("2", STOP, good=True)
        launcher.change_record(self.root, one, healthy_since=1.0)
        self.assertEqual(self.start(), 0)
        note = json.loads((self.root / "versions" / "launcher.json").read_text())
        self.assertEqual((note["sid"], note["data"]), (launcher.own_sid(), str(self.data)))
        self.assertRegex(note["sid"], r"^S-1-5-")

        self.used_by(self.SYSTEM)
        before = (self.root / "current.json").read_bytes()
        with launcher.file_lock(self.root / "versions" / "launcher.lock"):
            self.assertEqual(self.go_back(), 1)
        self.assertIn("runs under", self.said[-1])
        self.assertIn(launcher.account_name(self.SYSTEM), self.said[-1])
        self.assertRegex(self.said[-1], r'runas /user:.+ "\\".+\\" \\".+launcher\.py\\" go-back"')
        self.assertIn("runas", (self.root / "versions" / "launcher.log").read_text(encoding="utf-8"))
        self.assertEqual(((self.root / "current.json").read_bytes(), self.runs()), (before, [f"{two} start"]))
        with exclusively(self.root / "versions" / "launcher.json"), mock.patch.object(launcher, "SHORT_SECONDS", 0.2):
            self.assertEqual(self.go_back(), 1)  # a file that this account may not read is somebody else's
        self.assertIn("last ran under another Windows account", self.said[-1])

        self.used_by(self.NOBODY)  # that account was deleted on purpose
        self.assertEqual(self.go_back(), 0)
        self.assertEqual(self.runs()[-1], f"{one} start")

    def test_the_old_note_of_another_account(self):
        """Nothing runs. Whether that is certain decides if the way back is allowed."""
        one, two = self.add("1", STOP, good=True), self.add("2", STOP, good=True)
        launcher.change_record(self.root, one, healthy_since=1.0)
        self.used_by(self.SYSTEM)  # an old note does not say that Buddy ended together with its launcher
        with launcher.file_lock(self.data / "buddy.lock"):
            self.assertEqual(self.go_back(), 1)
        self.assertIn("last ran under", self.said[-1])
        self.assertIn("runas", self.said[-1])
        self.assertEqual((self.state()["version"], self.runs()), (two, []))

        asked = []
        note = self.root / "versions" / "launcher.json"
        note.write_text(json.dumps({**json.loads(note.read_text()), "tied": True}))
        with mock.patch.object(launcher, "_box", side_effect=lambda text, style: asked.append(text) or 6):
            self.assertEqual(self.go_back(), 0)
        self.assertIn(f"last ran under the Windows account {launcher.account_name(self.SYSTEM)}", asked[0])
        self.assertIn("your own account", asked[0])
        self.assertEqual(self.runs(), [f"{one} start"])
        self.assertTrue(json.loads(note.read_text())["tied"])

    def test_start_while_another_account_runs_it(self):
        one = self.add("1", STOP, good=True)
        self.used_by(self.SYSTEM)
        with launcher.file_lock(self.root / "versions" / "launcher.lock"):
            for command, words in (("start", "in a browser"), ("run", "runs under"),
                                   ("start --reset-password", "start --reset-password")):
                self.assertEqual(self.start(command), 1)
                self.assertIn(words, self.said[-1])
        self.assertEqual(self.runs(), [])
        self.assertEqual(self.start(), 0)  # nobody runs it now, so the account may change
        self.assertEqual(self.runs(), [f"{one} start"])

    def test_the_question(self):
        one, two = self.add("1", STOP, good=True), self.add("2", STOP, good=True)
        launcher.change_record(self.root, one, healthy_since=1.0)
        asked = []
        with mock.patch.object(launcher, "_box", side_effect=lambda text, style: asked.append(text) or 7):
            self.assertEqual(self.go_back(), 0)
        self.assertIn(one, asked[0])
        self.assertEqual((self.runs(), self.state()["version"]), ([], two))

    def test_without_a_console_every_outcome_is_shown(self):
        self.add("1", STOP, good=True)
        shown = []
        with mock.patch.object(launcher, "_box", side_effect=lambda text, style: shown.append(text) or 6), \
                mock.patch.object(launcher.sys, "stderr", None):
            self.assertEqual(launcher.main([*self.arguments, "go-back"], self.root), 3)
        self.assertIn("no earlier version", shown[0])


class TogetherTests(LauncherCase):
    def test_two_launchers(self):
        one = self.add("1", "healthy(0)\nwhile not os.path.exists(os.path.join(DATA, 'go')): time.sleep(0.05)\n"
                            "sys.exit(76)", good=True)
        codes = []
        running = launcher.Launcher(self.root, [*self.arguments, "run"])
        first = threading.Thread(target=lambda: codes.append(running.run()))
        first.start()
        self.addCleanup(first.join, 20)
        self.addCleanup((self.data / "go").write_text, "")
        end = time.monotonic() + 15
        while not self.runs() and time.monotonic() < end:
            time.sleep(0.02)
        self.assertEqual(self.start(), 0)
        self.assertEqual(self.start("run"), 0)
        with self.assertRaisesRegex(launcher.Fault, "running"):
            launcher.install(self.root, self.staged(STOP), "9")
        (self.data / "go").write_text("")
        first.join(15)
        self.assertEqual(codes, [0])
        self.assertEqual(self.runs(), [f"{one} run", f"{one} opens"])

    def test_buddy_ends_with_its_launcher(self):
        """The launcher is killed. Its version must not go on, but the version's own programs are Buddy's business."""
        self.add("1", """
import subprocess
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(8)"], creationflags=0x08000000)
with open(os.path.join(DATA, "pids.tmp"), "w") as file:
    json.dump([os.getpid(), child.pid], file)
os.replace(os.path.join(DATA, "pids.tmp"), os.path.join(DATA, "pids"))
healthy(60)""", good=True)
        (self.root / "launcher").mkdir()
        place = self.root / "launcher" / "launcher.py"
        place.write_bytes(LAUNCHER.read_bytes())
        parent = subprocess.Popen([sys.executable, str(place), *self.arguments, "run"], creationflags=NO_WINDOW,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(parent.wait, 20)
        self.addCleanup(parent.kill)
        end = time.monotonic() + 20
        while not (self.data / "pids").exists() and time.monotonic() < end:
            time.sleep(0.05)
        version, program = json.loads((self.data / "pids").read_text())
        self.assertTrue(launcher.is_locked(self.data / "buddy.lock"))
        parent.kill()
        while launcher.is_locked(self.data / "buddy.lock") and time.monotonic() < end:
            time.sleep(0.05)
        self.assertFalse(self.lives(version))
        self.assertTrue(self.lives(program))
        while self.lives(program) and time.monotonic() < end:
            time.sleep(0.2)

    def test_a_launcher_killed_just_after_the_creation_leaves_no_version(self):
        self.add("1", "healthy(60)", good=True)
        parent = subprocess.Popen([sys.executable, "-c", STALLED, str(LAUNCHER), str(self.root), str(self.data / "pids"),
                                   *self.arguments, "run"], creationflags=NO_WINDOW, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL)
        self.addCleanup(parent.wait, 20)
        self.addCleanup(parent.kill)
        end = time.monotonic() + 20
        while not (self.data / "pids").exists() and time.monotonic() < end:
            time.sleep(0.02)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        version = ctypes.c_void_p(kernel32.OpenProcess(0x100001, False, int((self.data / "pids").read_text())))
        self.assertTrue(version.value)
        self.addCleanup(kernel32.CloseHandle, version)
        self.addCleanup(kernel32.WaitForSingleObject, version, 5000)
        self.addCleanup(kernel32.TerminateProcess, version, 1)
        self.assertEqual(kernel32.WaitForSingleObject(version, 0), 0x102)
        parent.kill()
        self.assertEqual(kernel32.WaitForSingleObject(version, 5000), 0, "the version goes on without its launcher")

    TALKS = "print('Buddy runs.', flush=True); assert not sys.stdin or sys.stdin.read() == ''; " + STOP

    def test_a_version_can_print_without_a_console(self):
        """As from the shortcut. A closed output once ended Buddy with code 120 at its first line."""
        one = self.add("1", self.TALKS)
        with mock.patch.object(launcher._kernel32, "GetStdHandle", mock.Mock(return_value=None)):
            self.assertEqual(self.start("run"), 0, self.said)
            with mock.patch.object(launcher._kernel32, "UpdateProcThreadAttribute", mock.Mock(return_value=0)):
                self.assertEqual(self.start("run"), 0, self.said)
        self.assertEqual(self.runs(), [f"{one} run"] * 2)
        self.assertTrue(self.state()["healthy"])

    def test_the_way_the_shortcut_starts_it(self):
        """With the real pythonw.exe and no console."""
        python = Path(getattr(sys, "_base_executable", sys.executable)).with_name("pythonw.exe")
        self.assertTrue(python.is_file())
        one = self.add("1", self.TALKS)
        (self.root / "launcher").mkdir()
        place = self.root / "launcher" / "launcher.py"
        place.write_bytes(LAUNCHER.read_bytes())
        ended = subprocess.run([str(python), str(place), *self.arguments, "start"], creationflags=subprocess.DETACHED_PROCESS,
                               env={**os.environ, "BUDDY_NO_WINDOW": "1"}, timeout=60)
        said = (self.root / "versions" / "launcher.log").read_text("utf-8")
        self.assertEqual((ended.returncode, self.runs()), (0, [f"{one} start"]), said)
        self.assertTrue(self.state()["healthy"], said)

    def test_without_the_job_attribute_the_version_is_assigned(self):
        one = self.add("1", "print('a word', file=sys.stderr); " + STOP, good=True)
        assign = mock.Mock(side_effect=launcher._kernel32.AssignProcessToJobObject)
        with mock.patch.object(launcher._kernel32, "UpdateProcThreadAttribute", mock.Mock(return_value=0)), \
                mock.patch.object(launcher._kernel32, "AssignProcessToJobObject", assign):
            self.assertEqual(self.start("run"), 0)
        self.assertEqual(assign.call_count, 1)
        self.assertEqual(self.runs(), [f"{one} run"])
        self.assertTrue(json.loads((self.root / "versions" / "launcher.json").read_text())["tied"])

    @staticmethod
    def lives(pid):
        import ctypes
        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.OpenProcess.restype = ctypes.c_void_p
        handle = kernel32.OpenProcess(0x00100000, False, pid)
        if not handle:
            return False
        try:
            return kernel32.WaitForSingleObject(ctypes.c_void_p(handle), 0) == 0x102
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(handle))

    def test_reset_password_is_asked_once(self):
        one = self.add("1", "healthy(window=True); sys.exit(75 if runs() == 1 else 76)", good=True)
        self.assertEqual(self.start("start --reset-password"), 0)
        self.assertEqual(self.runs(), [f"{one} --reset-password", f"{one} run"])

    def test_buddy_runs_without_its_launcher(self):
        one = self.add("1", STOP, good=True)
        with launcher.file_lock(self.data / "buddy.lock") as free:
            self.assertTrue(free)
            self.assertEqual(self.start(), 0)
        self.assertEqual(self.runs(), [f"{one} opens"])

    def test_other_commands_are_passed_on(self):
        one = self.add("1", "sys.exit(5)", good=True)
        two = self.add("2", "sys.exit(6)")
        self.assertEqual(self.start("probe"), 5)  # version 2 is on trial, and must not touch the data yet
        self.change(healthy=True)
        self.assertEqual(self.start("probe"), 6)
        self.assertEqual(self.runs(), [f"{one} probe", f"{two} probe"])

    def test_a_version_that_was_left_is_no_place_to_return_to(self):
        one, two = [self.add(name, STOP, good=True) for name in "12"]
        launcher.select(self.root, one)
        self.assertEqual(self.state()["previous"]["version"], two)  # it still runs until the restart
        self.assertEqual(self.start(), 0)
        self.assertIsNone(self.state()["previous"])

    def test_taking_back_a_waiting_version(self):
        one, two, three = [self.add(name, STOP, good=True) for name in "123"]
        launcher.select(self.root, one)
        launcher.select(self.root, three)
        state = self.state()
        self.assertEqual((state["version"], state["healthy"], state["previous"]["version"]), (three, True, two))


class InstallTests(LauncherCase):
    def command(self, *arguments):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = launcher.main(["install", "--root", str(self.root), *map(str, arguments)])
        return code, json.loads(out.getvalue().splitlines()[-1])

    def test_install(self):
        staged = self.staged(STOP)
        code, answer = self.command("--staged", staged, "--version", "0.1.0")
        self.assertEqual((code, answer["ok"], answer["already_there"], answer["self_made"]), (0, True, False, []))
        self.assertEqual(launcher.read_record(self.root, answer["id"])["source"], "package")
        self.assertTrue(staged.exists())
        code, again = self.command("--staged", staged, "--version", "0.1.0")
        self.assertEqual((again["id"], again["already_there"]), (answer["id"], True))
        self.assertEqual(self.start(), 0)

    def test_refusals(self):
        def put(name):
            def spoil(folder):
                (folder / name).parent.mkdir(exist_ok=True)
                (folder / name).write_text("")
            return spoil

        for spoil, version in ((put("scripts/a"), "1"), (put("README"), "1"), (put("docs/a b"), "1"), (put("docs/a"), "../1")):
            staged = self.staged(STOP)
            spoil(staged)
            code, answer = self.command("--staged", staged, "--version", version)
            self.assertEqual((code, answer["ok"]), (1, False), answer)
        self.assertEqual(self.command("--version", "1")[0], 1)
        self.assertIsNone(self.state())

    def test_same_hash_as_buddy_itself_computes(self):
        from buddy.selfedit import hash_files
        folder = self.staged(STOP)
        files = {path.relative_to(folder).as_posix(): path.read_bytes() for path in folder.rglob("*") if path.is_file()}
        self.assertEqual(launcher.hash_version(folder), hash_files(files))


class PowerCutTests(LauncherCase):
    """The helper process ends without any clean-up just before its Nth file operation, for every N."""

    def runTest(self):
        pass

    HELD = 0.6
    maxDiff = None
    EVERY = 1 if os.environ.get("BUDDY_EVERY_STEP") else 5  # all of them take a quarter of an hour

    def every_hold(self, prepare, arguments, check):
        """The same, but nothing ends: another program holds the file of the Nth step for a while, and all must end well."""
        self.every_cut(prepare, arguments, check, "hold")

    def every_cut(self, prepare, arguments, check, what="crash"):
        """Each number gets its own folder. Stops when a run gets through without a cut."""
        def one(number):
            case = type(self)("runTest")
            case.setUp()
            try:
                prepare(case)
                done = subprocess.run(
                    [sys.executable, str(Path(__file__).resolve()), what, str(number * (self.EVERY if what == "hold" else 1)), str(case.root),
                     *map(str, arguments(case))], env={**os.environ, "BUDDY_NO_WINDOW": "1"}, capture_output=True,
                    text=True, timeout=90, creationflags=NO_WINDOW, cwd=case.top)
                seen = re.findall(r"HELD (.*)", done.stdout)
                if done.returncode not in ((0, 99) if what == "crash" else (0,)):
                    return f"{what} {number}: {seen} ended with {done.returncode}\n{done.stderr}"
                check(case)
                return done.returncode if what == "crash" else 99 if seen else 0
            except Exception as error:
                return f"cut {number}: {type(error).__name__}: {error} {getattr(case, 'said', '')}"
            finally:
                case.doCleanups()

        first, results = 1, []
        with ThreadPoolExecutor(8) as pool:
            while 0 not in results:
                self.assertLess(first, 500)
                results = list(pool.map(one, range(first, first + 16)))
                self.assertEqual("\n".join(str(item) for item in results if item not in (0, 99)), "")
                first += 16
        self.assertGreater(first, 17 if what == "crash" else 1)

    def settle(self):
        """Start normally, once no stand-in from before the cut holds the data any more."""
        end = time.monotonic() + 30
        while launcher.is_locked(self.data / "buddy.lock") and time.monotonic() < end:
            time.sleep(0.05)
        return self.start(health_seconds=60.0)

    def test_while_going_back_with_a_changed_database(self):
        def prepare(case):
            case.make_database()
            case.one = case.add("1", STOP, good=True)
            case.two = case.add("2", "database(schema=2); sys.exit(1)", schema=2)

        def check(case):
            assert case.settle() == 0
            state, runs = case.state(), case.runs()
            assert state["version"] == case.one and state["healthy"], state
            assert runs[-1] == f"{case.one} start", runs
            assert runs.count(f"{case.two} start") <= 3, runs
            assert case.events() == (1, ["first"]), case.events()

        self.every_cut(prepare, lambda case: (*case.arguments, "start"), check)

    def test_while_restoring_after_real_work(self):
        def prepare(case):
            case.make_database()
            case.one = case.add("1", STOP, good=True)
            case.add("2", "database(2, 'second'); healthy(0.3); sys.exit(76)", schema=2)
            assert case.start(health_seconds=60.0) == 0
            assert case.start("rollback") == 0

        def check(case):
            assert case.settle() == 0
            assert case.events() == (1, ["first"]), case.events()
            restored = case.state()["restored"]
            assert restored["work_lost"], restored
            assert case.events(restored["kept"]) == (2, ["first", "second"])

        self.every_cut(prepare, lambda case: (*case.arguments, "start"), check)

    def test_a_file_held_at_each_step_of_a_first_start(self):
        def prepare(case):
            case.make_database()
            case.one, case.two = case.add("1", STOP, good=True), case.add("2", "database(2, 'new')\n" + STOP, schema=2)

        def check(case):
            state = case.state()
            assert (state["version"], state["healthy"], state["bad"], state["held"]) == (case.two, True, {}, 0), state
            assert case.runs() == [f"{case.two} start"], case.runs()
            assert case.events() == (2, ["first", "new"]), case.events()
            copy, = (case.data / "db-copies").glob("*-before-*.db")
            assert case.events(copy) == (1, ["first"])

        self.every_hold(prepare, lambda case: (*case.arguments, "start"), check)

    def test_a_file_held_at_each_step_of_the_way_back(self):
        """Three versions, so that a wrong guess would show: the one in the middle is right, with its own database."""
        def prepare(case):
            case.make_database()
            case.one = case.add("1", STOP, good=True)
            case.two = case.add("2", "database(2, 'second' if runs() == 1 else None)\n" + STOP, schema=2)
            assert case.start() == 0
            case.three = case.add("3", "database(3, 'third'); sys.exit(1)", schema=3)

        def check(case):
            state = case.state()
            assert (state["version"], state["healthy"], state.get("restoring")) == (case.two, True, None), state
            assert case.runs() == [f"{case.two} start", *[f"{case.three} start"] * 2, f"{case.two} start"], case.runs()
            assert case.events() == (2, ["first", "second"]), case.events()
            assert case.events(state["restored"]["kept"]) == (3, ["first", "second", "third", "third"])

        self.every_hold(prepare, lambda case: (*case.arguments, "start"), check)

    def test_a_file_held_at_each_step_of_go_back(self):
        def prepare(case):
            case.make_database()
            case.one = case.add("1", STOP, good=True)
            case.two = case.add("2", "database(2, 'second' if runs() == 1 else None)\n" + STOP, schema=2)
            assert case.start() == 0
            case.three = case.add("3", "database(3, 'third')\n" + STOP, schema=3)
            assert case.start() == 0

        def check(case):
            state = case.state()
            assert (state["version"], state["healthy"]) == (case.two, True), state
            assert launcher.read_record(case.root, case.three)["taken_back"]
            assert case.runs()[2:] == [f"{case.two} start"], case.runs()
            assert case.events() == (2, ["first", "second"]), case.events()

        self.every_hold(prepare, lambda case: (*case.arguments, "go-back"), check)

    def test_a_file_held_at_each_step_of_installing(self):
        def prepare(case):
            case.one, case.new = case.add("1", STOP, good=True), case.staged("# 2\n" + STOP)

        def check(case):
            state = case.state()
            assert state["version"].startswith("2-") and state["previous"]["version"] == case.one, state
            assert launcher.problem_with(case.root, state["version"], state["sha256"]) is None
            assert not list((case.root / "versions").glob(".*")), list((case.root / "versions").glob(".*"))

        self.every_hold(prepare, lambda case: ("install", "--staged", case.new, "--version", "2"), check)

    def test_while_installing(self):
        def prepare(case):
            case.add("1", STOP, good=True)
            case.new = case.staged("# new\n" + STOP)

        def check(case):
            assert case.settle() == 0
            answer = launcher.install(case.root, case.new, "2")
            assert case.start(health_seconds=60.0) == 0
            assert case.runs()[-1] == f"{answer['id']} start", case.runs()
            assert not list((case.root / "versions").glob(".building*"))

        self.every_cut(prepare, lambda case: ("install", "--staged", case.new, "--version", "2"), check)


def crash_helper(number, root, arguments):
    """Count operations that change files, start programs or open databases, and die before the chosen one."""
    seen = 0
    watched = {"os.rename", "os.remove", "os.mkdir", "os.rmdir", "subprocess.Popen", "sqlite3.connect", "shutil.copyfile"}

    def hook(event, details):
        nonlocal seen
        writes = event == "open" and isinstance(details[1], str) and set("wxa+") & set(details[1])
        if event in watched or writes:
            seen += 1
            if seen == number:
                os._exit(99)

    module = load_launcher()

    class Quick(module.Launcher):
        def __init__(self, *given):
            super().__init__(*given)
            self.crash_pauses, self.trial_pause = (0.0,), 0.0

    module.Launcher = Quick
    sys.addaudithook(hook)
    os._exit(module.main(arguments, root))


def hold_helper(number, root, arguments):
    """Count the steps that go through ``patiently``, and hold the file of the chosen one while the launcher tries."""
    module, seen, real = load_launcher(), 0, None
    real, seconds = module.patiently, float(os.environ.get("HOLD_SECONDS", PowerCutTests.HELD))

    def hold(path):
        with exclusively(path):
            ready.set()
            time.sleep(seconds)

    def patiently(path, work):
        nonlocal seen
        seen += 1
        if seen != number:
            return real(path, work)
        print(f"HELD {path}", flush=True)
        if os.path.isfile(path):
            threading.Thread(target=hold, args=(path,)).start()
            ready.wait(5)
            return real(path, work)
        end = time.monotonic() + seconds  # a folder, or a file that is not there yet: Windows says the same

        def refused():
            if time.monotonic() < end:
                raise PermissionError(13, "held for the test", str(path))
            return work()
        return real(path, refused)

    class Quick(module.Launcher):
        def __init__(self, *given):
            super().__init__(*given)
            self.crash_pauses, self.trial_pause = (0.0,), 0.0

    ready = threading.Event()
    module.Launcher, module.patiently = Quick, patiently
    sys.exit(module.main(arguments, root))


if __name__ == "__main__":
    if sys.argv[1:2] == ["hold"]:
        hold_helper(int(sys.argv[2]), Path(sys.argv[3]), sys.argv[4:])
    elif sys.argv[1:2] == ["crash"]:
        crash_helper(int(sys.argv[2]), Path(sys.argv[3]), sys.argv[4:])
    else:
        unittest.main()
