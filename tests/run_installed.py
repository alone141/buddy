"""Runs test modules the way an installed Buddy runs them: with the package's own pythonw.exe, without a console.

    py -3.13 tests\\run_installed.py test_store test_loop     these modules
    py -3.13 tests\\run_installed.py                          every module but those with a real browser
    py -3.13 tests\\run_installed.py test_browser             slow; uses an installed Google Chrome if there is one
    py -3.13 tests\\run_installed.py --chromium test_browser  the same with the package's own Chromium

Modules whose name begins with test_browser start a real browser, one after the other. They run only when they are named.

The package's Python and packages come from dist\\downloads, Buddy from the present source. Both go into a temporary
folder that is deleted at the end. Nothing is built, downloaded or installed. The program ends with 0 when every test
passed and no window appeared. Windows of other programs are only named when they are consoles or message boxes.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import zipfile
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PARTS = ("buddy", "tests", "docs")
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"  # what tests/test_browser.py and buddy/selfedit.py look for


def starts_browser(module: str) -> bool:
    """selfedit.py goes by the same names."""
    return module.startswith("tests.test_browser")


# --- inside: runs under the package's pythonw.exe -----------------------------


def inside(top: Path) -> None:
    """Runs the chosen modules through Buddy's own test runner and leaves the result in a file."""
    (top / "pid").write_text(str(os.getpid()))
    plan, version = json.loads((top / "plan.json").read_text("utf-8")), top / "versions" / "source"
    report: dict[str, object] = {"runs": [], "error": None}
    stop = threading.Event()

    def watch_for_stop() -> None:
        while not (top / "stop").exists():
            time.sleep(0.3)
        stop.set()

    threading.Thread(target=watch_for_stop, daemon=True).start()
    try:
        if sys.stdout is not None:
            raise RuntimeError("This Python has an output, so it does not run like the installed one.")
        sys.path.insert(0, str(version))
        from buddy import selfedit
        from buddy.config import Config
        from buddy.processes import ProcessManager, no_error_boxes

        no_error_boxes()
        files = {path.relative_to(version).as_posix(): path.read_bytes() for path in version.rglob("*") if path.is_file()}
        data = top / "data"
        processes, end = ProcessManager(Config(path=data / "config.toml", data_dir=data)), time.monotonic() + plan["seconds"]
        # Those with a browser come last, each alone, as in a real self-test: never two test browsers at once.
        with_browser = [name for name in plan["modules"] if starts_browser(name)]
        for part in ([name for name in plan["modules"] if name not in with_browser], *([name] for name in with_browser)):
            for run in selfedit._run_suite(files, processes, end, stop, None, part) if part else []:
                report["runs"].append({"module": run.module, "passed": len(run.good), "failed": run.bad, "skipped": run.skipped,
                                       "whole": run.groups, "problem": run.problem, "output": run.output[-6000:]})
    except BaseException:
        report["error"] = traceback.format_exc()
    part = top / "result.part"
    part.write_text(json.dumps(report), "utf-8")
    part.replace(top / "result.json")


# --- a window is a failure ----------------------------------------------------


class _Entry(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("_usage", wintypes.DWORD), ("pid", wintypes.DWORD), ("_heap", ctypes.c_size_t),
                ("_module", wintypes.DWORD), ("_threads", wintypes.DWORD), ("parent", wintypes.DWORD),
                ("_priority", wintypes.LONG), ("_flags", wintypes.DWORD), ("name", wintypes.WCHAR * 260)]


class WindowWatch(threading.Thread):
    """Notes each visible window of a program that started from ``top`` or that such a program started, and each new
    console or message box of any program: Windows shows some boxes on behalf of another one."""

    def __init__(self, top: Path) -> None:
        super().__init__(name="windows", daemon=True)
        self._top = str(top).lower()
        self._user, self._kernel = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
        self._kernel.OpenProcess.restype = self._kernel.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        self._kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        self._kernel.Process32FirstW.argtypes = self._kernel.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self._kernel.QueryFullProcessImageNameW.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.c_wchar_p, ctypes.c_void_p]
        self._kernel.GetProcessTimes.argtypes = [ctypes.c_void_p] * 5
        self._ours: dict[int, int] = {}  # process id and when it was born, because Windows uses the ids again
        self._others: set[int] = set()
        self._handled: set[int] = set()
        self._done = threading.Event()
        self.ours: set[str] = set()
        self.foreign: set[str] = set()
        self.browsers: set[str] = set()  # the chrome.exe files that ran for the tests
        self._look(first=True)

    def run(self) -> None:
        while not self._done.wait(0.02):
            self._look()

    def finish(self) -> None:
        self._done.set()
        self.join()

    def _look(self, first: bool = False) -> None:
        names = self._programs()
        found = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def each(window: int, _: int) -> bool:
            if window not in self._handled and self._user.IsWindowVisible(wintypes.HWND(window)):
                found.append(window)
            return True

        self._user.EnumWindows(each, 0)
        for window in found:
            kind, title, pid = ctypes.create_unicode_buffer(256), ctypes.create_unicode_buffer(256), wintypes.DWORD()
            self._user.GetClassNameW(wintypes.HWND(window), kind, 256)
            self._user.GetWindowThreadProcessId(wintypes.HWND(window), ctypes.byref(pid))
            self._handled.add(window)
            if first:
                continue
            program = names.get(pid.value, "a program that started or ended just then")
            if pid.value in self._ours:
                self._user.GetWindowTextW(wintypes.HWND(window), title, 256)
                self.ours.add(f"{program}: {kind.value} {title.value!r}")
            elif kind.value in ("ConsoleWindowClass", "#32770"):
                self.foreign.add(f"{program}: {kind.value}")  # without its title, which is not our business

    def _programs(self) -> dict[int, str]:
        shot, entry, rows = self._kernel.CreateToolhelp32Snapshot(2, 0), _Entry(), []
        entry.size = ctypes.sizeof(entry)
        more = self._kernel.Process32FirstW(shot, ctypes.byref(entry))
        while more:
            rows.append((entry.pid, entry.parent, entry.name))
            more = self._kernel.Process32NextW(shot, ctypes.byref(entry))
        self._kernel.CloseHandle(shot)
        alive = {pid for pid, _, _ in rows}
        self._others &= alive
        self._ours = {pid: born for pid, born in self._ours.items() if pid in alive}
        for _ in range(3):  # a parent can stand behind its child in the list
            for pid, parent, _ in rows:
                if pid in self._ours or pid in self._others:
                    continue
                path, born = self._about(pid)
                if path.lower().startswith(self._top) or born and born >= self._ours.get(parent, born + 1):
                    self._ours[pid] = born
                    if path.lower().endswith("\\chrome.exe"):
                        self.browsers.add(path)
        self._others |= {pid for pid in alive if pid not in self._ours}
        return {pid: name for pid, _, name in rows}

    def _about(self, pid: int) -> tuple[str, int]:
        handle = self._kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return "", 0
        path, size = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
        born, *rest = (wintypes.FILETIME() for _ in range(4))
        self._kernel.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size))
        self._kernel.GetProcessTimes(handle, ctypes.byref(born), *map(ctypes.byref, rest))
        self._kernel.CloseHandle(handle)
        return path.value, born.dwHighDateTime << 32 | born.dwLowDateTime


# --- outside: prepares, starts, waits and reports -----------------------------


def unpack(archive: Path, target: Path, wheel: bool = False) -> None:
    with zipfile.ZipFile(archive) as packed:
        for item in packed.infolist():
            if wheel and re.match(r"[^/]+\.data/", item.filename):
                code = re.fullmatch(r"[^/]+\.data/(?:purelib|platlib)/(.+)", item.filename)
                if code is None:
                    continue
                item.filename = code[1]
            packed.extract(item, target)


def one(downloads: Path, pattern: str) -> Path:
    found = [path for path in downloads.iterdir() if re.fullmatch(pattern, path.name, re.IGNORECASE)]
    if len(found) != 1:
        raise SystemExit(f"{downloads} must contain exactly one file like {pattern}. Found: {len(found)}.")
    return found[0]


def prepare(top: Path, source: Path, downloads: Path, browser: bool) -> Path:
    """Lay the parts out like an installation. Returns its pythonw.exe."""
    python = top / "python"
    unpack(one(downloads, r"python-3\.13\.\d+-embed-amd64\.zip"), python)
    (python / "python313._pth").write_text("python313.zip\n.\nlib\n", "utf-8")
    text = (source / "requirements.txt").read_text("utf-8")
    for name, version in re.findall(r"(?m)^([\w.-]+)==([\w.]+)", text):
        unpack(one(downloads, rf"{re.escape(name)}-{re.escape(version)}-.+\.whl"), python / "lib", wheel=True)
    if browser:
        unpack(one(downloads, r"chrome-win64.*\.zip"), top / "chromium")
    for part in PARTS:
        shutil.copytree(source / part, top / "versions" / "source" / part, ignore=shutil.ignore_patterns("__pycache__"))
    return python / "pythonw.exe"


def hide_chrome(top: Path) -> None:
    """Only in the temporary copy: the tests look for an installed Chrome where none can be."""
    for name in ("tests/test_browser.py", "buddy/selfedit.py"):
        path = top / "versions" / "source" / name
        text = path.read_text("utf-8")
        if text.count(CHROME) != 1:
            raise SystemExit(f"{name} no longer names {CHROME} once, so --chromium must be corrected.")
        path.write_text(text.replace(CHROME, str(top / "no chrome.exe")), "utf-8", newline="\n")


def start(pythonw: Path, top: Path) -> None:
    """Like a double click on Buddy's shortcut: Windows starts it, so it gets no console and no output of ours."""
    for name, folder in (("TEMP", "t"), ("TMP", "t"), ("LOCALAPPDATA", "l"), ("APPDATA", "r")):
        (top / folder).mkdir(exist_ok=True)
        os.environ[name] = str(top / folder)
    os.environ["BUDDY_NO_WINDOW"], os.environ["BUDDY_CONFIG"] = "1", str(top / "l" / "config.toml")
    for name in [name for name in os.environ if name.upper().startswith("PYTHON") or name.upper() == "BUDDY_API_KEY"]:
        del os.environ[name]
    script = top / "versions" / "source" / "tests" / Path(__file__).name
    os.startfile(pythonw, "open", f'-B -X utf8 "{script}" --inside "{top}"', str(top), 0)


def stop(top: Path) -> None:
    """Ask the test run to stop, and end it if it does not."""
    (top / "stop").touch()
    if wait(top, 20) is None and (top / "pid").exists():
        subprocess.run(["taskkill", "/F", "/T", "/PID", (top / "pid").read_text()], capture_output=True,
                       creationflags=subprocess.CREATE_NO_WINDOW)


def wait(top: Path, seconds: float) -> dict | None:
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if (top / "result.json").exists():
            return json.loads((top / "result.json").read_text("utf-8"))
        time.sleep(0.2)
    return None


def show(report: dict, watch: WindowWatch) -> bool:
    good = report["error"] is None
    if report["error"]:
        print(report["error"])
    for run in report["runs"]:
        fine = not run["failed"] and not run["problem"]
        good = good and fine
        skipped = f", {run['skipped']} skipped" if run["skipped"] else ""
        whole = f" (as a whole: {', '.join(run['whole'])})" if run["whole"] else ""
        print(f"{'ok    ' if fine else 'FAILED'} {run['module']}: {run['passed']} passed, {len(run['failed'])} failed{skipped}{whole}")
        if not fine:
            print("".join(f"  {name}\n" for name in run["failed"]) + (f"  {run['problem']}\n" if run["problem"] else "") + run["output"])
    for path in sorted(watch.browsers):
        print(f"Browser used: {path}")
    for line in sorted(watch.ours):
        print(f"WINDOW {line}")
    for line in sorted(watch.foreign):
        print(f"A new console or box, perhaps of another program: {line}")
    print(f"{sum(run['passed'] for run in report['runs'])} passed, {sum(len(run['failed']) for run in report['runs'])} failed, "
          f"{sum(run['skipped'] for run in report['runs'])} skipped, {len(watch.ours)} windows")
    return good and not watch.ours


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("modules", nargs="*", metavar="module", help="for example test_store")
    parser.add_argument("--source", type=Path, default=ROOT, help="another copy of the project")
    parser.add_argument("--downloads", type=Path, default=ROOT / "dist" / "downloads")
    parser.add_argument("--chromium", action="store_true", help="use the package's own browser, also when Chrome is installed")
    parser.add_argument("--seconds", type=float, default=1800, help="time for everything")
    options = parser.parse_args()
    source, downloads = options.source.resolve(), options.downloads.resolve()
    if not downloads.is_dir():
        raise SystemExit(f"{downloads} is missing. It holds the package's Python.")
    known = sorted(f"tests.{path.stem}" for path in (source / "tests").glob("test_*.py"))
    chosen = [f"tests.{name.removeprefix('tests.').removesuffix('.py')}" for name in options.modules] or [
        name for name in known if not starts_browser(name)]
    if set(chosen) - set(known):
        raise SystemExit(f"There is no {', '.join(sorted(set(chosen) - set(known)))}.")
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")
    top = Path(tempfile.mkdtemp(prefix="bi-")).resolve()
    try:
        pythonw = prepare(top, source, downloads, options.chromium or any(map(starts_browser, chosen)))
        if options.chromium:
            hide_chrome(top)
        (top / "plan.json").write_text(json.dumps({"modules": list(dict.fromkeys(chosen)), "seconds": options.seconds}), "utf-8")
        watch = WindowWatch(top)
        watch.start()
        try:
            start(pythonw, top)
            report = wait(top, options.seconds + 60)
        finally:
            if not (top / "result.json").exists():
                stop(top)
            watch.finish()
        if report is None:
            print("The test run did not come to an end.")
            return 1
        return 0 if show(report, watch) else 1
    finally:
        for _ in range(20):  # Windows holds the files of a program for a moment after its end
            shutil.rmtree(top, ignore_errors=True)
            if not top.exists():
                break
            time.sleep(0.5)
        else:
            print(f"This temporary folder can be deleted: {top}")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--inside"]:
        inside(Path(sys.argv[2]))
    else:
        sys.exit(main())
