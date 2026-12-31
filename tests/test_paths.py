"""paths.py: the check that every file tool relies on. Uses real junctions, short names and streams."""

from __future__ import annotations

import _winapi
import ctypes
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest import mock

from buddy import paths
from buddy.config import Api, Browser, Config, Files, Web
from buddy.paths import ABSENT, PathError, PathGuard, content_state, entry_state


def temp_folder(test: unittest.TestCase, prefix: str) -> Path:
    """A real, resolved temp folder. Virus scanners hold on to files for a moment, so removal tries again."""
    folder = Path(os.path.realpath(tempfile.mkdtemp(prefix=prefix)))

    def remove() -> None:
        limit = time.monotonic() + 10
        while True:
            try:
                return paths.remove_entry(folder)
            except OSError:
                if time.monotonic() > limit:
                    raise
                time.sleep(0.05)

    test.addCleanup(remove)
    return folder


def junction(target: Path, link: Path) -> None:
    _winapi.CreateJunction(str(target), str(link))


def symlink(target: str, link: Path, folder: bool = False) -> bool:
    try:
        os.symlink(target, link, target_is_directory=folder)
    except OSError:
        return False
    return True


def short_name(path: Path) -> str:
    buffer = ctypes.create_unicode_buffer(1024)
    ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, 1024)
    return buffer.value


class PathCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temp_folder(self, "buddy paths ")
        self.work = self.root / "work"
        self.data = self.work / "Buddy Data Folder"  # inside the allowed folder on purpose
        self.outside = self.root / "outside"
        for folder in (self.work, self.data, self.outside):
            folder.mkdir()
        (self.outside / "secret.txt").write_text("secret", encoding="utf-8")
        (self.data / "buddy.db").write_text("database", encoding="utf-8")
        self.config = Config(path=self.work / "config.toml", data_dir=self.data, files=Files(allowed=[self.work]))
        self.guard = PathGuard(self.config, self.work)

    def refused(self, raw: str, words: str = "") -> None:
        with self.assertRaises(PathError, msg=raw) as caught:
            self.guard.resolve(raw)
        self.assertIn(words, str(caught.exception))


class NamesTest(PathCase):
    def test_accepts_ordinary_spellings(self) -> None:
        expected = self.work / "sub" / "a.txt"
        for raw in ("sub/a.txt", r"sub\a.txt", r".\sub\..\sub\a.txt", str(expected), "\\\\?\\" + str(expected),
                    "\\\\.\\" + str(expected), "\\??\\" + str(expected)):
            self.assertEqual(self.guard.resolve(raw), expected, raw)

    def test_refuses_spellings_that_windows_reinterprets(self) -> None:
        for raw in ("", "  ", "C:a.txt", r"\a.txt", "/etc/passwd", "a.txt.", "a.txt ", "sub./a.txt", "sub /a.txt",
                    "a.txt:hidden", "a.txt::$DATA", "sub:x:$INDEX_ALLOCATION/a", "NUL", "con.txt", "sub/COM1",
                    "lpt9.log", "aux .txt", "COM\u00b9", "CONIN$", "a\x00b", "a\nb", "a?b", "a*b", 'a"b', "a|b",
                    r"\\.\PhysicalDrive0", r"\\.\pipe\x", r"\\?\GLOBALROOT\Device\Null", r"\\?\Volume{0}\x",
                    r"\\server", r"\\?\UNC\server"):
            self.refused(raw)

    def test_refuses_outside_and_parent_folders(self) -> None:
        for raw in ("..", "../outside/secret.txt", str(self.outside), "sub/../../outside", "C:\\", "C:/Windows",
                    str(self.root), str(self.work) + "x"):
            self.refused(raw, "outside the allowed folders")

    def test_network_paths_are_refused_without_contacting_them(self) -> None:
        with mock.patch.object(paths, "real_path", side_effect=AssertionError("touched the network")):
            for raw in (r"\\localhost\c$\Windows", "//127.0.0.1/share/x", r"\\?\UNC\localhost\c$\x"):
                self.refused(raw, "network path")

    def test_case_and_turkish_letters(self) -> None:
        (self.work / "\u0130\u015f \u0131\u011f\u00c7.txt").write_text("x", encoding="utf-8")
        self.assertEqual(self.guard.resolve(str(self.work).upper() + "\\\u0130\u015f \u0131\u011f\u00c7.TXT").name,
                         "\u0130\u015f \u0131\u011f\u00c7.txt")
        self.assertFalse(paths.same_path("\u0130", "i"))
        self.assertTrue(paths.same_path("\u011e", "\u011f"))

    def test_path_without_measure_is_refused_quickly(self) -> None:
        started = time.monotonic()
        for raw in ("a/" * 50_000 + "b", "../" * 50_000, "a" * 100_000):
            self.refused(raw, "too long")
        self.assertLess(time.monotonic() - started, 20)

    def test_long_paths(self) -> None:
        raw = "\\".join(["x" * 60] * 6) + "\\a.txt"
        path = self.guard.resolve(raw)
        self.assertGreater(len(str(path)), 300)
        self.guard.write(path, b"deep", ABSENT)
        self.assertEqual(self.guard.read(path, 100), b"deep")
        paths.remove_entry(self.work / ("x" * 60))


class DeniedTest(PathCase):
    def test_own_files_are_denied_in_every_spelling(self) -> None:
        (self.work / "config.toml").write_text("", encoding="utf-8")
        name = str(self.data)
        for raw in (name, name + r"\buddy.db", name.upper() + r"\BUDDY.DB", name.lower(), "\\\\?\\" + name,
                    name + r"\new.txt", "config.toml", "CONFIG.TOML", str(Path(paths.__file__)),
                    str(Path(paths.__file__).parent / "new.py"), str(Path(paths.__file__).parents[1] / "json.py"),
                    str(Path(sys.prefix) / "Lib" / "json.py")):
            self.refused(raw, "off limits")

    def test_short_name_of_data_folder(self) -> None:
        short = short_name(self.data)
        if "~" not in Path(short).name:
            self.skipTest("this disk has no short names")
        self.refused(short + r"\buddy.db", "off limits")
        self.refused(short + r"\new.txt", "off limits")
        self.refused(str(self.work / Path(short).name / "buddy.db"), "off limits")

    def test_denied_folder_secrets_and_missing_data_folder(self) -> None:
        config = Config(path=self.root / "c.toml", data_dir=self.work / "later",
                        api=Api(key_file=self.work / "key.txt"),
                        files=Files(allowed=[self.work], denied=[self.work / "private"]))
        guard = PathGuard(config, self.work)
        for raw in ("later", "LATER/x", "key.txt", "private/deep/x"):
            self.assertIn("off limits", guard.refusal(raw) or "", raw)
        self.assertIsNone(guard.refusal("laterx"))

    def test_nothing_allowed_means_nothing_works(self) -> None:
        guard = PathGuard(Config(path=self.root / "c.toml", data_dir=self.data), self.work)
        self.assertIn("outside", guard.refusal("a.txt") or "")

    def test_hard_link_to_own_file(self) -> None:
        os.link(self.data / "buddy.db", self.work / "innocent.txt")
        with self.assertRaisesRegex(PathError, "another name"):
            self.guard.open_read(self.guard.resolve("innocent.txt"))
        (self.work / "one.txt").write_text("x", encoding="utf-8")
        os.link(self.work / "one.txt", self.work / "two.txt")
        self.assertEqual(self.guard.read(self.guard.resolve("two.txt"), 10), b"x")

    def test_hard_link_outside_is_ordinary_but_unknown_names_are_refused(self) -> None:
        # Package managers link files from a cache outside the project, so this alone is no reason to refuse.
        os.link(self.outside / "secret.txt", self.work / "package.js")
        path = self.guard.resolve("package.js")
        self.assertEqual(self.guard.read(path, 10), b"secret")
        with mock.patch.object(paths._kernel32, "FindFirstFileNameW", return_value=None):
            with self.assertRaisesRegex(PathError, "other names"):
                self.guard.read(path, 10)
        # Writing never reaches the other name.
        self.guard.write(path, b"mine", content_state(b"secret"))
        self.assertEqual((self.outside / "secret.txt").read_bytes(), b"secret")


class OwnCodeTest(PathCase):
    """The running code is off limits, and a copy of it in the workshop is an ordinary folder."""

    def guard_running_from(self, package: Path, workspace: Path) -> PathGuard:
        config = Config(path=self.root / "c.toml", data_dir=self.root / "data", files=Files(allowed=[workspace]))
        with mock.patch.object(paths, "__file__", str(package / "paths.py")):
            return PathGuard(config, workspace)

    def test_copy_in_the_workshop_can_be_edited(self) -> None:
        for raw in ("buddy-workshop/ab12/buddy/paths.py", "buddy-workshop/ab12/tests/test_paths.py",
                    "buddy-workshop/ab12/launcher/launcher.py", "buddy/paths.py", "versions/x/buddy/a.py"):
            path = self.guard.resolve(raw)
            self.guard.write(path, b"new", ABSENT)
            self.assertEqual(self.guard.read(path, 10), b"new")

    def test_workspace_that_is_the_source_folder(self) -> None:
        guard = self.guard_running_from(self.work / "buddy", self.work)
        for raw in (".", "buddy/paths.py", "json.py", "tests/test_x.py", "launcher/launcher.py",
                    "buddy-workshop/../json.py", "buddy-workshopx/a.py"):
            self.assertIn("off limits", guard.refusal(raw) or "", raw)
        self.assertIsNone(guard.refusal("BUDDY-WORKSHOP/ab12/buddy/paths.py"))
        (self.work / "buddy").mkdir()
        (self.work / "buddy-workshop").mkdir()
        junction(self.work / "buddy", self.work / "buddy-workshop" / "way-in")
        self.assertIn("off limits", guard.refusal("buddy-workshop/way-in/paths.py") or "")
        self.assertIsNone(PathGuard.from_plain(guard.to_plain()).refusal("buddy-workshop/ab12/x.py"))
        self.assertIsNotNone(PathGuard.from_plain(guard.to_plain()).refusal("json.py"))

    def test_installed_layout(self) -> None:
        guard = self.guard_running_from(self.work / "app" / "versions" / "v1" / "buddy", self.work)
        for raw in ("app/versions/v1/buddy/loop.py", "app/versions/v1/json.py", "app/versions/v2/buddy/loop.py",
                    "app/versions/current.json", "app/launcher/launcher.py"):
            self.assertIn("off limits", guard.refusal(raw) or "", raw)
        self.assertIsNone(guard.refusal("buddy-workshop/v1/buddy/loop.py"))
        # Everything of an install: what the launcher starts, and what the installer keeps beside it.
        for raw in ("app", "app/python/python.exe", "app/chromium/chrome.exe", "app/staging/x", "app/previous/x",
                    "app/current.json", "app/anything"):
            self.assertIn("off limits", guard.refusal(raw) or "", raw)
        self.assertIsNone(guard.refusal("app2/x"))
        (self.work / "app" / "versions" / "v1").mkdir(parents=True)
        with self.assertRaisesRegex(PathError, "off limits"):
            guard.check_removable(self.work / "app")


    def test_workspace_inside_the_install_folder(self) -> None:
        guard = self.guard_running_from(self.work / "versions" / "v1" / "buddy", self.work)
        for raw in ("python/x.dll", "versions/v2/x", "launcher/launcher.py", "current.json", "x.txt"):
            self.assertIn("off limits", guard.refusal(raw) or "", raw)
        self.assertIsNone(guard.refusal("buddy-workshop/ab12/versions/x.py"))

    def test_trust_files_and_browser(self) -> None:
        browser = self.work / "browser"
        config = Config(path=self.root / "c.toml", data_dir=self.root / "data", files=Files(allowed=[self.work]),
                        api=Api(ca_file=self.work / "ca.pem"), browser=Browser(executable=browser / "chrome.exe"),
                        web=Web(tls_cert=self.work / "cert.pem", tls_key=self.work / "key.pem"))
        guard = PathGuard(config, self.work)
        for raw in ("ca.pem", "cert.pem", "key.pem", "browser/chrome.exe", "browser/version.dll"):
            self.assertIn("off limits", guard.refusal(raw) or "", raw)
        # A program lying directly in the workspace must not close the whole workspace.
        guard = PathGuard(replace(config, browser=Browser(executable=self.work / "chrome.exe")), self.work)
        self.assertIn("off limits", guard.refusal("chrome.exe") or "")
        self.assertIsNone(guard.refusal("a.txt"))


class LinkTest(PathCase):
    def test_junctions_are_followed_before_the_check(self) -> None:
        junction(self.outside, self.work / "out")
        junction(self.data, self.work / "own")
        (self.work / "real").mkdir()
        junction(self.work / "real", self.work / "inner")
        junction(self.work / "out", self.work / "twice")
        for raw in ("out", "out/secret.txt", "out/new/file.txt", "twice/secret.txt"):
            self.refused(raw, "outside the allowed folders")
        self.refused("own/buddy.db", "off limits")
        self.assertEqual(self.guard.resolve("inner/new.txt"), self.work / "real" / "new.txt")

    def test_link_itself_can_be_named(self) -> None:
        junction(self.outside, self.work / "out")
        path = self.guard.resolve("OUT", follow_last=False)
        self.assertEqual(path, self.work / "out")
        self.guard.check_removable(path)
        with self.assertRaises(PathError):
            self.guard.resolve("out/secret.txt", follow_last=False)

    def test_dangling_junction_is_refused(self) -> None:
        gone = self.root / "gone"
        gone.mkdir()
        junction(gone, self.work / "dangling")
        gone.rmdir()
        self.refused("dangling", "does not exist")
        self.refused("dangling/x.txt", "does not exist")

    def test_allowed_folder_may_itself_be_a_junction(self) -> None:
        junction(self.work, self.root / "alias")
        config = Config(path=self.root / "c.toml", data_dir=self.root / "alias" / self.data.name,
                        files=Files(allowed=[self.root / "alias"]))
        guard = PathGuard(config, self.root / "alias")
        self.assertEqual(guard.resolve("a.txt"), self.work / "a.txt")
        self.assertIn("off limits", guard.refusal(str(self.data / "buddy.db")) or "")

    def test_symlinks(self) -> None:
        if not symlink(str(self.outside / "secret.txt"), self.work / "link.txt"):
            self.skipTest("this account may not create symbolic links")
        self.refused("link.txt", "outside the allowed folders")
        symlink(str(self.outside / "none.txt"), self.work / "dangling.txt")
        self.refused("dangling.txt", "does not exist")
        symlink(r"\\localhost\share\x", self.work / "remote.txt")
        self.refused("remote.txt", "another machine")

    def test_symlink_to_another_machine_is_not_followed(self) -> None:
        # The same check without the right to create a symbolic link.
        real_lstat, link = os.lstat, paths.long_form(self.work / "remote")

        def lstat(path: str) -> object:
            if path == link:
                return mock.Mock(st_reparse_tag=stat.IO_REPARSE_TAG_SYMLINK)
            return real_lstat(path)

        for target in (r"\\server\share", r"\\?\UNC\server\share", "//server/share"):
            with mock.patch.object(paths.os, "lstat", lstat), \
                    mock.patch.object(paths.os, "readlink", return_value=target):
                self.refused("remote/file.txt", "another machine")


class ListTest(PathCase):
    def test_entries(self) -> None:
        (self.work / "a.txt").write_bytes(b"12345")
        junction(self.outside, self.work / "out")
        found = {entry.name: entry for entry in paths.folder_entries(self.work)}
        self.assertEqual(set(found), {self.data.name, "a.txt", "out"})
        self.assertEqual((found["a.txt"].size, found["a.txt"].is_folder, found["a.txt"].is_link), (5, False, False))
        self.assertAlmostEqual(found["a.txt"].modified, (self.work / "a.txt").stat().st_mtime, places=3)
        self.assertTrue(found["out"].is_link)
        self.assertTrue(found[self.data.name].is_folder)

    def test_many_entries_with_long_names(self) -> None:
        folder = self.work / "many"
        folder.mkdir()
        names = {f"{number:04}{'\u015f' * 150}" for number in range(700)}
        for name in names:  # the long form, because the temporary folder alone may be half of the usual 260 characters
            Path(paths.long_form(folder / name)).touch()
        self.assertEqual({entry.name for entry in paths.folder_entries(folder)}, names)

    def test_listing_can_be_stopped(self) -> None:
        for number in range(700):
            Path(paths.long_form(self.work / f"{number:04}{'x' * 100}")).touch()
        asked: list[int] = []

        def stopped() -> bool:
            asked.append(1)
            return len(asked) > 1

        with self.assertRaisesRegex(PathError, "stopped"):
            paths.folder_entries(self.work, stopped)

    def test_swapped_folder_is_not_listed(self) -> None:
        folder = self.work / "folder"
        folder.mkdir()
        path = self.guard.resolve("folder")
        folder.rmdir()
        junction(self.outside, folder)
        with self.assertRaisesRegex(PathError, "changed after it was checked"):
            paths.folder_entries(path)

    def test_folder_turned_into_a_junction_while_it_is_listed(self) -> None:
        folder = self.work / "folder"
        folder.mkdir()
        check = paths._require_name

        def swap(handle: int, path: Path) -> None:
            check(handle, path)
            folder.rename(self.work / "moved")
            junction(self.outside, folder)

        with mock.patch.object(paths, "_require_name", swap):
            self.assertEqual(paths.folder_entries(folder), [])


class ReadWriteTest(PathCase):
    def test_write_creates_folders_and_replaces(self) -> None:
        path = self.guard.resolve("new/deep/a.txt")
        self.guard.write(path, b"one", ABSENT)
        self.guard.write(path, b"two", content_state(b"one"))
        self.assertEqual(path.read_bytes(), b"two")
        self.assertEqual(os.listdir(path.parent), ["a.txt"])

    def test_write_refuses_a_changed_file(self) -> None:
        path = self.guard.resolve("a.txt")
        path.write_bytes(b"theirs")
        for expected in (ABSENT, content_state(b"mine")):
            with self.assertRaisesRegex(PathError, "changed"):
                self.guard.write(path, b"new", expected)
        self.assertEqual(path.read_bytes(), b"theirs")
        path.unlink()
        with self.assertRaisesRegex(PathError, "changed"):
            self.guard.write(path, b"new", content_state(b"theirs"))
        self.assertEqual([p.name for p in self.work.iterdir()], [self.data.name])

    def test_folder_swapped_for_a_junction_after_the_check(self) -> None:
        folder = self.work / "folder"
        folder.mkdir()
        (folder / "secret.txt").write_text("fine", encoding="utf-8")
        path = self.guard.resolve("folder/secret.txt")
        (folder / "secret.txt").unlink()
        folder.rmdir()
        junction(self.outside, folder)
        with self.assertRaisesRegex(PathError, "changed after it was checked"):
            self.guard.open_read(path)
        with self.assertRaisesRegex(PathError, "changed after it was checked"):
            self.guard.write(path, b"x", content_state(b"secret"))
        with self.assertRaisesRegex(PathError, "changed after it was checked"):
            self.guard.write(folder / "new" / "x.txt", b"x", ABSENT)
        with self.assertRaisesRegex(PathError, "changed after it was checked"):
            self.guard.move(path, self.work / "taken.txt", entry_state(path))
        self.assertEqual(os.listdir(self.outside), ["secret.txt"])
        self.assertEqual((self.outside / "secret.txt").read_text(encoding="utf-8"), "secret")

    def test_folder_cannot_be_swapped_during_a_write(self) -> None:
        folder = self.work / "a" / "b"
        folder.mkdir(parents=True)
        with paths._held_folder(folder, create=False):
            for name in (folder, folder.parent):
                with self.assertRaises(OSError):
                    os.rename(name, self.work / "elsewhere")
        os.rename(folder.parent, self.work / "elsewhere")

    def test_attributes_and_access_list_are_kept(self) -> None:
        path = self.work / "a.txt"
        path.write_bytes(b"old")
        subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{os.environ['USERNAME']}:F"],
                       check=True, capture_output=True)
        subprocess.run(["attrib", "+h", str(path)], check=True)
        before = subprocess.run(["icacls", str(path)], capture_output=True).stdout
        created = path.stat().st_birthtime_ns
        self.guard.write(path, b"new", content_state(b"old"))
        self.assertEqual(path.read_bytes(), b"new")
        self.assertEqual(subprocess.run(["icacls", str(path)], capture_output=True).stdout, before)
        self.assertTrue(path.stat().st_file_attributes & stat.FILE_ATTRIBUTE_HIDDEN)
        self.assertEqual(path.stat().st_birthtime_ns, created)

    def test_read_only_and_busy_files(self) -> None:
        path = self.work / "a.txt"
        path.write_bytes(b"old")
        with open(path, "ab"):
            with self.assertRaisesRegex(PathError, "another program"):
                self.guard.write(path, b"new", content_state(b"old"))
        path.chmod(stat.S_IREAD)
        with self.assertRaisesRegex(PathError, "read-only"):
            self.guard.write(path, b"new", content_state(b"old"))
        path.chmod(stat.S_IWRITE)
        self.assertEqual(path.read_bytes(), b"old")

    def test_disk_without_posix_rename(self) -> None:
        path = self.work / "a.txt"
        path.write_bytes(b"old")
        with mock.patch.object(paths, "_rename", return_value=False):
            self.guard.write(path, b"new", content_state(b"old"))
        self.assertEqual(path.read_bytes(), b"new")

    def test_readers_never_see_a_partial_file(self) -> None:
        path = self.work / "a.txt"
        versions = [bytes([65 + n]) * 200_000 for n in range(4)]
        path.write_bytes(versions[0])
        stop, bad = threading.Event(), []

        def read() -> None:
            while not stop.is_set():
                try:
                    data = self.guard.read(path, 1_000_000)
                except PathError as exc:
                    bad.append(str(exc))
                    return
                if data not in versions:
                    bad.append(data and len(data))

        thread = threading.Thread(target=read)
        thread.start()
        try:
            for n in range(40):
                self.guard.write(path, versions[(n + 1) % 4], content_state(versions[n % 4]))
        finally:
            stop.set()
            thread.join()
        self.assertEqual(bad, [])

    def test_read_limits_and_folders(self) -> None:
        (self.work / "a.txt").write_bytes(b"12345")
        with self.assertRaisesRegex(PathError, "too large"):
            self.guard.read(self.work / "a.txt", 4)
        self.assertIsNone(self.guard.read(self.work / "none.txt", 4))
        (self.work / "folder").mkdir()
        with self.assertRaisesRegex(PathError, "is a folder"):
            self.guard.read(self.work / "folder", 4)
        self.refused("a.txt/child", "")


class MoveTest(PathCase):
    def test_move_file_and_folder(self) -> None:
        (self.work / "a.txt").write_bytes(b"a")
        self.guard.move(self.work / "a.txt", self.work / "new" / "b.txt", entry_state(self.work / "a.txt"))
        self.assertEqual((self.work / "new" / "b.txt").read_bytes(), b"a")
        self.guard.move(self.work / "new", self.work / "moved", entry_state(self.work / "new"))
        self.assertTrue((self.work / "moved" / "b.txt").is_file())

    def test_move_never_overwrites_and_checks_state(self) -> None:
        for name in ("a.txt", "b.txt"):
            (self.work / name).write_text(name, encoding="utf-8")
        with self.assertRaisesRegex(PathError, "already has that name"):
            self.guard.move(self.work / "a.txt", self.work / "b.txt", entry_state(self.work / "a.txt"))
        seen = entry_state(self.work / "a.txt")
        (self.work / "a.txt").write_text("changed", encoding="utf-8")
        with self.assertRaisesRegex(PathError, "changed"):
            self.guard.move(self.work / "a.txt", self.work / "c.txt", seen)
        self.assertEqual((self.work / "b.txt").read_text(encoding="utf-8"), "b.txt")

    def test_protected_places_do_not_move_along(self) -> None:
        nested = self.work / "outer"
        nested.mkdir()
        config = Config(path=self.root / "c.toml", data_dir=nested / "data", files=Files(allowed=[self.work]))
        guard = PathGuard(config, self.work)
        for path in (nested, self.work):
            with self.assertRaises(PathError):
                guard.check_removable(path)

    def test_moving_a_junction_leaves_its_target(self) -> None:
        junction(self.outside, self.work / "out")
        path = self.guard.resolve("out", follow_last=False)
        self.guard.move(path, self.work / "renamed", entry_state(path))
        self.assertTrue(paths.is_link(self.work / "renamed"))
        self.assertTrue((self.outside / "secret.txt").is_file())

    def test_other_drive_copies_then_removes(self) -> None:
        folder = self.work / "folder"
        (folder / "deep").mkdir(parents=True)
        (folder / "deep" / "a.txt").write_bytes(b"a")
        (folder / "deep" / "a.txt").chmod(stat.S_IREAD)
        other = ctypes.WinError(17)
        with mock.patch.object(paths, "_rename_plain", side_effect=other):
            self.guard.move(folder, self.work / "copy", entry_state(folder))
            self.assertFalse(folder.exists())
            self.assertEqual((self.work / "copy" / "deep" / "a.txt").read_bytes(), b"a")
            (self.work / "copy" / "deep" / "a.txt").chmod(stat.S_IWRITE)
            junction(self.outside, self.work / "copy" / "out")
            with self.assertRaisesRegex(PathError, "links cannot be moved"):
                self.guard.move(self.work / "copy", self.work / "again", entry_state(self.work / "copy"))
        self.assertTrue((self.outside / "secret.txt").is_file())
        self.assertFalse((self.work / "again").exists())


class OtherDriveTest(PathCase):
    """Copying to another drive. The rename is made to fail the way it does between drives."""

    def setUp(self) -> None:
        super().setUp()
        rename = mock.patch.object(paths, "_rename_plain", side_effect=ctypes.WinError(17))
        rename.start()
        self.addCleanup(rename.stop)
        self.source = self.work / "big"
        self.source.mkdir()
        for name in ("a.bin", "b.bin", "c.bin"):
            (self.source / name).write_bytes(os.urandom(3_000_000))

    def move(self, stop: object = None) -> None:
        self.guard.move(self.source, self.work / "target", entry_state(self.source), stop)

    def assert_untouched(self) -> None:
        self.assertEqual(sorted(entry.name for entry in self.work.iterdir()), [self.data.name, "big"])
        self.assertEqual([entry.stat().st_size for entry in self.source.iterdir()], [3_000_000] * 3)

    def test_move(self) -> None:
        self.move()
        self.assertFalse(self.source.exists())
        self.assertEqual(len(list((self.work / "target").iterdir())), 3)
        self.assertEqual(sorted(entry.name for entry in self.work.iterdir()), [self.data.name, "target"])

    def test_cancel_at_any_moment_changes_nothing(self) -> None:
        count = 0
        for limit in range(1, 1000):
            calls = []

            def stop() -> str | None:
                calls.append(1)
                return "the task was stopped" if len(calls) >= limit else None

            try:
                self.move(stop)
                break
            except PathError as exc:
                self.assertIn("the task was stopped", str(exc))
                self.assert_untouched()
                count += 1
        self.assertGreater(count, 8)
        self.assertEqual(len(list((self.work / "target").iterdir())), 3)

    def streams(self, path: Path) -> dict[str, bytes]:
        found = {}
        for name in ("Zone.Identifier", "note"):
            try:
                with open(f"{path}:{name}", "rb") as file:
                    found[name] = file.read()
            except FileNotFoundError:
                pass
        return found

    def add_stream(self, path: Path, name: str, data: bytes) -> None:
        with open(f"{path}:{name}", "wb") as file:
            file.write(data)

    def test_alternate_streams_go_along(self) -> None:
        zone = b"[ZoneTransfer]\r\nZoneId=3\r\n"
        self.add_stream(self.source / "a.bin", "Zone.Identifier", zone)
        self.add_stream(self.source, "note", b"on a folder")
        self.add_stream(self.source / "b.bin", "note", b"n" * 2_500_000)
        times = [entry.stat().st_mtime_ns for entry in sorted(self.source.iterdir())]
        self.move()
        target = self.work / "target"
        self.assertEqual(self.streams(target / "a.bin"), {"Zone.Identifier": zone})
        self.assertEqual(self.streams(target / "b.bin"), {"note": b"n" * 2_500_000})
        self.assertEqual(self.streams(target), {"note": b"on a folder"})
        self.assertEqual([entry.stat().st_mtime_ns for entry in sorted(target.iterdir())], times)

    def test_single_file_with_a_stream(self) -> None:
        path = self.work / "one.txt"
        path.write_bytes(b"x")
        self.add_stream(path, "Zone.Identifier", b"zone")
        self.guard.move(path, self.work / "two.txt", entry_state(path))
        self.assertEqual(self.streams(self.work / "two.txt"), {"Zone.Identifier": b"zone"})

    def test_drive_that_cannot_hold_streams_keeps_the_original(self) -> None:
        self.add_stream(self.source / "a.bin", "Zone.Identifier", b"zone")
        failure = OSError(None, "The file name is not valid", None, 123)
        with mock.patch.object(paths, "_copy_stream", side_effect=failure, create=True):
            with self.assertRaisesRegex(PathError, "extra data"):
                self.move()
        self.assert_untouched()
        self.assertEqual(self.streams(self.source / "a.bin"), {"Zone.Identifier": b"zone"})

    def test_too_little_space(self) -> None:
        usage = mock.Mock(free=9_000_000)
        with mock.patch.object(paths.shutil, "disk_usage", return_value=usage), \
                mock.patch.object(paths, "_copy_file", side_effect=AssertionError("copied"), create=True):
            with self.assertRaisesRegex(PathError, "free"):
                self.move()
        self.assert_untouched()

    def test_source_that_changes_or_is_in_use(self) -> None:
        copy = paths._copy_file

        def change(source: Path, target: Path, stop: object) -> None:
            copy(source, target, stop)
            if source.name == "c.bin":
                (self.source / "a.bin").write_bytes(b"new")

        with mock.patch.object(paths, "_copy_file", change):
            with self.assertRaisesRegex(PathError, "changed while"):
                self.move()
        self.assertEqual((self.source / "a.bin").read_bytes(), b"new")
        self.assertFalse((self.work / "target").exists())
        with open(self.source / "b.bin", "rb"):
            with self.assertRaisesRegex(PathError, "in use"):
                self.move()
        self.assertEqual(sorted(entry.name for entry in self.work.iterdir()), [self.data.name, "big"])


class FileSizeTest(PathCase):
    def test_size_of_a_file_behind_a_junction_stays_unknown(self) -> None:
        folder = self.work / "d"
        folder.mkdir()
        (folder / "secret.txt").write_bytes(b"12345")
        self.assertEqual(self.guard.file_size(folder / "secret.txt"), 5)
        for path in (folder, folder / "none.txt", self.outside / "secret.txt", self.data / "buddy.db"):
            self.assertIsNone(self.guard.file_size(path))
        (folder / "secret.txt").unlink()
        folder.rmdir()
        junction(self.outside, folder)
        self.assertIsNone(self.guard.file_size(folder / "secret.txt"))


class PutBackTest(PathCase):
    def setUp(self) -> None:
        super().setUp()
        self.path = self.work / "a.txt"

    def overwrite(self, old: bytes, new: bytes) -> str:
        kept = paths.keep_copy(self.config, self.path, old, content_state(new), task_id="t")
        self.guard.write(self.path, new, content_state(self.path.read_bytes()))
        return kept

    def test_old_version_comes_back_and_can_be_undone(self) -> None:
        self.path.write_bytes(b"one")
        kept = self.overwrite(b"one", b"two")
        self.assertEqual(paths.put_back(self.config, kept), self.path)
        self.assertEqual(self.path.read_bytes(), b"one")
        self.assertEqual(paths.put_back(self.config, kept), self.path)  # twice does no harm
        newest = [place.name for place in (self.data / "trash").iterdir() if place.name != kept]
        self.assertEqual(len(newest), 1)
        paths.put_back(self.config, newest[0])
        self.assertEqual(self.path.read_bytes(), b"two")

    def test_file_that_changed_since_needs_a_second_yes(self) -> None:
        self.path.write_bytes(b"one")
        kept = self.overwrite(b"one", b"two")
        self.path.write_bytes(b"theirs")
        with self.assertRaisesRegex(paths.Changed, "changed after this step"):
            paths.put_back(self.config, kept)
        self.assertEqual(self.path.read_bytes(), b"theirs")
        paths.put_back(self.config, kept, force=True)
        self.assertEqual(self.path.read_bytes(), b"one")
        self.assertIn(b"theirs", [(place / "item/a.txt").read_bytes() for place in (self.data / "trash").iterdir()])
        self.path.unlink()
        with self.assertRaisesRegex(paths.Changed, "deleted after"):
            paths.put_back(self.config, kept)
        paths.put_back(self.config, kept, left=ABSENT)
        self.assertEqual(self.path.read_bytes(), b"one")

    def test_later_steps_of_the_same_task_do_not_count_as_a_change(self) -> None:
        self.path.write_bytes(b"one")
        kept = self.overwrite(b"one", b"two")
        self.overwrite(b"two", b"three")
        with self.assertRaises(paths.Changed):
            paths.put_back(self.config, kept)
        paths.put_back(self.config, kept, left=content_state(b"three").removeprefix("sha256:"))
        self.assertEqual(self.path.read_bytes(), b"one")

    def test_deleted_file_and_folder(self) -> None:
        folder = self.work / "folder"
        folder.mkdir()
        (folder / "x.txt").write_bytes(b"x")
        kept = paths.move_to_trash(self.config, folder, entry_state(folder)).parents[1].name
        folder.mkdir()
        with self.assertRaises(paths.Changed):
            paths.put_back(self.config, kept)
        paths.put_back(self.config, kept, force=True)
        self.assertEqual((folder / "x.txt").read_bytes(), b"x")

    def test_only_where_it_is_still_allowed(self) -> None:
        self.path.write_bytes(b"one")
        kept = self.overwrite(b"one", b"two")
        other = Config(path=self.root / "c.toml", data_dir=self.data, files=Files(allowed=[self.outside]))
        with self.assertRaisesRegex(PathError, "outside the allowed"):
            paths.put_back(other, kept, force=True)
        sub = self.work / "sub"
        sub.mkdir()
        self.path = sub / "secret.txt"
        self.path.write_bytes(b"one")
        kept = self.overwrite(b"one", b"two")
        self.path.unlink()
        sub.rmdir()
        junction(self.outside, sub)
        with self.assertRaises(PathError):
            paths.put_back(self.config, kept, force=True)
        self.assertEqual((self.outside / "secret.txt").read_text(encoding="utf-8"), "secret")

    def test_failure_half_way_brings_the_present_file_back(self) -> None:
        self.path.write_bytes(b"old")
        kept = paths.move_to_trash(self.config, self.path, entry_state(self.path)).parents[1].name
        self.path.write_bytes(b"new work")
        real, calls = paths.move_entry, []

        def fail_from(first: int, last: int) -> Any:
            calls.clear()

            def move(*args: Any) -> None:
                calls.append(1)
                if first <= len(calls) <= last:
                    raise PathError("The disk is full.")
                real(*args)
            return mock.patch.object(paths, "move_entry", move)

        with fail_from(2, 2), self.assertRaisesRegex(PathError, "disk is full. Nothing was changed"):
            paths.put_back(self.config, kept, force=True)
        self.assertEqual(self.path.read_bytes(), b"new work")
        self.assertEqual([entry.id for entry in paths.trash_entries(self.config).entries], [kept])
        with fail_from(2, 3), self.assertRaises(PathError) as caught:
            paths.put_back(self.config, kept, force=True)
        places = [Path(text) for text in re.findall(r"[A-Z]:\\[^,]*?a\.txt", str(caught.exception))]
        self.assertEqual({place.read_bytes() for place in places if place.exists()}, {b"new work", b"old"})
        self.assertIn("is empty now", str(caught.exception))

    def test_folder_in_the_place_of_an_overwritten_file(self) -> None:
        self.path.write_bytes(b"one")
        kept = self.overwrite(b"one", b"two")
        self.path.unlink()
        self.path.mkdir()
        (self.path / "x").write_bytes(b"x")
        with mock.patch.object(PathGuard, "write", side_effect=PathError("No.")), self.assertRaisesRegex(PathError, "Nothing was changed"):
            paths.put_back(self.config, kept, force=True)
        self.assertEqual((self.path / "x").read_bytes(), b"x")
        paths.put_back(self.config, kept, force=True)
        self.assertEqual(self.path.read_bytes(), b"one")

    def test_very_large_present_file(self) -> None:
        self.path.write_bytes(b"one")
        kept = self.overwrite(b"one", b"two")
        with mock.patch.object(paths, "MAX_KEPT_BYTES", 1000):
            self.path.write_bytes(b"x" * 5000)
            with self.assertRaises(paths.Changed):
                paths.put_back(self.config, kept)
            paths.put_back(self.config, kept, force=True)
        self.assertEqual(self.path.read_bytes(), b"one")
        self.assertIn(5000, [entry.size for entry in paths.trash_entries(self.config).entries])

    def test_no_room_to_keep_the_present_version(self) -> None:
        self.path.write_bytes(b"one")
        kept = self.overwrite(b"one", b"two")
        with mock.patch.object(paths.shutil, "disk_usage", return_value=mock.Mock(free=1000)):
            with self.assertRaisesRegex(PathError, "Nothing was changed: the present version .* not enough room"):
                paths.put_back(self.config, kept)
        self.assertEqual(self.path.read_bytes(), b"two")

    def test_second_click_after_a_success(self) -> None:
        self.path.write_bytes(b"one")
        kept = paths.move_to_trash(self.config, self.path, entry_state(self.path)).parents[1].name
        for _ in range(2):
            self.assertEqual(paths.put_back(self.config, kept), self.path)
        self.assertEqual(self.path.read_bytes(), b"one")
        with mock.patch.object(paths, "BACK_SECONDS", -1.0), self.assertRaisesRegex(PathError, "no longer in"):
            paths.put_back(self.config, kept)
        self.path.unlink()  # it is not there any more, so the second click did not succeed
        with self.assertRaisesRegex(PathError, "no longer in"):
            paths.put_back(self.config, kept)

    def test_several_at_the_same_time(self) -> None:
        self.path.write_bytes(b"one")
        kept, found = self.overwrite(b"one", b"two"), []

        def back() -> None:
            try:
                found.append(paths.put_back(self.config, kept))
            except PathError as exc:
                found.append(exc)

        threads = [threading.Thread(target=back) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(found, [self.path] * 6)

    def versions(self) -> list[bytes]:
        """The kept versions of the file, oldest first."""
        places = sorted((self.data / "trash").iterdir(), key=lambda place: json.loads((place / "record.json").read_text())["deleted_at"])
        return [(place / "item" / "a.txt").read_bytes() for place in places if (place / "item" / "a.txt").exists()]

    def test_at_most_ten_versions_of_a_file(self) -> None:
        self.path.write_bytes(b"0")
        for number in range(14):
            self.overwrite(str(number).encode(), str(number + 1).encode())
        found = self.versions()
        self.assertEqual(len(found), paths.MAX_VERSIONS)
        # The content from before the task is what "put back" needs, so it is the last one to go.
        self.assertEqual(found, [b"0"] + [str(number).encode() for number in range(5, 14)])
        other = self.work / "b.txt"
        paths.keep_copy(self.config, other, b"x", "y", task_id="t")
        self.assertEqual(len(self.versions()), paths.MAX_VERSIONS)
        for number in range(12):
            paths.keep_copy(self.config, self.path, b"%d" % (100 + number), "y", task_id=f"other {number}")
        self.assertEqual(self.versions(), [b"%d" % (100 + number) for number in range(2, 12)])

    def test_limit_of_all_versions_together(self) -> None:
        folder = self.work / "folder"
        folder.mkdir()
        (folder / "a.txt").write_bytes(b"d" * 900)
        deleted = paths.move_to_trash(self.config, folder, entry_state(folder)).parents[1].name
        with mock.patch.object(paths, "MAX_VERSIONS_BYTES", 1000):
            for number in range(6):
                paths.keep_copy(self.config, self.work / f"{number}.txt", b"%d" % number * 300, "x", task_id="t")
            entries = paths.trash_entries(self.config).entries
            self.assertEqual({Path(entry.original).name for entry in entries}, {"3.txt", "4.txt", "5.txt", "folder"})
            self.assertIn(deleted, [entry.id for entry in entries])  # what the user deleted is not dropped
            self.assertIn("larger than everything", paths.keep_problem(self.config, 2000))
        paths._versions.clear()  # as after a restart
        with mock.patch.object(paths, "MAX_VERSIONS_BYTES", 1000):
            paths.keep_copy(self.config, self.work / "6.txt", b"6" * 300, "x")
        self.assertEqual(sum(entry.change == "changed" for entry in paths.trash_entries(self.config).entries), 3)

    def test_data_folder_that_does_not_exist_yet(self) -> None:
        self.path.write_bytes(b"one")
        config = Config(path=self.root / "c.toml", data_dir=self.root / "new" / "data", files=Files(allowed=[self.work]))
        self.assertIsNone(paths.keep_problem(config, 3))
        kept = paths.keep_copy(config, self.path, b"one", content_state(b"one"))
        self.assertEqual(paths.trash_entries(config).entries[0].id, kept)

    def test_room_on_the_disk_stays_free(self) -> None:
        self.path.write_bytes(b"one")
        for free, words in ((paths.SPARE_BYTES + 2, "not enough room"), (paths.SPARE_BYTES + 3, None)):
            with mock.patch.object(paths.shutil, "disk_usage", return_value=mock.Mock(free=free)):
                if words:
                    with self.assertRaisesRegex(paths.NotKept, words):
                        paths.keep_copy(self.config, self.path, b"one", "x")
                else:
                    paths.keep_copy(self.config, self.path, b"one", "x")

    def test_ids_lead_nowhere_else(self) -> None:
        for kept in ("", "..", "../x", "20301231-235959-0a1b2c3d", "20301231-235959-0a1b2c3d/..", "C:\\x"):
            with self.assertRaises(PathError):
                paths.put_back(self.config, kept)


class TrashTest(PathCase):
    def setUp(self) -> None:
        super().setUp()
        self.trash = self.data / "trash"

    def fill(self) -> tuple[str, str]:
        path = self.work / "a.txt"
        copy = paths.keep_copy(self.config, path, b"12345", content_state(b"x"))
        folder = self.work / "folder"
        folder.mkdir()
        (folder / "x.bin").write_bytes(b"x" * 1000)
        (folder / "readonly.txt").write_bytes(b"y")
        (folder / "readonly.txt").chmod(stat.S_IREAD)
        return copy, paths.move_to_trash(self.config, folder, entry_state(folder)).parents[1].name

    def test_entries(self) -> None:
        self.assertEqual(paths.trash_entries(self.config), paths.Trash([], 0, 0))
        copy, folder = self.fill()
        found = {entry.id: entry for entry in paths.trash_entries(self.config).entries}
        self.assertEqual((found[copy].original, found[copy].change, found[copy].folder, found[copy].size),
                         (str(self.work / "a.txt"), "changed", False, 5))
        self.assertEqual((found[folder].change, found[folder].folder, found[folder].size), ("deleted", True, 1001))
        self.assertAlmostEqual(found[copy].kept_at, time.time(), delta=60)
        for number in range(4):
            place = self.trash / f"2020010{number + 1}-120000-0a1b2c3d"
            (place / "item").mkdir(parents=True)
            (place / "item" / "old").write_bytes(b"123")
            (place / "record.json").write_text(["", "[]", '{"original": 5}', "{"][number], encoding="utf-8")
        (self.trash / "something else").mkdir()
        trash = paths.trash_entries(self.config, limit=3)
        self.assertEqual((trash.count, trash.size, len(trash.entries)), (6, 1018, 3))
        self.assertEqual({entry.id for entry in trash.entries[:2]}, {copy, folder})
        damaged = trash.entries[2]
        self.assertEqual((damaged.id, damaged.original, damaged.size), ("20200104-120000-0a1b2c3d", "", 3))
        self.assertEqual(time.strftime("%Y-%m-%d %H", time.localtime(damaged.kept_at)), "2020-01-04 12")

    def test_names_first_and_details_for_some(self) -> None:
        self.assertEqual(paths.trash_ids(self.config), [])
        copy, folder = self.fill()
        old = "20200101-120000-0a1b2c3d"
        (self.trash / old / "item").mkdir(parents=True)
        (self.trash / "something else").mkdir()
        (self.trash / "20200102-120000-0a1b2c3d").write_bytes(b"a file")
        junction(self.outside, self.trash / "20200103-120000-0a1b2c3d")
        with mock.patch("builtins.open", side_effect=AssertionError("opened")), \
                mock.patch.object(paths, "_size_of", side_effect=AssertionError("measured")):
            ids = paths.trash_ids(self.config)
        self.assertEqual((set(ids[:2]), ids[2:]), ({copy, folder}, [old]))
        found = paths.trash_entries(self.config, ids=[old, "../x", "20200103-120000-0a1b2c3d", "20301231-235959-0a1b2c3d", copy])
        self.assertEqual([entry.id for entry in found.entries], [old, copy])
        self.assertEqual((found.count, found.size), (2, 5))

    def test_many_entries_cost_little(self) -> None:
        """Counts the work and not the seconds, which depend on the PC."""
        for number in range(300):
            place = self.trash / f"20200101-00{number // 60:02}{number % 60:02}-0a1b2c3d"
            (place / "item").mkdir(parents=True)
            (place / "item" / "x").write_bytes(b"1")
        real, read = open, []

        def counted(file: Any, mode: str = "r", *more: Any, **options: Any) -> Any:
            if "r" in mode and str(file).endswith("record.json"):
                read.append(str(file))
            return real(file, mode, *more, **options)

        with mock.patch("builtins.open", counted), mock.patch.object(paths, "_size_of", wraps=paths._size_of) as measured:
            ids = paths.trash_ids(self.config)
            self.assertEqual((len(ids), ids[0][:15], len(read), measured.call_count), (300, "20200101-000459", 0, 0))
            page = paths.trash_entries(self.config, ids=ids[:100])
            self.assertEqual((len(page.entries), len(read)), (100, 100))
            self.assertLessEqual(measured.call_count, 100)
            read.clear()
            paths.keep_copy(self.config, self.work / "a.txt", b"x", "y")
            self.assertEqual(len(set(read)), 300)  # reads every record once
            read.clear()
            paths.keep_copy(self.config, self.work / "a.txt", b"x", "y")
            self.assertEqual(len(read), 1)  # and then only what is new

    def test_delete_only_what_is_named(self) -> None:
        copy, folder = self.fill()
        self.assertEqual(paths.delete_trash(self.config, []), (0, 0))
        self.assertEqual(paths.delete_trash(self.config, ["..", "../..", "", folder + "/item", "20301231-235959-0a1b2c3d"]), (0, 5))
        self.assertEqual(paths.trash_entries(self.config).count, 2)
        self.assertEqual(paths.delete_trash(self.config, [folder, folder]), (1, 0))
        self.assertEqual([entry.id for entry in paths.trash_entries(self.config).entries], [copy])
        with self.assertRaisesRegex(PathError, "no longer in"):
            paths.put_back(self.config, folder)

    def test_links_are_not_followed(self) -> None:
        self.trash.mkdir()
        junction(self.outside, self.trash / "20200101-120000-0a1b2c3d")
        place = self.trash / "20200102-120000-0a1b2c3d"
        (place / "item").mkdir(parents=True)
        junction(self.outside, place / "item" / "link")
        self.assertEqual(paths.delete_trash(self.config, ["20200101-120000-0a1b2c3d", place.name]), (1, 1))
        self.assertTrue((self.outside / "secret.txt").exists())
        os.rmdir(self.trash / "20200101-120000-0a1b2c3d")
        self.trash.rmdir()
        junction(self.outside, self.trash)
        self.assertEqual(paths.trash_entries(self.config).count, 0)
        self.assertEqual(paths.delete_trash(self.config, [place.name]), (0, 1))

    def test_file_in_use_stays_with_its_record(self) -> None:
        copy, _ = self.fill()
        with open(self.trash / copy / "item" / "a.txt", "rb"):
            self.assertEqual(paths.delete_trash(self.config, [copy]), (0, 1))
        self.assertIn(copy, [entry.id for entry in paths.trash_entries(self.config).entries if entry.original])
        self.assertEqual(paths.delete_trash(self.config, [copy]), (1, 0))


    def looped(self) -> str:
        """Two packages that link to each other, as pnpm makes them, and a deleted folder with links to them. Returns its id."""
        store, modules = self.work / "store", self.work / "app" / "node_modules"
        for name in "ab":
            (store / name / "deps").mkdir(parents=True)
            (store / name / "index.js").write_bytes(b"x" * 100)
        for name, other in ("ab", "ba"):
            for number in range(3):
                junction(store / other, store / name / "deps" / f"{other}{number}")
        (modules / "own").mkdir(parents=True)
        (modules / "own" / "x.js").write_bytes(b"12345")
        junction(modules, modules / "own" / "up")  # and one to itself
        for name in "ab":
            junction(store / name, modules / name)
        return paths.move_to_trash(self.config, modules, entry_state(modules)).parents[1].name

    def test_junctions_in_circles_hold_up_nothing(self) -> None:
        kept = self.looped()
        started = time.monotonic()
        for _ in range(2):
            paths.keep_copy(self.config, self.work / "a.txt", b"1", "x", task_id="t")
            paths._versions.clear()  # as after a restart
        entries = {entry.id: entry for entry in paths.trash_entries(self.config).entries}
        self.assertLess(time.monotonic() - started, 30)  # it would not end at all
        self.assertEqual((entries[kept].size, entries[kept].more, entries[kept].folder), (5, False, True))
        self.assertEqual(paths.delete_trash(self.config, [kept]), (1, 0))
        self.assertTrue((self.work / "store" / "a" / "index.js").exists())

    def test_what_was_deleted_is_not_measured_for_a_write(self) -> None:
        self.fill()
        with mock.patch.object(paths, "_size_of", side_effect=AssertionError("measured")):
            paths.keep_copy(self.config, self.work / "a.txt", b"1", "x")

    def test_very_large_folder_is_measured_once_and_only_for_a_while(self) -> None:
        _, folder = self.fill()
        limits = {"MAX_MEASURED": 1}, {"MEASURE_SECONDS": -1.0}
        for limit in limits:
            with self.subTest(limit), mock.patch.multiple(paths, **limit):
                (self.trash / folder / "record.json").write_text(json.dumps(
                    {"original": str(self.work / "folder"), "deleted_at": 5.0, "change": "deleted", "task_id": "t"}), encoding="utf-8")
                self.assertTrue(paths.trash_entries(self.config, ids=[folder]).entries[0].more)
                with mock.patch.object(paths, "_size_of", side_effect=AssertionError("measured again")):
                    entry = paths.trash_entries(self.config, ids=[folder]).entries[0]
                self.assertEqual((entry.more, entry.kept_at, entry.original), (True, 5.0, str(self.work / "folder")))
        self.assertEqual(json.loads((self.trash / folder / "record.json").read_text("utf-8"))["task_id"], "t")
        self.assertEqual(paths.put_back(self.config, folder), self.work / "folder")

    def test_list_of_many_slow_folders_ends(self) -> None:
        _, folder = self.fill()
        with mock.patch.object(paths, "LISTING_SECONDS", -1.0):
            entry = paths.trash_entries(self.config, ids=[folder]).entries[0]
        self.assertEqual((entry.size, entry.more), (0, True))
        self.assertEqual(paths.trash_entries(self.config, ids=[folder]).entries[0].size, 1001)  # it was not remembered

    def test_damaged_records(self) -> None:
        good = {"original": str(self.work / "a.txt"), "deleted_at": 5.0, "change": "deleted"}
        records = [{**good, "deleted_at": value} for value in (float("nan"), float("inf"), -1, 1e300, "x", None, [])]
        records += [{**good, "original": value} for value in ("..", "C:\\", "a.txt", "C:\\a\\..", "C:\\a\0b", "C:\\x:y", "", None, 5)]
        texts = [json.dumps(record) for record in records] + ['{"original": 1e400}', "[" * 100_000, "\0", "[1]"]
        for number, text in enumerate(texts):
            place = self.trash / f"20200101-1200{number:02}-0a1b2c3d"
            (place / "item").mkdir(parents=True)
            (place / "record.json").write_text(text, encoding="utf-8")
            with self.subTest(text[:80]):
                entry = paths.trash_entries(self.config, ids=[place.name]).entries[0]
                self.assertEqual((entry.original, time.strftime("%Y-%m-%d", time.localtime(entry.kept_at))), ("", "2020-01-01"))
                json.dumps(entry.kept_at, allow_nan=False)
                with self.assertRaisesRegex(PathError, "no longer in"):
                    paths.put_back(self.config, place.name)
        paths.keep_copy(self.config, self.work / "a.txt", b"1", "x")

    def during(self, name: str, work: Any) -> list[object]:
        """Runs ``work`` in another thread while the function called ``name`` is at work, and returns what that found."""
        real, found = getattr(paths, name), []

        def slow(*values: Any, **more: Any) -> Any:
            def run() -> None:
                try:
                    found.append(work())
                except PathError as exc:
                    found.append(str(exc))
            if not found:
                thread = threading.Thread(target=run)
                thread.start()
                thread.join(5)
                if not found:
                    found.append("had to wait")
            return real(*values, **more)

        self.addCleanup(mock.patch.stopall)
        mock.patch.object(paths, name, slow).start()
        return found

    def test_a_long_put_back_or_delete_holds_up_no_write(self) -> None:
        def write() -> object:
            return bool(paths.keep_copy(self.config, self.work / "b.txt", b"1", "x"))

        copy, folder = self.fill()
        (self.work / "a.txt").write_bytes(b"x")
        found = self.during("open_exact", write)
        paths.put_back(self.config, copy)
        self.assertEqual(found, [True])
        mock.patch.stopall()
        found = self.during("remove_entry", write)
        paths.delete_trash(self.config, [folder])
        self.assertEqual(found, [True])

    def test_only_one_at_a_time_has_an_entry(self) -> None:
        _, folder = self.fill()
        self.enterContext(mock.patch.object(paths, "BUSY_SECONDS", 0.1))
        found = self.during("move_entry", lambda: (paths.delete_trash(self.config, [folder]), paths.put_back(self.config, folder)))
        paths.put_back(self.config, folder)
        self.assertEqual(found, ["This old version is being put back or deleted right now."])
        self.assertTrue((self.work / "folder" / "x.bin").exists())
        self.assertEqual(paths._busy, set())


class UploadTest(PathCase):
    def upload(self, name: str, data: bytes = b"data", size: int | None = None) -> Path:
        with paths.new_upload(self.guard, self.work, name, len(data) if size is None else size) as file:
            file.write(data[:2])
            file.write(data[2:])
        return file.path

    def test_clean_names(self) -> None:
        for raw, clean in (("report.pdf", "report.pdf"), ("../../evil.txt", "evil.txt"), ("C:\\x\\y.txt", "y.txt"),
                           ("a.txt:stream", "a.txt_stream"), ("NUL", "_NUL"), ("con.txt", "_con.txt"), ("a.txt. . ", "a.txt"),
                           ("", "file"), ("...", "file"), ("\u202egnp.exe", "gnp.exe"), ("a\0b\nc\u200b.txt", "abc.txt"),
                           ("a<b>|?*.txt", "a_b____.txt"), ("x.buddy-tmp", "x_buddy-tmp"), (".BUDDY-TMP", "_buddy-tmp"), ("\u0130\u015f.docx", "\u0130\u015f.docx"), (".env", ".env"),
                           ("x" * 300 + ".pdf", "x" * 116 + ".pdf"), ("a." + "y" * 300, ("a." + "y" * 300)[:120])):
            self.assertEqual(paths.clean_name(raw), clean, raw)
            if raw:
                self.assertIsNone(self.guard.refusal(f"buddy-files/{paths.clean_name(raw)}"), raw)

    def test_never_over_an_existing_file(self) -> None:
        self.assertEqual(self.upload("a.txt", b"one"), self.work / "buddy-files" / "a.txt")
        self.assertEqual(self.upload("A.TXT", b"two").name, "A (2).TXT")
        with paths.new_upload(self.guard, self.work, "b.txt", 3) as file:
            self.assertEqual(file.path.name, "b.txt")
            file.write(b"abc")
            (self.work / "buddy-files" / "b.txt").write_bytes(b"theirs")
        self.assertEqual(file.path.name, "b (2).txt")
        self.assertEqual((self.work / "buddy-files" / "b.txt").read_bytes(), b"theirs")
        self.assertEqual((self.work / "buddy-files" / "a.txt").read_bytes(), b"one")

    def test_nothing_stays_after_a_failure(self) -> None:
        with self.assertRaisesRegex(PathError, "larger than announced"):
            self.upload("a.txt", b"12345", size=4)
        with self.assertRaisesRegex(PathError, "did not arrive completely"):
            self.upload("a.txt", b"123", size=4)
        with self.assertRaises(KeyError):
            with paths.new_upload(self.guard, self.work, "a.txt", 10) as file:
                file.write(b"x")
                raise KeyError
        with mock.patch.object(paths.shutil, "disk_usage", return_value=mock.Mock(free=1000)):
            with self.assertRaisesRegex(PathError, "enough room"):
                self.upload("a.txt")
        self.assertEqual(list((self.work / "buddy-files").iterdir()), [])

    def test_many_at_the_same_time(self) -> None:
        threads = [threading.Thread(target=self.upload, args=("a.txt", bytes([n]) * 1000)) for n in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        found = list((self.work / "buddy-files").iterdir())
        self.assertEqual(len({path.read_bytes() for path in found}), 12)

    def test_links_and_forbidden_workspaces(self) -> None:
        junction(self.outside, self.work / "buddy-files")
        with self.assertRaises(PathError):
            self.upload("a.txt")
        for place in (self.outside, self.data):
            with self.assertRaises(PathError):
                with paths.new_upload(self.guard, place, "a.txt", 1):
                    pass
        self.assertEqual([entry.name for entry in self.outside.iterdir()], ["secret.txt"])

    def test_is_upload(self) -> None:
        path = self.upload("a.txt")
        self.assertTrue(paths.is_upload(self.guard, self.work, path))
        (path.parent / "sub").mkdir()
        (path.parent / "sub" / "b.txt").touch()
        (self.work / "c.txt").touch()
        junction(self.outside, path.parent / "link")
        for other in (path.parent, path.parent / "sub", path.parent / "sub/b.txt", self.work / "c.txt", path.parent / "none.txt",
                      path.parent / "link", path.parent / "link/secret.txt", "a.txt", str(path) + ":x", path.parent / "x/../../c.txt"):
            self.assertFalse(paths.is_upload(self.guard, self.work, other), other)


if __name__ == "__main__":
    unittest.main()
