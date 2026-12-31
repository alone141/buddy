"""Builds a real package from a small stand-in set of downloads, then installs it into temporary folders.

Python comes from the running interpreter, the wheels are tiny fakes, and "chrome.exe" is a renamed
pythonw.exe that nothing starts. No network, no real shortcut, no start-up task, no window.
"""

import base64
import ctypes
import hashlib
import http.server
import importlib.util
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE = Path(sys.base_prefix)
NO_WINDOW = subprocess.CREATE_NO_WINDOW
REAL_SHORTCUTS = [Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs\Reset Buddy password.lnk",
                  Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs\Go back to the previous Buddy.lnk",
                  Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs\Buddy.lnk",
                  Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs\Startup\Buddy.lnk",
                  Path(os.environ.get("USERPROFILE", "")) / r"Desktop\Buddy.lnk"]
S = type("Shared", (), {})()  # made once by setUpModule


def powershell(script, *arguments, env=None, wait=True):
    command = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script),
               *map(str, arguments)]
    child = subprocess.Popen(command, env=env or S.env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, creationflags=NO_WINDOW, cwd=S.top)
    if not wait:
        return child
    output, _ = child.communicate(timeout=300)
    text = output.decode("oem", "replace")
    return child.returncode, re.sub(r"\s+", " ", text)


def make_wheel(folder, name, version, files, requires=()):
    path = folder / f"{name}-{version}-py3-none-any.whl"
    head = "".join(f"Requires-Dist: {item}\n" for item in requires)
    with zipfile.ZipFile(path, "w") as wheel:
        for inner, text in files.items():
            wheel.writestr(inner, text)
        wheel.writestr(f"{name}-{version}.dist-info/METADATA",
                       f"Metadata-Version: 2.4\nName: {name}\nVersion: {version}\nLicense-Expression: MIT\n{head}\nText\n")
    return path


def make_python(folder):
    version = ".".join(map(str, sys.version_info[:3]))
    skip = {"test", "idlelib", "tkinter", "ensurepip", "turtledemo", "lib2to3", "site-packages", "__pycache__", "venv"}
    library = folder / "stdlib.tmp"
    with zipfile.ZipFile(library, "w") as archive:
        for path in (BASE / "Lib").rglob("*.py"):
            inner = path.relative_to(BASE / "Lib")
            if skip.intersection(inner.parts):
                continue
            compiled = Path(importlib.util.cache_from_source(str(path)))  # much faster, and like the real one
            if compiled.is_file():
                archive.write(compiled, inner.with_suffix(".pyc").as_posix())
            else:
                archive.write(path, inner.as_posix())
    with zipfile.ZipFile(folder / f"python-{version}-embed-amd64.zip", "w", zipfile.ZIP_DEFLATED, compresslevel=1) as out:
        for path in [*BASE.glob("*.exe"), *BASE.glob("*.dll"), *(BASE / "DLLs").iterdir(), BASE / "LICENSE.txt"]:
            if path.suffix in (".exe", ".dll", ".pyd", ".txt") and not re.match(r"_test|_ctypes_test|tcl|tk|_tk", path.name):
                out.write(path, path.name)
        out.write(library, "python313.zip")
        out.writestr("python313._pth", "python313.zip\n.\n#import site\n")
    library.unlink()


def file_version(path):
    data = path.read_bytes()
    high, low = struct.unpack_from("<II", data, data.index(struct.pack("<I", 0xFEEF04BD)) + 8)
    return ".".join(str(part) for part in (high >> 16, high & 0xFFFF, low >> 16, low & 0xFFFF))


def unsigned(path):
    """The bytes of a signed program without its signature."""
    data = bytearray(path.read_bytes())
    entry = struct.unpack_from("<I", data, 0x3C)[0] + 24 + 112 + 4 * 8  # the certificate table of a 64-bit program
    start, _ = struct.unpack_from("<II", data, entry)
    struct.pack_into("<II", data, entry, 0, 0)
    return bytes(data[:start])


def make_project(folder):
    for name in ("buddy", "tests", "docs", "launcher", "scripts"):
        shutil.copytree(ROOT / name, folder / name, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(ROOT / "README.md", folder)
    (folder / "requirements.txt").write_text("# pinned\nplaywright==1.66.1\ngreenlet==0.0.2  # needed by playwright\n"
                                             f"pypdf==7.4.2 --hash=sha256:{sha256(S.pypdf)}\n")


def linked_copy(source, target):
    shutil.copytree(source, target, copy_function=os.link)
    return target


def replace(path, data):
    """Change one file of a linked copy without touching the original."""
    path.unlink()
    path.write_bytes(data)


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def snapshot():
    return [(path, path.stat().st_mtime_ns if path.exists() else None) for path in REAL_SHORTCUTS]


def setUpModule():
    if not (ROOT / "scripts").is_dir():
        raise unittest.SkipTest("an installed copy of Buddy has no installer to test")
    if not (BASE / "python313.dll").is_file() or not (BASE / "Lib").is_dir():
        raise unittest.SkipTest("needs an ordinary Python 3.13 installation")
    S.real = snapshot()
    S.temp = tempfile.TemporaryDirectory(prefix="bd", ignore_cleanup_errors=True)
    S.top = Path(S.temp.name).resolve() / "Büdy ё 測 [1]"
    S.top.mkdir()
    S.local = S.top / "local"
    S.env = {**os.environ, "LOCALAPPDATA": str(S.local), "BUDDY_NO_WINDOW": "1"}
    S.env.pop("BUDDY_CONFIG", None)
    S.source, S.project = S.top / "down loads", S.top / "project"
    S.source.mkdir()
    S.pypdf = make_wheel(S.source, "pypdf", "7.4.2", {"pypdf/__init__.py": ""},
                         ["typing_extensions >= 4.0; python_version < '3.11'", "cryptography>=43 ; extra == \"crypto\""])
    make_project(S.project)
    make_python(S.source)
    chrome = (BASE / "pythonw.exe")
    S.browser_version = file_version(chrome)
    with zipfile.ZipFile(S.source / "chrome-win64.zip", "w") as archive:
        archive.writestr("chrome-win64/chrome.exe", unsigned(chrome))
        archive.writestr("chrome-win64/locales/tr.pak", "x")
    make_wheel(S.source, "playwright", "1.66.1", {
        "playwright/__init__.py": "", "playwright/sync_api/__init__.py": "import greenlet\n",
        "playwright/driver/package/browsers.json": json.dumps(
            {"browsers": [{"name": "chromium", "browserVersion": S.browser_version}]})},
        ["greenlet<4", "Sphinx; extra == \"docs\""])
    make_wheel(S.source, "greenlet", "0.0.2", {
        "greenlet-0.0.2.data/platlib/greenlet/__init__.py": "", "greenlet-0.0.2.data/headers/greenlet.h": "x"})
    code, S.build_text = build(S.top / "out put")
    if code != 0:
        raise AssertionError(S.build_text)
    S.zip = next((S.top / "out put").glob("*.zip"))
    with zipfile.ZipFile(S.zip) as archive:
        archive.extractall(S.top / "unpacked")
    S.package = next((S.top / "unpacked").iterdir())
    S.manifest = json.loads((S.package / "manifest.json").read_text("utf-8"))


def tearDownModule():
    S.temp.cleanup()
    if snapshot() != S.real:
        raise AssertionError("A test touched the real shortcuts of this PC")


def build(output, *more, project=None, source=None):
    project = project or S.project
    return powershell(project / "scripts" / "build_bundle.ps1", "-Output", output, "-Source", source or S.source, *more)


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=S.top, prefix="t"))
        self.home = self.dir / "Prog ü"
        self.links = self.dir / "links ё"
        self.addCleanup(self.remove)

    def remove(self):
        """A program that was just ended may hold its folder for a moment. One that stays is a mistake."""
        deadline = time.monotonic() + 15
        while self.dir.exists():
            shutil.rmtree(self.dir, ignore_errors=True)
            self.assertLess(time.monotonic(), deadline, "something still runs in the test folder")
            time.sleep(0.1)

    def install(self, *more, package=None, shortcut=True, env=None):
        extra = ("-ShortcutFolder", self.links) if shortcut else ("-NoShortcut",)
        return powershell((package or S.package) / "install.ps1", "-InstallDir", self.home, *extra, *more, env=env)

    def selected(self):
        return self.home / "versions" / json.loads((self.home / "current.json").read_text("utf-8"))["version"]

    def python(self, code):
        """Run code in the installed Python with the selected version on the path."""
        code = f"import sys; sys.path.insert(0, {str(self.selected())!r}); " + code
        done = subprocess.run([self.home / "python" / "python.exe", "-B", "-X", "utf8", "-c", code], env=S.env, cwd=S.top,
                              capture_output=True, text=True, encoding="utf-8", creationflags=NO_WINDOW, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def assertWorks(self, version=None):
        self.assertEqual(self.python("import buddy; print(buddy.__version__)"), version or S.manifest["version"])

    def assertClean(self):
        self.assertEqual({item.name for item in self.home.iterdir()},
                         {"launcher", "python", "chromium", "versions", "current.json"})

    def other_package(self, version="9.9.9", broken=False, python=False):
        """A valid package of another version. ``python``: with another Python folder as well."""
        package = linked_copy(S.package, self.dir / f"p{version}")
        path = package / "files" / "version" / "buddy" / "__init__.py"
        replace(path, f'__version__ = "{version}"\n{"import nothing_here" if broken else ""}\n'.encode())
        changed = {"files/version/buddy/__init__.py": path}
        if python:
            changed["files/python/LICENSE.txt"] = package / "files" / "python" / "LICENSE.txt"
            replace(changed["files/python/LICENSE.txt"], b"another one")
        manifest = json.loads((package / "manifest.json").read_text("utf-8"))
        manifest["version"] = version
        for item in manifest["files"]:
            if item["path"] in changed:
                item["sha256"], item["size"] = sha256(changed[item["path"]]), changed[item["path"]].stat().st_size
        replace(package / "manifest.json", json.dumps(manifest).encode())
        return package


class BuildTests(Case):
    def test_package_is_complete_and_private_things_are_left_out(self):
        names = {item["path"]: item for item in S.manifest["files"]}
        on_disk = {path.relative_to(S.package).as_posix() for path in S.package.rglob("*") if path.is_file()}
        self.assertEqual(on_disk, set(names) | {"manifest.json"})
        for name, item in names.items():
            self.assertEqual((sha256(S.package / name), (S.package / name).stat().st_size), (item["sha256"], item["size"]))
        for name in ("files/python/pythonw.exe", "files/version/buddy/web/launch.py",
                     "files/chromium/chrome-win64/chrome.exe", "files/python/lib/greenlet/__init__.py",
                     "files/version/tests/fake_api.py", "files/version/docs/DESIGN.md", "files/launcher/launcher.py",
                     "files/launcher/uninstall.ps1", "Install Buddy.cmd", "install.ps1", "README.md", "NEWS.md",
                     "files/launcher/NEWS.md", "files/version/docs/examples/notes_connector.py"):
            self.assertIn(name, names)
        self.assertFalse([name for name in names if re.search(r"__pycache__|\.pyc$|greenlet\.h|workshop|\.venv|config\.toml", name)])
        parts = {item["id"]: item for item in S.manifest["components"]}
        self.assertEqual(set(parts), {"buddy", "python", "playwright", "greenlet", "pypdf", "chromium"})
        self.assertIn("hash from requirements.txt", parts["pypdf"]["checked"])
        self.assertEqual({item["component"] for item in names.values()}, set(parts))
        self.assertTrue(all(item["licence"] and item["checked"] for item in parts.values()))
        self.assertEqual(parts["chromium"]["version"], S.browser_version)
        self.assertIn("0 valid, 1 files without one", parts["chromium"]["checked"])
        self.assertIn("Without a signature: chrome.exe", S.build_text)
        listed = Path(f"{S.zip}.sha256").read_text("ascii").split()
        self.assertEqual(listed, [sha256(S.zip), S.zip.name])
        self.assertEqual({item.name for item in S.zip.parent.iterdir()}, {S.zip.name, S.zip.name + ".sha256"})
        self.assertNotIn(str(ROOT).lower(), (S.package / "manifest.json").read_text("utf-8").lower())

    def refuse(self, expected, project=None, source=None):
        code, text = build(self.dir / "out", project=project, source=source)
        self.assertEqual(code, 1, text)
        self.assertIn(expected, text)
        self.assertEqual(list((self.dir / "out").glob("*")), [])

    def test_private_file_in_the_program_folder(self):
        project = linked_copy(S.project, self.dir / "project")
        (project / "buddy" / "api_key.dpapi").write_text("x")
        self.refuse("is not a kind of file that belongs", project)

    def test_requirements_are_enforced(self):
        project = linked_copy(S.project, self.dir / "project")
        for text, expected in (("playwright>=1.66.1", "pinned versions"), ("playwright==1.66.1", "needs greenlet"),
                               ("greenlet==0.0.2 --hash=sha256:" + "0" * 64, "does not have a hash"),
                               ("greenlet==0.0.3", "exactly one wheel"), ("playwright==1.67.0", "was made for 1.66.1")):
            with self.subTest(text):
                replace(project / "requirements.txt", text.encode())
                self.refuse(expected, project)

    def test_what_another_python_needs(self):
        """Only what Python 3.13 needs must be in the package."""
        project = linked_copy(S.project, self.dir / "project")
        replace(project / "requirements.txt", b"pypdf==7.4.2\n")
        source = linked_copy(S.source, self.dir / "source")
        for marker, needed in (("python_version < '3.13'", False), ("python_version < '3.14'", True), ("python_version >= '3.9'", True),
                               ("python_version < '3.11' or os_name == 'nt'", True)):
            with self.subTest(marker):
                (source / S.pypdf.name).unlink()
                make_wheel(source, "pypdf", "7.4.2", {"pypdf/__init__.py": ""}, [f"other-thing >= 4.0; {marker}"])
                # Without Playwright the build stops later, when it looks for the matching browser.
                self.refuse("needs other-thing" if needed else "matching Chromium is unknown", project, source)

    def test_the_real_list_of_packages(self):
        lines = [line for line in (ROOT / "requirements.txt").read_text("utf-8").splitlines() if line and not line.startswith("#")]
        self.assertEqual(lines, ["playwright==1.66.1", "greenlet==3.5.6", "pypdf==7.4.2 --hash=sha256:"
                                 "50c057d2928b337757944aff50d9da4f72666381f9f94f3684f490f1380bd3f7"])

    def test_changed_python_and_wrong_browser(self):
        source = linked_copy(S.source, self.dir / "source")
        archive = next(source.glob("python-*.zip"))
        with zipfile.ZipFile(archive) as old:
            items = {name: old.read(name) for name in old.namelist()}
        items["pythonw.exe"] = items["pythonw.exe"][:-9] + b"x" * 9
        archive.unlink()
        with zipfile.ZipFile(archive, "w") as new:
            for name, data in items.items():
                new.writestr(name, data)
        self.refuse("pythonw.exe does not have a valid signature", source=source)
        source = linked_copy(S.source, self.dir / "source2")
        (source / "chrome-win64.zip").unlink()
        with zipfile.ZipFile(source / "chrome-win64.zip", "w") as new:
            new.write(BASE / "vcruntime140.dll", "chrome-win64/chrome.exe")
        self.refuse("this Playwright needs", source=source)
        signed = (BASE / "pythonw.exe").read_bytes()
        for program, expected in ((signed, "chrome.exe is not signed by Google"),
                                  (signed[:-9] + b"x" * 9, "chrome.exe does not have a valid signature")):
            (source / "chrome-win64.zip").unlink()
            with zipfile.ZipFile(source / "chrome-win64.zip", "w") as new:
                new.writestr("chrome-win64/chrome.exe", program)
            self.refuse(expected, source=source)
        with zipfile.ZipFile(source / "chrome-win64.zip", "a") as new:
            new.writestr("chrome-win64/../../evil.exe", "x")
        self.refuse("unsafe name", source=source)


class InstallTests(Case):
    def test_install_upgrade_and_uninstall(self):
        code, text = self.install()
        self.assertEqual(code, 0, text)
        self.assertClean()
        self.assertWorks()
        shown = subprocess.run(f'cmd /d /s /c ""{self.home / "launcher" / "buddy.cmd"}" --help"', env=S.env, capture_output=True,
                               creationflags=NO_WINDOW, timeout=60)
        self.assertIn(b"set-password", shown.stdout)
        found = json.loads(self.python(
            "import sys, json, buddy.config as c, playwright.sync_api, pypdf; "
            "print(json.dumps([sys.path, str(c.load_config().browser.executable), str(c.load_config().path)]))"))
        python = str(self.home / "python")
        self.assertEqual(found[0], [str(self.selected()), python + r"\python313.zip", python, python + r"\lib"])
        self.assertEqual(found[1], str(self.home / "chromium" / "chrome-win64" / "chrome.exe"))
        self.assertEqual(found[2], str(S.local / "Buddy" / "config.toml"))
        link = self.links / "Buddy.lnk"
        back = self.links / "Go back to the previous Buddy.lnk"
        self.assertEqual(json.loads((self.home / "launcher" / "install.json").read_text("utf-8"))["shortcuts"], [str(link), str(back)])
        self.assertEqual({item.name for item in self.links.iterdir()}, {link.name, back.name})
        self.assertIn("pythonw.exe".encode("utf-16-le"), link.read_bytes())
        self.assertIn('launcher.py" go-back'.encode("utf-16-le"), back.read_bytes())

        data = S.local / "Buddy"
        data.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, data, True)
        (data / "config.toml").write_text("workers = 3\n")
        code, text = self.install(package=self.other_package())
        self.assertEqual(code, 0, text)
        self.assertClean()
        self.assertWorks("9.9.9")
        self.assertEqual((data / "config.toml").read_text(), "workers = 3\n")

        self.assertEqual(len([item for item in (self.home / "versions").iterdir() if item.is_dir()]), 2)
        self.python("sys.dont_write_bytecode = False; import buddy.types, playwright")
        mine = self.home / "python" / "my notes.txt"
        mine.write_text("mine")
        foreign = self.links / "Other.lnk"
        shutil.copy(link, foreign)
        code, text = powershell(self.home / "launcher" / "uninstall.ps1")
        self.assertEqual((code, "Nothing was removed" in text), (1, True), text)
        self.assertWorks("9.9.9")
        code, text = powershell(self.home / "launcher" / "uninstall.ps1", "-Force")
        self.assertEqual(code, 0, text)
        self.assertFalse(link.exists() or back.exists())
        self.assertTrue(foreign.exists())
        self.assertEqual([path for path in self.home.rglob("*") if path.is_file()], [mine])
        self.assertTrue((data / "config.toml").exists())

    def test_installed_buddy_serves_its_page(self):
        self.assertEqual(self.install(shortcut=False)[0], 0)
        local = self.dir / "local"
        (local / "Buddy").mkdir(parents=True)
        (local / "Buddy" / "config.toml").write_text("[web]\nport = 0\n")
        with subprocess.Popen([self.home / "python" / "python.exe", self.home / "launcher" / "launcher.py", "run"], cwd=S.top,
                              env={**S.env, "LOCALAPPDATA": str(local)}, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, creationflags=NO_WINDOW) as running:
            try:
                line = running.stdout.readline().decode("utf-8", "replace")
                url = re.search(r"http://127\.0\.0\.1:\d+", line)
                self.assertIsNotNone(url, line)
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(url[0] + "/", timeout=20) as page:
                    self.assertIn(b"Buddy", page.read())
                # The launcher and the version it started are two programs. The installer must end both.
                code, text = self.install("-StopBuddy", package=self.other_package(), shortcut=False)
                self.assertEqual(code, 0, text)
                running.wait(10)
                self.assertWorks("9.9.9")
            finally:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(running.pid)], capture_output=True, creationflags=NO_WINDOW)

    def test_the_shortcut_starts_buddy(self):
        """The program and the words of the real shortcut, without a console. Buddy must stay and show its page."""
        self.assertEqual(self.install()[0], 0)
        link = (self.links / "Buddy.lnk").read_bytes()
        for words in ("pythonw.exe", 'launcher.py" start'):
            self.assertIn(words.encode("utf-16-le"), link)
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        local = self.dir / "local"
        (local / "Buddy").mkdir(parents=True)
        (local / "Buddy" / "config.toml").write_text(f"[web]\nport = {port}\n")
        running = subprocess.Popen([self.home / "python" / "pythonw.exe", self.home / "launcher" / "launcher.py", "start"],
                                   cwd=self.home, env={**S.env, "LOCALAPPDATA": str(local), "BUDDY_NO_WINDOW": "1"},
                                   creationflags=subprocess.DETACHED_PROCESS)
        self.addCleanup(running.wait, 20)
        self.addCleanup(subprocess.run, ["taskkill", "/F", "/T", "/PID", str(running.pid)], capture_output=True,
                        creationflags=NO_WINDOW)
        deadline = time.monotonic() + 60
        def healthy():
            try:
                return json.loads((self.home / "current.json").read_text("utf-8")).get("healthy")
            except PermissionError:  # the launcher replaces the file at this very moment
                return False
        while not healthy():
            log = self.home / "versions" / "launcher.log"
            self.assertIsNone(running.poll(), log.read_text("utf-8") if log.exists() else "")
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.2)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/", timeout=20) as page:
            self.assertIn(b"Buddy", page.read())

    def old_password_entry(self, target=None):
        """The entry that earlier packages made, or one of that name that leads to another program."""
        path = self.links / "Reset Buddy password.lnk"
        launcher = self.home / "launcher" / "launcher.py"
        self.python("import sys; from pathlib import Path; from buddy.web import launch; launch._write_link("
                    f"Path({str(path)!r}), Path({str(target or self.home / 'python' / 'pythonw.exe')!r}), "
                    f"{chr(34) + str(launcher) + chr(34) + ' start --reset-password'!r}, Path({str(self.home)!r}), 'x', launch.ICON)")
        record = self.home / "launcher" / "install.json"
        known = json.loads(record.read_text("utf-8"))
        known["shortcuts"] = sorted({*known["shortcuts"], str(path)})
        record.write_text(json.dumps(known), "utf-8")
        return path

    def recorded(self):
        return {Path(path).name for path in json.loads((self.home / "launcher" / "install.json").read_text("utf-8"))["shortcuts"]}

    def test_an_upgrade_removes_the_old_password_entry_but_no_other_link(self):
        self.assertEqual(self.install()[0], 0)
        ours = {"Buddy.lnk", "Go back to the previous Buddy.lnk"}
        foreign = self.old_password_entry(Path(os.environ["SystemRoot"]) / "notepad.exe")
        before = foreign.read_bytes()
        code, text = self.install()
        self.assertEqual((code, "because it points somewhere else" in text), (0, True), text)
        self.assertEqual(foreign.read_bytes(), before)
        self.assertEqual({item.name for item in self.links.iterdir()}, {*ours, foreign.name})

        foreign.unlink()
        entry = self.old_password_entry()
        code, text = self.install(shortcut=False)  # also when this upgrade makes no shortcuts itself
        self.assertEqual((code, "needs no password any more" in text), (0, True), text)
        self.assertFalse(entry.exists())
        self.assertEqual({item.name for item in self.links.iterdir()}, ours)
        self.assertEqual(self.install()[0], 0)
        self.assertEqual(self.recorded(), ours)

    def test_uninstall_removes_an_old_password_entry(self):
        self.assertEqual(self.install()[0], 0)
        self.old_password_entry()
        code, text = powershell(self.home / "launcher" / "uninstall.ps1", "-Force")
        self.assertEqual(code, 0, text)
        self.assertEqual(list(self.links.iterdir()), [])

    def test_the_link_that_starts_buddy_with_windows(self):
        """The switch makes it, an upgrade leaves it, and the uninstaller removes it when it leads to this Buddy."""
        self.assertEqual(self.install()[0], 0)
        folder = self.dir / "Startup"
        switch = f"from pathlib import Path; from buddy import tray; where = (Path({str(self.home)!r}), Path({str(folder)!r})); "
        self.python(switch + "tray.set_startup(where[0], True, where[1])")
        link = folder / "Buddy.lnk"
        before = link.read_bytes()
        self.assertEqual(self.install(package=self.other_package())[0], 0)
        self.assertEqual((link.read_bytes(), self.python(switch + "print(tray.startup_on(*where))")), (before, "True"))
        self.python("from pathlib import Path; from buddy.web import launch; "
                    f"launch._write_link(Path({str(link)!r}), Path({os.environ['SystemRoot']!r}) / 'notepad.exe', '', Path('C:/'), 'x', launch.ICON)")
        foreign = link.read_bytes()
        self.assertEqual(self.python(switch + "print(tray.startup_on(*where))"), "False")
        code, text = powershell(self.home / "launcher" / "uninstall.ps1", "-Force", "-StartupFolder", folder)
        self.assertEqual((code, link.read_bytes()), (0, foreign), text)
        self.assertEqual(self.install()[0], 0)
        link.write_bytes(before)
        code, text = powershell(self.home / "launcher" / "uninstall.ps1", "-Force", "-StartupFolder", folder)
        self.assertEqual((code, link.exists()), (0, False), text)

    def make_own(self, name, file, text):
        """Add and select a version as a self-edit does. Returns the installed launcher as a module."""
        spec = importlib.util.spec_from_file_location("installed_launcher", self.home / "launcher" / "launcher.py")
        launcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(launcher)
        made = self.dir / "made"
        shutil.copytree(self.selected(), made, ignore=shutil.ignore_patterns("__pycache__"))
        (made / file).write_text(text, "utf-8", newline="\n")
        launcher.add_version(self.home, name, lambda folder: launcher._copy_tree(made, folder), {
            "parent_id": self.selected().name, "reason": "test", "sha256": launcher.hash_version(made), "source": "self_edit"})
        launcher.select(self.home, name)
        return launcher

    def start_installed(self, env, command):
        """Run the installed launcher. Returns the process and the address of the page."""
        child = subprocess.Popen([self.home / "python" / "python.exe", self.home / "launcher" / "launcher.py", command],
                                 cwd=S.top, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, creationflags=NO_WINDOW)
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.wait, 20)
        self.addCleanup(subprocess.run, ["taskkill", "/F", "/T", "/PID", str(child.pid)], capture_output=True,
                        creationflags=NO_WINDOW)
        said = b""
        for line in child.stdout:
            said += line
            url = re.search(rb"http://127\.0\.0\.1:\d+", line)
            if url:
                # Keep reading, so that a full pipe never stops the child.
                threading.Thread(target=child.stdout.read, daemon=True).start()
                return child, url[0].decode()
        self.fail(said.decode("utf-8", "replace"))

    def wait_until_healthy(self):
        deadline = time.monotonic() + 60
        while not json.loads((self.home / "current.json").read_text("utf-8")).get("healthy"):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.2)

    def script(self, url):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url + "/static/app.js", timeout=20) as page:
            return page.read().decode("utf-8")

    def test_go_back_from_a_version_with_a_broken_page(self):
        self.assertEqual(self.install()[0], 0)
        first, broken = self.selected().name, "const = broken(;\n"
        local = self.dir / "local"
        (local / "Buddy").mkdir(parents=True)
        (local / "Buddy" / "config.toml").write_text("[web]\nport = 0\n")
        env = {**S.env, "LOCALAPPDATA": str(local)}
        nothing = subprocess.run([self.home / "python" / "python.exe", self.home / "launcher" / "launcher.py", "go-back"],
                                 cwd=S.top, env=env, capture_output=True, creationflags=NO_WINDOW, timeout=60)
        self.assertEqual((nothing.returncode, self.selected().name), (3, first), nothing.stderr)

        # Only a version that has worked is gone back to.
        running, _ = self.start_installed(env, "run")
        self.wait_until_healthy()
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(running.pid)], capture_output=True, creationflags=NO_WINDOW)
        running.wait(20)
        self.make_own("own-page", "buddy/web/static/app.js", broken)
        running, url = self.start_installed(env, "run")
        self.assertEqual((self.selected().name, self.script(url)), ("own-page", broken))
        self.wait_until_healthy()  # the server part works, so only the user notices

        # What the shortcut runs, but with python.exe, so that the test can read its output.
        self.assertIn('launcher.py" go-back'.encode("utf-16-le"),
                      (self.links / "Go back to the previous Buddy.lnk").read_bytes())
        again, url = self.start_installed(env, "go-back")
        self.assertEqual(running.wait(30), 0)
        self.assertEqual(self.selected().name, first)
        self.assertNotEqual(self.script(url), broken)
        self.assertIsNone(again.poll())
        self.assertTrue((self.home / "versions" / "own-page").is_dir())

        code, text = powershell(self.home / "launcher" / "uninstall.ps1", "-Force", env=env)
        self.assertEqual(code, 0, text)
        self.assertEqual({item.name for item in (self.home / "versions").iterdir()}, {"own-page", "own-page.json"})
        self.assertEqual(list(self.links.iterdir()), [])

    def test_versions_that_buddy_made_survive(self):
        self.assertEqual(self.install(shortcut=False)[0], 0)
        launcher = self.make_own("own-1", "buddy/my_change.py", "answer = 42\n")
        self.assertEqual(self.selected().name, "own-1")

        code, text = self.install(package=self.other_package(), shortcut=False)
        self.assertEqual(code, 0, text)
        self.assertIn("Buddy changed its own code before: own-1.", text)
        self.assertIn("their changes are NOT part of the version that runs now", text)
        self.assertWorks("9.9.9")
        launcher.select(self.home, "own-1")
        self.assertEqual(self.python("import buddy.my_change as m; print(m.answer)"), "42")

        (self.home / "versions" / "launcher.json").write_text('{"id": "x", "pid": 1, "account": "a", "data": "d"}')
        code, text = powershell(self.home / "launcher" / "uninstall.ps1", "-Force")
        self.assertEqual((code, "versions that Buddy made of itself" in text), (0, True), text)
        self.assertEqual([item.name for item in self.home.iterdir()], ["versions"])
        self.assertEqual({item.name for item in (self.home / "versions").iterdir()}, {"own-1", "own-1.json"})
        code, text = self.install(shortcut=False)
        self.assertEqual((code, "own-1" in text), (0, True), text)
        self.assertWorks()

    def test_uninstall_with_data(self):
        self.assertEqual(self.install(shortcut=False)[0], 0)
        local = self.dir / "local"
        outside = self.dir / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("keep")
        (local / "Buddy" / "audit").mkdir(parents=True)
        (local / "Buddy" / "audit" / "head").write_text("x")
        subprocess.run(["cmd", "/c", "mklink", "/J", str(local / "Buddy" / "link"), str(outside)], check=True,
                       capture_output=True, creationflags=NO_WINDOW)
        code, text = powershell(self.home / "launcher" / "uninstall.ps1", "-Force", "-RemoveData", env={**S.env, "LOCALAPPDATA": str(local)})
        self.assertEqual(code, 0, text)
        self.assertFalse(self.home.exists())
        self.assertEqual(list(local.iterdir()), [])
        self.assertTrue((outside / "keep.txt").exists())

    def test_double_click_files(self):
        def click(command):
            return subprocess.run(f'cmd /d /s /c "{command}"', env=S.env, stdin=subprocess.DEVNULL, capture_output=True,
                                  creationflags=NO_WINDOW, timeout=300)

        done = click(f'"{S.package / "Install Buddy.cmd"}" -InstallDir "{self.home}" -NoShortcut')
        self.assertIn(b"is installed in", done.stdout, done.stderr)
        self.assertWorks()
        done = click(f'"{self.home / "launcher" / "Uninstall Buddy.cmd"}" -Force')
        self.assertFalse(self.home.exists(), done.stdout + done.stderr)

    def test_damaged_packages_are_refused_before_copying(self):
        changes = (
            ("changed: files/python/python313.dll", lambda p: replace(p / "files/python/python313.dll", b"x")),
            ("changed: README.md", lambda p: replace(p / "README.md", b"x")),
            ("missing: files/python/lib/greenlet/__init__.py", lambda p: (p / "files/python/lib/greenlet/__init__.py").unlink()),
            ("not part of the package: files/python/extra.dll", lambda p: (p / "files/python/extra.dll").write_bytes(b"x")),
            ("manifest.json is missing", lambda p: (p / "manifest.json").unlink()),
            ("unsafe or repeated name", lambda p: replace(p / "manifest.json", (p / "manifest.json").read_bytes().replace(
                b"files/python/lib/greenlet/__init__.py", b"files/../../greenlet/__init__.py"))))
        for number, (expected, change) in enumerate(changes):
            with self.subTest(expected):
                package = linked_copy(S.package, self.dir / f"p{number}")
                change(package)
                code, text = self.install(package=package)
                self.assertEqual(code, 1, text)
                self.assertIn(expected, text)
                self.assertFalse(self.home.exists() or self.links.exists())

    def test_folders_that_are_not_for_buddy(self):
        self.home.mkdir()
        (self.home / "holiday.jpg").write_text("x")
        code, text = self.install()
        self.assertEqual((code, "already contains other files" in text), (1, True), text)
        self.assertEqual(len(list(self.home.iterdir())), 1)
        self.home = S.local / "Buddy"
        code, text = self.install()
        self.assertEqual((code, "holds Buddy's data" in text), (1, True), text)


class FailedUpgradeTests(Case):
    def setUp(self):
        super().setUp()
        code, text = self.install(shortcut=False)
        self.assertEqual(code, 0, text)

    def test_new_version_that_does_not_start(self):
        code, text = self.install(package=self.other_package(broken=True), shortcut=False)
        self.assertEqual(code, 1)
        self.assertIn("does not start on this PC", text)
        self.assertIn("nothing_here", text)
        self.assertClean()
        self.assertWorks()

    def install_while_held(self, package, inner):
        """A virus scanner reads new files. While it has one open, nobody can delete it or move its folder.

        It is let go when the installer says that it waits, so nothing here depends on how fast the PC is.
        """
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.restype = ctypes.c_void_p
        said, handle = "", None
        with powershell(package / "install.ps1", "-InstallDir", self.home, "-NoShortcut", wait=False) as child:
            for line in child.stdout:
                said += line.decode("oem", "replace")
                if "Trying the new version" in said and handle is None:
                    handle = ctypes.c_void_p(kernel32.CreateFileW(str(self.home / "staging" / inner), 0x80000000, 3, None, 3, 0, None))
                    self.assertNotEqual(handle.value, ctypes.c_void_p(-1).value)
                if "Waiting for another program" in line.decode("oem", "replace"):
                    kernel32.CloseHandle(handle)
        self.assertIn("Waiting for another program", said)
        return child.returncode, re.sub(r"\s+", " ", said)

    def test_a_held_file_costs_no_good_version(self):
        code, text = self.install_while_held(self.other_package(python=True), "python/LICENSE.txt")
        self.assertEqual(code, 0, text)
        self.assertClean()
        self.assertWorks("9.9.9")

    def test_a_held_file_of_a_version_that_does_not_start(self):
        code, text = self.install_while_held(self.other_package(broken=True), "python/python313.dll")
        self.assertEqual(code, 1, text)
        self.assertIn("Nothing was changed. The version that was installed before is still there.", text)
        self.assertNotIn("could not be put back", text)
        self.assertClean()
        self.assertWorks()

    def test_installer_killed_while_copying(self):
        package = self.other_package()
        child = powershell(package / "install.ps1", "-InstallDir", self.home, "-NoShortcut", wait=False)
        while not (self.home / "staging").exists():
            self.assertIsNone(child.poll(), "the installer ended early")
            time.sleep(0.01)
        child.kill()
        child.communicate()
        self.assertTrue((self.home / "staging").exists())
        self.assertWorks()
        self.assertEqual(self.install(package=package, shortcut=False)[0], 0)
        self.assertClean()
        self.assertWorks("9.9.9")

    def test_an_older_installer_killed_in_the_middle_of_the_change(self):
        """Up to 0.3.0 it moved every part away first."""
        broken = self.other_package(broken=True)
        selection = (self.home / "current.json").read_bytes()
        previous = self.home / "previous"

        def moving_out():
            previous.mkdir()
            shutil.copy(self.home / "current.json", previous)
            (self.home / "launcher").rename(previous / "launcher")

        def moving_in():
            moving_out()
            for part in ("python", "chromium"):
                (self.home / part).rename(previous / part)
            (previous / "moved").touch()
            (self.home / "launcher").mkdir()
            (self.home / "launcher" / "new.txt").write_text("new")
            (self.home / "current.json").write_text("{}")

        def putting_back():
            moving_in()
            shutil.rmtree(self.home / "launcher")
            (self.home / "current.json").write_bytes(selection)
            (previous / "moved").unlink()
            (previous / "launcher").rename(self.home / "launcher")

        for stopped in (moving_out, moving_in, putting_back):
            with self.subTest(stopped.__name__):
                stopped()
                code, text = self.install(package=broken, shortcut=False)
                self.assertEqual((code, "Putting the previous version back" in text), (1, True), text)
                self.assertClean()
                self.assertWorks()
                self.assertEqual((self.home / "current.json").read_bytes(), selection)
                self.assertFalse((self.home / "launcher" / "new.txt").exists())

    def test_version_that_cannot_be_added(self):
        package = self.cannot_be_added()
        selection = (self.home / "current.json").read_bytes()
        code, text = self.install(package=package, shortcut=False)
        self.assertEqual((code, "could not be added. no luck" in text), (1, True), text)
        self.assertIn("Nothing was changed", text)
        self.assertClean()
        self.assertWorks()
        self.assertEqual((self.home / "current.json").read_bytes(), selection)
        self.assertIn(b"def ", (self.home / "launcher" / "launcher.py").read_bytes())

    def test_file_in_use(self):
        with open(self.home / "python" / "lib" / "playwright" / "__init__.py", "rb"):
            # The same Python stays where it is, so nobody is in the way.
            self.assertEqual(self.install(package=self.other_package("8.8.8"), shortcut=False)[0], 0)
            self.assertWorks("8.8.8")
            code, text = self.install(package=self.short_wait(self.other_package(python=True)), shortcut=False)
        self.assertEqual((code, "is in use" in text), (1, True), text)
        self.assertClean()
        self.assertWorks("8.8.8")

    @staticmethod
    def with_script(package, *changes):
        """The installer with other words in it, and a list of files that knows them."""
        script, listed = package / "install.ps1", package / "manifest.json"
        text, before = script.read_text("utf-8"), sha256(script)
        for old, new in changes:
            assert text.count(old) == 1, old
            text = text.replace(old, new)
        replace(script, text.encode())
        replace(listed, listed.read_text("utf-8").replace(before, sha256(script)).encode())
        return package

    def short_wait(self, package):
        """So that the test does not take the whole minute."""
        return self.with_script(package, ("[int]$UseLimit = 60", "[int]$UseLimit = 2"))

    def test_python_itself_is_held(self):
        """Once python.exe cannot be started, and once Python starts and fails because it cannot read a file."""
        start = "[Diagnostics.Process]::Start($start) }\n"
        package = self.with_script(
            self.other_package(python=True), ("Set-StrictMode -Version 2.0\n", "Set-StrictMode -Version 2.0\n$script:Starts = 0\n"),
            (start, """
            $held = $null
            $script:Starts++
            if ($script:Starts -eq 1) { $held = [IO.File]::Open($Python, 'Open', 'Read', 'None') }
            if ($script:Starts -eq 4) { $start.Arguments = '-c "raise SystemExit(3)"' }
            Write-Host "START $script:Starts"
            try { [Diagnostics.Process]::Start($start) } finally { if ($held) { $held.Dispose() } } }
"""))
        code, said = self.install(package=package, shortcut=False)
        self.assertEqual((code, "START 5" in said, "START 6" in said), (0, True, False), said)
        self.assertClean()
        self.assertWorks("9.9.9")

    # Every step from the first change on goes through Use-File. In these tests the Nth one is where something happens.
    STEP = """function Use-File([string]$UseName, [scriptblock]$UseWork, [int]$UseLimit = 60) {
    if ($script:Counting -and ++$script:Steps -eq [int]$env:BUDDY_TEST_STEP) {
        Write-Host "STEP $UseName"
        if ($env:BUDDY_TEST_STOP) { [Environment]::Exit(99) }
        $script:Until = [DateTime]::UtcNow.AddSeconds([double]$(if ($env:HOLD_SECONDS) { $env:HOLD_SECONDS } else { "0.9" }))
        $file = $UseName
        if ([IO.Directory]::Exists($file)) { $file = [IO.Directory]::GetFiles($file, '*', 'AllDirectories') | Select-Object -First 1 }
        try { $script:Holder = [IO.File]::Open($file, 'Open', 'Read', 'None') } catch { }
    }
    $UseInner = $UseWork
    $UseWork = {
        if ($script:Holder -and [DateTime]::UtcNow -ge $script:Until) { $script:Holder.Dispose(); $script:Holder = $null }
        & $UseInner
    }
"""

    def at_each_step(self, package, stop, check, prepare=lambda home: None, swap="    Invoke-Swap\n    $swapped = $true\n", every=9):
        """Install into a folder of its own for each step, with the installer stopped there or the file held there."""
        strict = "Set-StrictMode -Version 2.0\n"
        self.with_script(
            package, ("function Use-File([string]$UseName, [scriptblock]$UseWork, [int]$UseLimit = 60) {\n", self.STEP),
            (swap, f"    $script:Counting = $true\n{swap}    $script:Counting = $false\n"),
            (strict, strict + "$script:Counting = $false; $script:Steps = 0; $script:Holder = $null\n"))
        every = 1 if os.environ.get("BUDDY_EVERY_STEP") else every  # all of them take half an hour

        def one(number):
            case = type(self)("runTest")
            case.dir = Path(tempfile.mkdtemp(dir=S.top, prefix="s"))
            case.home, case.links = case.dir / "Prog ü", case.dir / "links"
            try:
                shutil.copytree(self.home, case.home)
                prepare(case.home)
                env = {**S.env, "BUDDY_TEST_STEP": str(number * every), "BUDDY_TEST_STOP": "1" if stop else ""}
                code, said = case.install(package=package, shortcut=False, env=env)
                found = re.search(r"STEP (.*?) (?:Buddy|Waiting|Nothing|The |$)", said + " ")
                check(case, code, said) if found or not stop else None
                return "" if found else "end"
            except Exception as error:
                return f"step {number * every}: {type(error).__name__}: {error}\n{said[-700:]}"
            finally:
                case.remove()

        first, results, steps = 1, [], 0
        with ThreadPoolExecutor(6) as pool:
            while "end" not in results:
                self.assertLess(first, 900)
                results = list(pool.map(one, range(first, first + 6)))
                self.assertEqual("\n".join(item for item in results if item not in ("", "end")), "")
                first += 6
                steps += results.count("")
        self.assertGreater(steps, 3)

    maxDiff = None

    def runTest(self):
        pass

    def installed(self, case):
        """What must be there at every moment: a launcher, a Python for it, and a valid current.json for a version that can be used."""
        spec = importlib.util.spec_from_file_location("installed_launcher", case.home / "launcher" / "launcher.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        state = module.read_state(case.home)
        self.assertIsNotNone(state)
        self.assertIsNone(module.problem_with(case.home, state["version"], state["sha256"]))
        case.assertWorks(module.read_record(case.home, state["version"])["id"].split("-")[0])
        return state

    def test_stopped_at_each_step(self):
        package = self.other_package(python=True)
        again = self.other_package("9.9.8", python=True)

        def check(case, code, said):
            self.assertEqual(code, 99, said)
            self.installed(case)
            code, said = case.install(package=again, shortcut=False)
            self.assertEqual((code, "so this was kept" in said), (0, False), said)
            case.assertClean()
            case.assertWorks("9.9.8")
        self.at_each_step(package, True, check)

    def test_a_file_held_at_each_step(self):
        def check(case, code, said):
            self.assertEqual(code, 0, said)
            case.assertClean()
            case.assertWorks("9.9.9")
        self.at_each_step(self.other_package(python=True), False, check)

    def cannot_be_added(self):
        package = self.other_package(python=True)
        path = package / "files" / "launcher" / "launcher.py"
        replace(path, b"raise SystemExit('no luck')")
        manifest = (package / "manifest.json").read_text("utf-8")
        item = next(item for item in S.manifest["files"] if item["path"] == "files/launcher/launcher.py")
        replace(package / "manifest.json", manifest.replace(item["sha256"], sha256(path)).encode())
        return package

    def test_a_file_held_at_each_step_of_putting_back(self):
        selection = (self.home / "current.json").read_bytes()

        def check(case, code, said):
            self.assertEqual((code, "no luck" in said, "Nothing was changed" in said, "could not be put back" in said), (1, True, True, False), said)
            case.assertClean()
            case.assertWorks()
            self.assertEqual((case.home / "current.json").read_bytes(), selection)
            self.installed(case)
        self.at_each_step(self.cannot_be_added(), False, check)

    @staticmethod
    def interrupted(home, how):
        """What an installer leaves that was killed in the middle of the change."""
        previous = home / "previous"
        previous.mkdir()
        shutil.copy(home / "current.json", previous)
        shutil.copytree(home / "launcher", previous / "launcher")
        (home / "launcher" / "new.txt").write_text("new")
        (home / "current.json").write_text("{}")
        for part in ("python", "chromium"):
            if how.startswith("older") and how != f"older, no {part}" or how == "another python" and part == "python":
                shutil.copytree(home / part, home / "new")
                (home / part).rename(previous / part)
                (home / "new").rename(home / part)
                (home / part / "new.txt").write_text("new")
        if how.startswith("older"):
            (previous / "moved").touch()  # it was always empty
        else:
            (previous / "change").write_text({"empty list": "", "half a list": "Not there before:\npython\nchromium\nE",
                                              "damaged list": "\0" * 40}.get(how, "Not there before:\nEnd"), newline="\n")

    INTERRUPTED = ("another python", "the same python", "empty list", "half a list", "damaged list", "older", "older, no chromium",
                   "older, no python")

    def put_back(self, case, selection, text):
        """The version from before is whole again, whatever failed after that."""
        case.assertClean()
        case.assertWorks()
        self.assertEqual((case.home / "current.json").read_bytes(), selection)
        self.assertTrue(any((case.home / "chromium").rglob("chrome.exe")))
        self.assertEqual([path.name for path in case.home.glob("*/new.txt")], [], text)

    def test_the_way_back_deletes_only_what_is_certainly_new(self):
        broken, selection = self.other_package(broken=True), (self.home / "current.json").read_bytes()
        for how in self.INTERRUPTED:
            with self.subTest(how):
                self.interrupted(self.home, how)
                code, text = self.install(package=broken, shortcut=False)
                self.assertEqual((code, "Putting the previous version back" in text), (1, True), text)
                self.assertEqual("so this was kept" in text, "list" in how or "no " in how, text)
                self.put_back(self, selection, text)

    def test_the_way_back_stopped_at_each_step(self):
        """And then run again, by an installer whose own version does not start either."""
        selection, undo = (self.home / "current.json").read_bytes(), "        Undo-Swap\n    }\n    Remove-Tree $Staging\n"
        again = self.other_package("9.9.8", broken=True)

        def check(case, code, said):
            self.assertEqual(code, 99, said)
            self.put_back(case, selection, case.install(package=again, shortcut=False)[1])
        for how in ("another python", "empty list", "older", "older, no chromium"):
            with self.subTest(how):
                shutil.rmtree(self.dir / "p9.9.9", ignore_errors=True)
                self.at_each_step(self.other_package(broken=True), True, check, lambda home: self.interrupted(home, how), undo, every=4)

    def test_running_buddy(self):
        package = self.other_package()
        with subprocess.Popen([self.home / "python" / "pythonw.exe", "-c", "import time; time.sleep(120)"],
                              creationflags=NO_WINDOW) as running:
            try:
                code, text = self.install(package=package, shortcut=False)
                self.assertEqual((code, "Buddy is still running" in text), (1, True), text)
                self.assertIsNone(running.poll())
                self.assertWorks()
                code, text = self.install("-StopBuddy", package=package, shortcut=False)
                self.assertEqual(code, 0, text)
                self.assertIsNotNone(running.wait(10))
            finally:
                running.kill()
        self.assertWorks("9.9.9")

    def test_package_without_browser(self):
        code, text = build(self.dir / "out", "-SkipChromium")
        self.assertEqual(code, 0, text)
        with zipfile.ZipFile(next((self.dir / "out").glob("*.zip"))) as archive:
            archive.extractall(self.dir / "u")
        package = next((self.dir / "u").iterdir())
        code, text = self.install(package=package, shortcut=False)
        self.assertEqual((code, "-AllowNoBrowser" in text), (1, True), text)
        local, env = self.local_with_chrome()
        code, text = self.install("-AllowNoBrowser", package=package, shortcut=False, env=env)
        self.assertEqual(code, 0, text)
        self.assertFalse((self.home / "chromium").exists())
        self.assertIn('channel = "chrome"', (local / "Buddy" / "config.toml").read_text("utf-8"))

    def local_with_chrome(self):
        local = self.dir / "local"
        chrome = local / "Google" / "Chrome" / "Application" / "chrome.exe"
        chrome.parent.mkdir(parents=True)
        shutil.copy(BASE / "pythonw.exe", chrome)  # only looked at, never started
        return local, {**S.env, "LOCALAPPDATA": str(local)}

    def test_installed_chrome_is_chosen_only_while_there_are_no_settings(self):
        local, env = self.local_with_chrome()
        settings = local / "Buddy" / "config.toml"
        code, text = self.install("-UseChrome", shortcut=False, env=env)
        self.assertEqual((code, "will use the installed Chrome" in text), (0, True), text)
        self.assertIn('channel = "chrome"', settings.read_text("utf-8"))
        settings.write_text("workers = 3\n")
        code, text = self.install("-UseChrome", shortcut=False, env=env)
        self.assertEqual((code, "Your settings were not changed" in text), (0, True), text)
        self.assertEqual(settings.read_text("utf-8"), "workers = 3\n")


class AccountTests(Case):
    """Only with -WhatIf: nothing here may change this PC."""

    def show(self, *arguments):
        script = ROOT / "scripts" / "setup_account.ps1"
        return powershell(script, "-WhatIf", "-AccountName", "BuddyTestOnly", "-TaskName", "BuddyTestOnly",
                          "-InstallDir", self.home, *arguments)

    def setUp(self):
        super().setUp()
        (self.home / "python").mkdir(parents=True)
        (self.home / "launcher").mkdir()
        for name in ("python/pythonw.exe", "launcher/launcher.py", "current.json"):
            (self.home / name).write_bytes(b"")
        self.work = self.dir / "Wörk & folder"
        self.work.mkdir()

    def test_plan_is_printed_and_nothing_changes(self):
        before = subprocess.run(["icacls", str(self.work)], capture_output=True).stdout
        code, text = self.show("-Folder", self.work)
        self.assertEqual(code, 0, text)
        for part in ("1. Make the local standard account BuddyTestOnly", "Log on as a batch job", "read and start programs in",
                     "where versions of Buddy's own code are", "which names the version to start",
                     "read, change and delete everything in", "Make the start-up task 'BuddyTestOnly'",
                     "Nothing was changed, because of -WhatIf"):
            self.assertIn(part, text)
        self.assertEqual(subprocess.run(["icacls", str(self.work)], capture_output=True).stdout, before)
        self.assertNotEqual(subprocess.run(["net", "user", "BuddyTestOnly"], capture_output=True).returncode, 0)
        self.assertNotEqual(subprocess.run(["schtasks", "/query", "/tn", "BuddyTestOnly"], capture_output=True).returncode, 0)
        code, text = self.show("-Undo", "-Folder", self.work)
        self.assertEqual((code, "nothing to undo" in text), (0, True), text)

    def test_dangerous_folders_are_refused(self):
        for folder in ("C:\\", os.environ["SystemRoot"], os.environ["ProgramFiles"] + "\\Common Files",
                       os.environ["USERPROFILE"], Path(os.environ["USERPROFILE"]).parent, self.home, self.dir,
                       self.dir / "missing"):
            with self.subTest(str(folder)):
                code, text = self.show("-Folder", folder)
                self.assertEqual(code, 1, text)
                self.assertNotIn("These changes will be made", text)
        self.assertEqual(self.show()[0], 1)


class DownloadTests(unittest.TestCase):
    """Save-Url of the build script, against a server on this PC that does not always behave."""

    BODY = b"PK" + bytes(range(256)) * 40

    @classmethod
    def setUpClass(cls):
        body, right = cls.BODY, base64.b64encode(hashlib.md5(cls.BODY).digest()).decode()

        class Answer(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                name = self.path.strip("/")
                if name in ("forward", "elsewhere"):
                    self.send_response(307)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/{'good' if name == 'forward' else 'other'}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                sent = b"" if name == "empty" else body[:100] if name == "cut" else body
                self.send_response(404 if name == "missing" else 200)
                self.send_header("Content-Length", str(len(body) if name == "cut" else len(sent)))
                self.send_header("x-goog-hash", f"crc32c=AAAAAA==,md5={'A' * 22 + '==' if name == 'damaged' else right}")
                self.end_headers()
                self.wfile.write(sent)

        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Answer)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(cls.server.shutdown)

    def test_only_complete_files_from_expected_places_are_kept(self):
        folder = Path(tempfile.mkdtemp(prefix="buddy-download-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        base = f"http://127.0.0.1:{self.server.server_port}"
        script = folder / "try.ps1"
        script.write_text(f"""
$ErrorActionPreference = 'Stop'
$tree = [Management.Automation.Language.Parser]::ParseFile('{ROOT / "scripts" / "build_bundle.ps1"}', [ref]$null, [ref]$null)
$made = $tree.Find({{ param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Save-Url' }}, $true)
. ([scriptblock]::Create($made.Extent.Text))
foreach ($name in 'good', 'forward', 'elsewhere', 'empty', 'cut', 'damaged', 'missing') {{
    try {{ Save-Url ([Uri]"{base}/$name") "{folder}\\$name.bin" '{base}/good'; "$name=saved" }} catch {{ "$name=refused" }}
}}
""", "utf-8-sig")
        child = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                               capture_output=True, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW, timeout=120)
        found = dict(line.split("=") for line in child.stdout.decode("oem", "replace").split())
        self.assertEqual(found, {"good": "saved", "forward": "saved", "elsewhere": "refused", "empty": "refused",
                                 "cut": "refused", "damaged": "refused", "missing": "refused"}, child.stderr)
        self.assertEqual((folder / "good.bin").read_bytes(), self.BODY)
        self.assertEqual((folder / "forward.bin").read_bytes(), self.BODY)


class ScriptTests(unittest.TestCase):
    def test_scripts_are_plain_ascii(self):
        # Windows PowerShell reads other files in the PC's own code page.
        for path in (ROOT / "scripts").glob("*.ps1"):
            path.read_bytes().decode("ascii")

    def test_only_the_build_script_uses_the_network(self):
        for name in ("install.ps1", "uninstall.ps1", "setup_account.ps1"):
            text = (ROOT / "scripts" / name).read_text("ascii")
            self.assertNotRegex(text, r"(?i)Invoke-WebRequest|Invoke-RestMethod|WebClient|curl|Start-BitsTransfer")


if __name__ == "__main__":
    unittest.main()
