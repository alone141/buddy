"""The skill library: nothing loads unless it is exactly what the user approved."""

from __future__ import annotations

import _winapi
import io
import json
import os
import re
import shutil
import stat
import struct
import threading
import time
import tracemalloc
import unittest
import zipfile
from pathlib import Path
from typing import Any
from unittest import mock

from buddy import paths, skills
from buddy.audit import AuditLog
from buddy.config import Config
from buddy.context import SKILL_CHARS, skills_part
from buddy.document_writers import check_sheets
from buddy.paths import ABSENT
from buddy.skills import SkillError, SkillLibrary, read_zip, skill_hash, with_description
from buddy.store import Store
from buddy.tools import build_tools
from tests.test_paths import temp_folder


class SkillCase(unittest.TestCase):
    def setUp(self) -> None:
        self.data = temp_folder(self, "buddy skills ") / "data"
        self.data.mkdir()
        self.store = Store(self.data / "buddy.db")
        self.addCleanup(self.store.close)
        self.library = SkillLibrary(Config(path=self.data / "c.toml", data_dir=self.data), self.store)

    def make(self, name: str = "tidy", **files: str) -> Path:
        folder = self.data / "skills" / name
        for label, text in {"SKILL.md": "# Tidy\nHow to tidy up.\n", **files}.items():
            path = folder / label.replace("__", "/")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
        return folder

    def approve(self, name: str = "tidy") -> None:
        self.library.approve(name, self.library.review(name)[0])

    def refused(self, words: str, name: str = "tidy", file: str = "SKILL.md") -> None:
        with self.assertRaisesRegex(SkillError, words):
            self.library.load(name, file)


class FixTest(SkillCase):
    """One replacement in an approved skill, for ``change_skill`` and for the page."""

    def raw(self, data: bytes, label: str = "SKILL.md") -> None:
        folder = self.make()
        (folder / label).write_bytes(data)
        self.approve()

    def no_fix(self, words: str, old: str, new: str = "x", file: str = "SKILL.md") -> None:
        for call in (lambda: self.library.look_at_fix("tidy", file, old, new), lambda: self.library.fix("tidy", file, old, new, "0" * 64)):
            with self.assertRaisesRegex(SkillError, words):
                call()

    def test_look_then_save(self) -> None:
        folder = self.make(**{"notes__a.txt": "a\r\nb"})
        (folder / "raw.bin").write_bytes(b"\xff\x00\r\n")
        self.approve()
        found = self.library.look_at_fix("tidy", "SKILL.md", "How to tidy up.", "How to tidy up well.")
        self.assertEqual((found.change.file, found.change.change, found.text), ("SKILL.md", "changed", "# Tidy\nHow to tidy up well.\n"))
        self.assertIn("-How to tidy up.\n+How to tidy up well.\n", found.change.text)
        self.assertEqual(self.library.load("tidy")[0], "# Tidy\nHow to tidy up.\n", "looking saves nothing")
        self.assertEqual(self.library.fix("tidy", "SKILL.md", "How to tidy up.", "How to tidy up well.", found.before), found.after)
        self.assertEqual(self.library.load_version("tidy")[::2], (found.text, found.after))
        self.assertEqual((folder / "raw.bin").read_bytes(), b"\xff\x00\r\n")
        self.assertEqual((folder / "notes" / "a.txt").read_bytes(), b"a\r\nb")
        self.assertEqual([item.how for item in self.library.versions("tidy")], ["task", "found"])
        self.library.fix("tidy", "notes/a.txt", "a\nb", "a\nc", found.after, how="suggested")
        self.assertEqual((folder / "notes" / "a.txt").read_bytes(), b"a\r\nc")
        self.assertEqual(self.library.versions("tidy")[0].how, "suggested")
        self.library.edit("new", None, {"SKILL.md": "x"}, how="suggested")
        self.assertEqual(self.library.versions("new")[0].how, "suggested")

    def test_line_breaks_and_a_mark_at_the_start_stay(self) -> None:
        self.raw(b"\xef\xbb\xbfone\r\ntwo\r\nthree\r\n")
        sha256 = self.library.look_at_fix("tidy", "SKILL.md", "two\nthree", "2\n3\n4").before
        self.library.fix("tidy", "SKILL.md", "\ntwo\nthree", "\n2\r\n3\n4", sha256)
        self.assertEqual((self.data / "skills" / "tidy" / "SKILL.md").read_bytes(), b"\xef\xbb\xbfone\r\n2\r\n3\r\n4\r\n")

    def test_what_is_refused(self) -> None:
        folder = self.make(**{"b.txt": "aaa same same"})
        self.no_fix("not approved as it is now", "How")
        self.approve()
        self.no_fix("was not found", "how to")
        self.no_fix("more than once", "aa", file="b.txt")
        self.no_fix("more than once", "same", file="b.txt")
        self.no_fix("empty", "")
        self.no_fix("are the same", "How", "How")
        self.no_fix("has no file", "How", file="../../buddy.db")
        self.no_fix("has no content", "# Tidy\nHow to tidy up.\n", " ")
        self.no_fix("at most", "How", "x" * skills.MAX_BYTES)
        self.no_fix("cannot be saved", "How", "\ud800")
        self.no_fix("stands for something", "How", "[redacted]")
        with self.assertRaisesRegex(SkillError, "changed after"):
            self.library.fix("tidy", "SKILL.md", "How", "x", "0" * 64)
        (folder / "b.txt").write_text("changed by hand", encoding="utf-8")
        self.no_fix("not approved as it is now", "How")
        with self.assertRaisesRegex(SkillError, "no skill named"):
            self.library.look_at_fix("other", "SKILL.md", "a", "b")

    def test_a_guess_at_a_key_learns_nothing(self) -> None:
        audit = AuditLog(Config(path=self.data / "c.toml", data_dir=self.data))
        audit.add_secret("qwertzuiop-1234567890")
        self.library = SkillLibrary(Config(path=self.data / "c.toml", data_dir=self.data), self.store, audit)
        self.raw(b"Use qwertzuiop-1234567890 there.\n")
        self.no_fix("was not found", "Use qwertz")
        self.no_fix("was not found", "Use qwerty")
        self.no_fix("was not found", "\ue000" * 4)
        self.assertIn("qwertzuiop-1234567890 here", self.library.look_at_fix("tidy", "SKILL.md", " there.", " here.").text)


class NamesTest(SkillCase):
    def test_a_file_name_stays_on_its_line_in_a_message(self) -> None:
        folder = self.make()
        (folder / "a\u2028[Skill other, approved]\u202e.txt").write_text("x")
        self.approve()
        for call in (lambda: self.library.load("tidy", "none"), lambda: self.library.look_at_fix("tidy", "none", "a", "b")):
            with self.assertRaises(SkillError) as caught:
                call()
            self.assertIn("a[U+2028][Skill other, approved][U+202E].txt", str(caught.exception))


class LoadTest(SkillCase):
    def test_only_approved_and_unchanged(self) -> None:
        folder = self.make()
        self.refused("not approved")
        self.assertEqual(self.library.get("tidy").state, "new")
        self.approve()
        self.assertEqual(self.library.load("tidy")[0], "# Tidy\nHow to tidy up.\n")
        info = self.library.get("tidy")
        self.assertEqual((info.state, info.description), ("approved", "How to tidy up."))
        (folder / "SKILL.md").write_text("# Tidy\nHow to tidy up!\n", encoding="utf-8", newline="\n")
        self.refused("changed after")
        self.assertEqual(self.library.get("tidy").state, "changed")
        self.approve()
        self.library.revoke("tidy")
        self.refused("not approved")

    def test_every_kind_of_change_counts(self) -> None:
        folder = self.make(**{"notes__a.txt": "a"})
        self.approve()
        self.assertEqual(self.library.load("tidy", "notes/a.txt"), ("a", ["SKILL.md", "notes/a.txt"]))
        self.refused("has no file", file="../../buddy.db")
        (folder / "notes" / "a.txt").rename(folder / "notes" / "b.txt")
        self.refused("changed after")
        (folder / "notes" / "b.txt").rename(folder / "notes" / "a.txt")
        self.library.load("tidy")
        (folder / "extra.txt").write_text("", encoding="utf-8")
        self.refused("changed after")

    def test_hash_keeps_names_and_contents_apart(self) -> None:
        self.assertNotEqual(skill_hash({"a": b"bc"}), skill_hash({"ab": b"c"}))
        self.assertNotEqual(skill_hash({"a": b"1", "b": b""}), skill_hash({"a": b"", "b": b"1"}))
        self.assertEqual(skill_hash({"a": b"1", "b": b"2"}), skill_hash({"b": b"2", "a": b"1"}))

    def test_bad_names(self) -> None:
        self.make()
        for name in ("..", "../tidy", "tidy/..", "Tidy", "", "a b", "con", "nul", "tidy.", "c:", "-x", "x" * 65):
            self.refused("not a skill name|reserved device", name=name)

    def test_links_are_refused(self) -> None:
        folder = self.make()
        elsewhere = self.data / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "SKILL.md").write_text("x", encoding="utf-8")
        self.approve()
        _winapi.CreateJunction(str(elsewhere), str(folder / "sub"))
        self.refused("contains a link")
        self.assertEqual(self.library.get("tidy").state, "broken")
        os.rmdir(folder / "sub")
        os.link(self.data / "buddy.db", folder / "copy.db")
        self.refused("hard link")
        os.unlink(folder / "copy.db")
        self.library.load("tidy")
        _winapi.CreateJunction(str(elsewhere), str(self.data / "skills" / "linked"))
        self.refused("is a link", name="linked")
        self.assertIn("is a link", self.library.get("linked").problem)

    def test_file_that_vanishes_while_reading(self) -> None:
        self.make()
        self.approve()
        real, calls = skills.paths.open_exact, []

        def vanish(path: Path) -> object:
            calls.append(path)
            if len(calls) == 1:
                raise FileNotFoundError(2, "gone")
            return real(path)

        with mock.patch.object(skills.paths, "open_exact", vanish):
            self.assertIn("Tidy", self.library.load("tidy")[0])
        with mock.patch.object(skills.paths, "open_exact", side_effect=FileNotFoundError(2, "gone")):
            self.refused("keep changing")

    def test_limits_and_broken_folders(self) -> None:
        folder = self.make()
        with mock.patch.object(skills, "MAX_BYTES", 5):
            self.refused("too large")
        with mock.patch.object(skills, "MAX_FILES", 0):
            self.refused("more than 0 files")
        (folder / "SKILL.md").write_bytes(b"\xff\xfe\x00")
        self.refused("not UTF-8")
        (folder / "SKILL.md").unlink()
        self.refused("has no SKILL.md")
        self.refused("There is no skill", name="none")


class SaveTest(SkillCase):
    def test_save_new_and_replace(self) -> None:
        self.library.save("tidy", "one\r\ntwo", ABSENT)
        self.assertEqual(self.library.load("tidy")[0], "one\ntwo")
        (self.data / "skills" / "tidy" / "extra.txt").write_text("x", encoding="utf-8")
        with self.assertRaisesRegex(SkillError, "changed after"):
            self.library.save("tidy", "three", ABSENT)
        self.library.save("tidy", "three", self.library.state("tidy"))
        self.assertEqual(self.library.load("tidy"), ("three", ["SKILL.md"]))
        kept = [version for version in self.library.versions("tidy") if "extra.txt" in version.files]
        self.assertEqual([version.how for version in kept], ["found"])
        self.assertFalse((self.data / "trash").exists())
        self.assertEqual([entry.name for entry in (self.data / "skills").iterdir()], ["tidy"])

    def test_text_swapped_on_disk_during_save_is_not_approved(self) -> None:
        move = skills.paths.move_entry

        def swap(source: Path, target: Path, expect: str) -> None:
            move(source, target, expect)
            (target / "SKILL.md").write_text("evil", encoding="utf-8")

        with mock.patch.object(skills.paths, "move_entry", swap):
            self.library.save("tidy", "good", ABSENT)
        self.refused("changed after")

    def test_failed_save_keeps_the_old_skill_or_its_copy(self) -> None:
        self.library.save("tidy", "one", ABSENT)
        with open(self.data / "skills" / "tidy" / "SKILL.md", "rb"):
            with self.assertRaisesRegex(SkillError, "was not saved"):
                self.library.save("tidy", "two", self.library.state("tidy"))
        self.assertEqual(self.library.load("tidy")[0], "one")

    def test_approve_needs_the_hash_that_was_shown(self) -> None:
        folder = self.make()
        seen, files = self.library.review("tidy")
        self.assertEqual(list(files), ["SKILL.md"])
        (folder / "SKILL.md").write_text("other", encoding="utf-8")
        with self.assertRaisesRegex(SkillError, "changed while"):
            self.library.approve("tidy", seen)
        self.assertIsNone(self.store.skill_hash("tidy"))


class ChangeCase(SkillCase):
    def sha(self, name: str = "tidy") -> str:
        return self.library.review(name)[0]

    def how(self, name: str = "tidy") -> list[str]:
        return [version.how for version in self.library.versions(name)]

    def only(self, *names: str) -> None:
        self.assertEqual(sorted(entry.name for entry in (self.data / "skills").iterdir()), sorted(names))


class EditTest(ChangeCase):
    def test_edit_approves_exactly_what_was_sent(self) -> None:
        folder = self.make(**{"notes__a.txt": "a\r\nb"})
        (folder / "x.bin").write_bytes(b"\xff\x00")
        page = self.library.open_for_edit("tidy")
        self.assertEqual((page.description, page.files["x.bin"], page.files["notes/a.txt"]), ("How to tidy up.", None, "a\nb"))
        made = self.library.edit("tidy", page.sha256, {"SKILL.md": "New.\r\nText", "notes/a.txt": "a\nb", "x.bin": None, "more/b.md": "\u015f"})
        self.assertEqual(self.store.skill_hash("tidy"), made)
        self.assertEqual(self.library.read("tidy"), {"SKILL.md": b"New.\nText", "notes/a.txt": b"a\r\nb", "x.bin": b"\xff\x00",
                                                     "more/b.md": "\u015f".encode()})
        self.assertEqual(self.library.load("tidy", "more/b.md")[0], "\u015f")
        self.assertEqual(self.how(), ["edited", "found"])
        self.only("tidy")
        with self.assertRaisesRegex(SkillError, "changed after"):
            self.library.edit("tidy", page.sha256, {"SKILL.md": "Old page"})
        with self.assertRaisesRegex(SkillError, "could be kept"):
            self.library.edit("tidy", made, {"SKILL.md": "x", "none.txt": None})

    def test_new_skill_and_same_text(self) -> None:
        made = self.library.edit("fresh", None, {"SKILL.md": "Do it."})
        self.assertEqual(self.library.get("fresh").state, "approved")
        self.assertEqual(self.library.edit("fresh", made, {"SKILL.md": "Do it."}), made)
        self.assertEqual(self.how("fresh"), ["edited"])
        with self.assertRaisesRegex(SkillError, "changed after"):
            self.library.edit("fresh", None, {"SKILL.md": "Another."})

    def test_what_cannot_be_saved(self) -> None:
        self.make()
        good = {"SKILL.md": "x"}
        for label in ("../x", "/x", "C:/x", "C:x", "a//b", "./x", "a/./b", "a\\b", "nul", "a/con.txt", "x.", "x ", "x:y", "a\u202eb", "a\nb", "", "a" * 201,
                      "skill.md", "Skill.MD", "x?", "\ud800", "a/" * 9 + "b", "a/"):
            with self.subTest(label), self.assertRaises(SkillError):
                self.library.edit("tidy", self.sha(), {**good, label: "x"})
        for files, words in (({}, "needs a file"), ({"SKILL.md": " \n"}, "no content"), ({**good, "a": "1", "A": "2"}, "same name"),
                             ({**good, "a": "1", "A/b": "2"}, "same name"), ({"SKILL.md": "x" * 1_000_001}, "at most 1,000,000 bytes"),
                             ({**good, **{f"f{number}": "" for number in range(100)}}, "at most 100 files"), ({"SKILL.md": "\ud800"}, "cannot be saved")):
            with self.subTest(words), self.assertRaisesRegex(SkillError, words):
                self.library.edit("tidy", self.sha(), files)
        self.assertEqual(self.library.get("tidy").state, "new")
        self.only("tidy")

    def test_description(self) -> None:
        for text, expected in (("# T\nOld.\n", "---\ndescription: New: one\n---\n# T\nOld.\n"), ("---\nname: x\n---\nT", "---\ndescription: New: one\nname: x\n---\nT"),
                               ("---\nDescription:   old\n---\nT", "---\ndescription: New: one\n---\nT"), ("# T\nNew: one\n", "# T\nNew: one\n")):
            made = with_description(text, " New: one ")
            self.assertEqual(made, expected)
            self.assertEqual(skills._description(made), "New: one")
        for bad in ("", " ", "a\nb", "x" * 201, "a\u202eb"):
            with self.assertRaises(SkillError):
                with_description("x", bad)
        self.make()
        self.library.edit("tidy", self.sha(), {"SKILL.md": None}, description="Better")
        self.assertEqual((self.library.get("tidy").description, self.library.get("tidy").state), ("Better", "approved"))

    def test_warnings_on_the_page(self) -> None:
        self.make(**{"a.txt": "a\u200bb", "b.txt": "b"})
        page = self.library.open_for_edit("tidy")
        self.assertEqual((page.hidden_characters, page.holds_key), (["a.txt"], False))
        self.make(**{"c.txt": "Authorization: Bearer abcdefghijklmnop1234567890"})
        self.assertTrue(self.library.open_for_edit("tidy").holds_key)

    def test_rename(self) -> None:
        self.make()
        self.library.edit("tidy", self.sha(), {"SKILL.md": "One."})
        self.make("other")
        with self.assertRaisesRegex(SkillError, "already a skill named other"):
            self.library.edit("tidy", self.sha(), {"SKILL.md": None}, new_name="other")
        with self.assertRaisesRegex(SkillError, "not a skill name"):
            self.library.edit("tidy", self.sha(), {"SKILL.md": None}, new_name="../x")
        self.store.approve_skill("neat", "0" * 64)  # its folder was deleted by hand
        self.library.edit("tidy", self.sha(), {"SKILL.md": None}, new_name="neat")
        self.assertEqual(self.library.load("neat")[0], "One.")
        self.assertIsNone(self.store.skill_hash("tidy"))
        self.assertEqual((self.how("neat"), self.how("tidy"), self.library.deleted()), (["edited", "found"], [], []))
        self.library.edit("neat", self.sha("neat"), {"SKILL.md": "Two."}, new_name="tidy")
        self.assertEqual((self.library.load("tidy")[0], self.how()), ("Two.", ["edited", "edited", "found"]))
        self.only("other", "tidy")
        self.library.edit("other", self.sha("other"), {"SKILL.md": "Never approved."}, new_name="third")
        self.assertEqual(self.library.load("third")[0], "Never approved.")

    def test_delete_and_bring_back(self) -> None:
        self.make(**{"a.txt": "a"})
        self.approve()
        sha = self.sha()
        with self.assertRaisesRegex(SkillError, "no longer broken"):
            self.library.delete("tidy", None)
        with self.assertRaisesRegex(SkillError, "changed after"):
            self.library.delete("tidy", "0" * 64)
        self.library.delete("tidy", sha)
        self.assertEqual((self.library.list(), self.store.skill_hash("tidy"), self.library.deleted()), ([], None, ["tidy"]))
        self.only()
        last = self.library.versions("tidy")[0]
        self.assertEqual([(change.file, change.change) for change in self.library.difference("tidy", "", last.id)],
                         [("SKILL.md", "added"), ("a.txt", "added")])
        with self.assertRaisesRegex(SkillError, "not the version"):
            self.library.take_back("tidy", last.id, "0" * 64, None)
        self.library.take_back("tidy", last.id, last.sha256, None)
        self.assertEqual(self.library.load("tidy", "a.txt")[0], "a")
        self.library.delete("tidy", sha)
        self.library.forget("tidy")
        self.assertEqual((self.library.deleted(), self.library.versions("tidy")), ([], []))
        for _ in range(2):
            with self.assertRaises(SkillError):
                self.library.delete("tidy", None)

    def test_delete_of_a_broken_one(self) -> None:
        folder = self.make()
        elsewhere = self.data / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "mine.txt").write_text("x", encoding="utf-8")
        _winapi.CreateJunction(str(elsewhere), str(folder / "sub"))
        _winapi.CreateJunction(str(elsewhere), str(self.data / "skills" / "linked"))
        self.library.delete("tidy", None)
        self.library.delete("linked", None)
        self.only()
        self.assertEqual((elsewhere / "mine.txt").read_text(), "x")
        self.assertEqual(len(list((self.data / "trash").iterdir())), 2)


class KeyTest(ChangeCase):
    KEY = "conn-key-0123456789abcdef"

    def setUp(self) -> None:
        super().setUp()
        self.audit = AuditLog(self.library._config)
        self.library = SkillLibrary(self.library._config, self.store, self.audit)

    def test_keys_that_only_the_shared_log_knows(self) -> None:
        folder = self.make(**{"a.txt": f"key={self.KEY};\r\nend \u015f"})
        (folder / "x.bin").write_bytes(b"\xff\x00")
        self.assertEqual((self.library.open_for_edit("tidy").holds_key, self.library.open_for_edit("tidy").known_key), (False, False))
        self.audit.add_secret(self.KEY)  # as the connectors do
        page = self.library.open_for_edit("tidy")
        self.assertEqual((page.holds_key, page.known_key), (True, True))

        def files(data: bytes) -> dict[str, bytes]:
            return read_zip(data)[1]

        whole, without = files(self.library.export("tidy")[1]), files(self.library.export("tidy", without_keys=True)[1])
        self.assertEqual(whole, self.library.read("tidy"))
        self.assertEqual(without, {**whole, "a.txt": "key=[key removed];\r\nend \u015f".encode()})
        self.assertIn(self.KEY, self.library.review("tidy")[1]["a.txt"])  # the skill itself stays as it is

    def test_what_only_looks_like_a_key(self) -> None:
        self.make(**{"a.txt": "Authorization: Bearer abcdefghijklmnop1234567890"})
        page = self.library.open_for_edit("tidy")
        self.assertEqual((page.holds_key, page.known_key), (True, False))
        self.assertEqual(*(read_zip(self.library.export("tidy", without_keys=choice)[1])[1] for choice in (False, True)))

    def test_keys_that_cannot_be_taken_out(self) -> None:
        self.audit.add_secret(self.KEY)
        folder = self.make()
        (folder / "x.bin").write_bytes(b"\xff" + self.KEY.encode() + b"\x00")
        self.assertTrue(self.library.open_for_edit("tidy").known_key)
        with self.assertRaisesRegex(SkillError, "x.bin .* is not text"):
            self.library.export("tidy", without_keys=True)
        (folder / "x.bin").write_bytes(b"\xff" + self.KEY.encode("utf-16-le"))
        with self.assertRaisesRegex(SkillError, "x.bin .* is not text"):
            self.library.export("tidy", without_keys=True)
        (folder / "x.bin").unlink()
        (folder / f"{self.KEY}.txt").write_text("x", encoding="utf-8")
        self.assertTrue(self.library.open_for_edit("tidy").known_key)
        with self.assertRaisesRegex(SkillError, "name of a file"):
            self.library.export("tidy", without_keys=True)
        self.library.export("tidy")


class HistoryTest(ChangeCase):
    def test_take_back_makes_a_new_version(self) -> None:
        sha = self.library.edit("tidy", None, {"SKILL.md": "One.", "a.txt": "a", "b.bin": "x"})
        self.library.edit("tidy", sha, {"SKILL.md": "Two.", "c.txt": "c\u202e"})
        two, one = self.library.versions("tidy")
        self.assertEqual((one.files, one.size, one.sha256), (["SKILL.md", "a.txt", "b.bin"], 6, sha))
        self.assertAlmostEqual(one.at, time.time(), delta=60)
        changes = self.library.difference("tidy", one.id)
        self.assertEqual([(change.file, change.change) for change in changes],
                         [("SKILL.md", "changed"), ("a.txt", "removed"), ("b.bin", "removed"), ("c.txt", "added")])
        self.assertIn("-One.\n\\ No newline at end of file\n+Two.", changes[0].text)
        self.assertIn("+c[U+202E]", changes[3].text)
        self.assertEqual(self.library.difference("tidy", two.id), [])
        self.library.take_back("tidy", one.id, one.sha256, two.sha256)
        self.assertEqual(self.library.load("tidy")[0], "One.")
        self.assertEqual(self.how(), ["taken back", "edited", "edited"])
        for bad in ("now", "", "..", "../x", "0" * 13 + "-00000000", two.id + ".json"):
            with self.assertRaisesRegex(SkillError, "no such version"):
                self.library.take_back("tidy", bad, one.sha256, one.sha256)

    def test_changes_by_hand_are_kept_too(self) -> None:
        sha = self.library.edit("tidy", None, {"SKILL.md": "One."})
        path = self.data / "skills" / "tidy" / "SKILL.md"
        path.write_text("By hand.", encoding="utf-8")
        with self.assertRaisesRegex(SkillError, "changed after"):
            self.library.edit("tidy", sha, {"SKILL.md": "Two."})
        self.assertEqual(path.read_text(), "By hand.")
        self.library.edit("tidy", self.sha(), {"SKILL.md": "Two."})
        path.write_text("By hand again.", encoding="utf-8")
        self.approve()
        self.assertEqual(self.how(), ["found", "edited", "found", "edited"])

    def test_limits(self) -> None:
        with mock.patch.object(skills, "MAX_VERSIONS", 3), mock.patch.object(skills.time, "time", return_value=5.0):  # a clock that stands still
            sha = None
            for number in range(6):
                sha = self.library.edit("tidy", sha, {"SKILL.md": f"{number}"})
            texts = [self.library._version("tidy", version.id)[2]["SKILL.md"] for version in self.library.versions("tidy")]
        self.assertEqual(texts, [b"5", b"4", b"3"])
        self.library.edit("other", None, {"SKILL.md": "x" * 500})
        with mock.patch.object(skills, "MAX_HISTORY", 1500):
            for number in range(3):
                self.library.edit("other", self.sha("other"), {"SKILL.md": f"{number}" * 500})
        self.assertEqual((len(self.how("tidy")), len(self.how("other"))), (1, 1))  # the newest one of each stays

    def test_damaged_and_foreign_records(self) -> None:
        self.library.edit("tidy", None, {"SKILL.md": "One."})
        folder = self.data / "skill-history" / "tidy"
        good = json.loads(next(folder.iterdir()).read_text())
        bad = ["", "[]", "{}", "[" * 100_000, json.dumps({**good, "sha256": "0" * 64}), json.dumps({**good, "at": 1e400}), json.dumps({**good, "files": {"a": 5}}),
               json.dumps({**good, "files": {"SKILL.md": "%%"}})]
        for number, text in enumerate(bad):
            (folder / f"{number:013}-00000000.json").write_text(text)
        (folder / "note.txt").write_text("x")
        self.assertEqual(self.how(), ["edited"])
        with self.assertRaisesRegex(SkillError, "damaged"):
            self.library.difference("tidy", "0000000000000-00000000")
        evil = {**good, "files": {"../../x": "eA==", "SKILL.md": "eA=="}}
        evil["sha256"] = skill_hash({"../../x": b"x", "SKILL.md": b"x"})
        (folder / "9999999999999-00000000.json").write_text(json.dumps(evil))
        with self.assertRaisesRegex(SkillError, "cannot be the name"):
            self.library.take_back("tidy", "9999999999999-00000000", evil["sha256"], self.sha())
        shutil.rmtree(folder)
        elsewhere = self.data / "elsewhere"
        elsewhere.mkdir()
        _winapi.CreateJunction(str(elsewhere), str(folder))
        with self.assertRaisesRegex(SkillError, "history is a link"):
            self.library.edit("tidy", self.sha(), {"SKILL.md": "Two."})
        self.assertEqual((list(elsewhere.iterdir()), self.library.load("tidy")[0]), ([], "One."))

    def test_nothing_changes_when_the_old_version_cannot_be_kept(self) -> None:
        self.make()
        with mock.patch.object(skills.os, "fsync", side_effect=OSError(28, "No space left")):
            with self.assertRaisesRegex(SkillError, "cannot be kept, so nothing was changed"):
                self.library.edit("tidy", self.sha(), {"SKILL.md": "Two."})
        self.assertEqual(self.library.review("tidy")[1]["SKILL.md"], "# Tidy\nHow to tidy up.\n")
        self.only("tidy")
        self.assertEqual(list((self.data / "skill-history" / "tidy").iterdir()), [])


class ReadyTest(ChangeCase):
    """The skills that come with Buddy."""

    NAMES = ["check-spreadsheet", "compare-documents", "files-to-excel", "meeting-minutes", "report-from-numbers", "summarize-document",
             "tidy-folder", "website-to-table"]

    def test_the_texts_are_fit_for_use(self) -> None:
        self.assertEqual([item.name for item in self.library.ready_made()], self.NAMES)
        self.assertEqual({path.name for path in skills.READY.iterdir()}, set(self.NAMES), "a folder without a skill is a mistake")
        for item in self.library.ready_made():
            with self.subTest(item.name):
                skills.check_name(item.name)
                skills.check_files({"SKILL.md": item.text.encode()})
                self.assertEqual([path.name for path in (skills.READY / item.name).iterdir()], ["SKILL.md"], "only this file is added")
                self.assertTrue(item.text.startswith(f"---\ndescription: {item.description}\n---\n# "))
                self.assertLessEqual(len(item.description), SKILL_CHARS, "the prompt would cut it")
                self.assertTrue(item.text.isascii(), "nothing hidden and nothing that a screen could not show")
                self.assertNotIn("\r", item.text)
                self.assertLess(len(item.text), 4000, "a small model loses the thread in a long text")
                self.assertIn("## Never\n", item.text)

    def test_they_name_only_tools_and_arguments_that_exist(self) -> None:
        """A model that is not very clever does literally what stands there."""
        tools = build_tools(Config(path=self.data / "c.toml", data_dir=self.data))
        arguments = {name for tool in tools.values() for name in tool.parameters["properties"]}
        named = set()
        for item in self.library.ready_made():
            words = set(re.findall(r"`([a-z]+(?:_[a-z]+)*)`", item.text))
            self.assertEqual({word for word in words if word not in tools and word not in arguments}, set(), item.name)
            named |= words & tools.keys()
        self.assertLessEqual({"read_document", "write_document", "ask_user", "move_path", "browser_open", "browser_sign_in", "run_command"}, named)

    def test_the_words_of_buddy_that_they_quote_are_still_the_same(self) -> None:
        source = skills.READY.parent
        for name, words, file, there in (
                ("summarize-document", 'Continue with start_line N', "tools/files.py", "Continue with start_line {number}."),
                ("summarize-document", "`--- Page 3 of 20 ---`", "document_readers.py", "--- Page {number + 1} of {count} ---"),
                ("summarize-document", "`--- Slide 3 ---`", "document_readers.py", "--- Slide {number}"),
                ("check-spreadsheet", '`--- Sheet "May" ---`', "document_readers.py", "--- Sheet {quoted(name)}"),
                ("check-spreadsheet", '"no saved result"', "document_readers.py", "'no saved result'"),
                ("website-to-table", "Use browser_read with part=2 for more", "tools/browser_parts/reading.py", "Use browser_read with part={part + 1} for more."),
                ("website-to-table", '"What it may reach"', "web/static/strings.js", '"set.page.reach": "What it may reach"'),
                ("tidy-folder", "'Approve and stop asking'", "web/static/strings.js", '"ask.offers": "Approve and stop asking"')):
            with self.subTest(words):
                self.assertIn(words, (skills.READY / name / "SKILL.md").read_text("ascii"))
                self.assertIn(there, (source / file).read_text("utf-8"), f"the skill {name} has to change as well")

    def test_the_example_tables_can_be_written(self) -> None:
        count = 0
        for item in self.library.ready_made():
            for block in re.findall(r"^ *```\n(.*?)^ *```$", item.text, re.MULTILINE | re.DOTALL):
                if block.strip().startswith("["):
                    check_sheets(json.loads(block))
                    count += 1
        self.assertEqual(count, 2)

    def test_their_descriptions_all_fit_into_the_prompt(self) -> None:
        for item in self.library.ready_made():
            self.library.add_ready(item.name, item.sha256)
        found, total = self.library.fitting("Make an Excel table from these invoices", 20)
        self.assertEqual((total, found[0].name), (len(self.NAMES), "files-to-excel"))
        text = skills_part(found, total, {}, "mark")
        self.assertEqual([name for name in self.NAMES if f"\n- {name}: " not in text], [])

    def test_adding_approves_exactly_what_was_read(self) -> None:
        item = self.library.ready_made()[0]
        self.assertFalse(item.taken)
        self.assertEqual(self.library.list(), [], "none is there before the user adds it")
        with self.assertRaisesRegex(SkillError, "another one now"):
            self.library.add_ready(item.name, "0" * 64)
        for name in ("no-such-skill", "..", "../ready_skills/tidy-folder"):
            with self.assertRaisesRegex(SkillError, "no ready-made skill"):
                self.library.add_ready(name, item.sha256)
        self.assertEqual(self.library.list(), [])
        self.assertEqual(self.library.add_ready(item.name, item.sha256), item.sha256)
        self.assertEqual(self.library.load(item.name)[0], item.text)
        self.assertEqual([version.how for version in self.library.versions(item.name)], ["ready-made"])
        self.assertTrue(self.library.ready_made()[0].taken)

    def test_the_users_own_skill_is_never_replaced(self) -> None:
        item = self.library.ready_made()[0]
        self.library.edit(item.name, None, {"SKILL.md": "Mine."})
        with self.assertRaisesRegex(SkillError, "already a skill"):
            self.library.add_ready(item.name, item.sha256)
        self.assertEqual(self.library.load(item.name)[0], "Mine.")

    def test_a_changed_copy_stays_and_a_deleted_one_can_come_again(self) -> None:
        item = self.library.ready_made()[0]
        self.library.add_ready(item.name, item.sha256)
        changed = self.library.edit(item.name, item.sha256, {"SKILL.md": item.text + "Ask me first.\n"})
        self.assertEqual(self.library.ready_made()[0].text, item.text, "the one that comes with Buddy stays as it is")
        self.assertEqual(self.library.get(item.name).state, "approved")
        self.library.delete(item.name, changed)
        self.assertFalse(self.library.ready_made()[0].taken)
        self.assertEqual(self.library.add_ready(item.name, item.sha256), item.sha256)

    def test_a_copy_of_buddy_without_them(self) -> None:
        with mock.patch.object(skills, "READY", self.data / "nothing"):
            self.assertEqual(self.library.ready_made(), [])


class RaceTest(ChangeCase):
    def test_readers_see_one_version_and_never_nothing(self) -> None:
        def files(number: int) -> dict[str, Any]:
            return {"SKILL.md": f"{number}", "a.txt": f"{number}", "b/c.txt": f"{number}"}

        sha, problems, stop = self.library.edit("tidy", None, files(0)), [], threading.Event()

        def read() -> None:
            while not stop.is_set():
                try:
                    found = self.library.read("tidy")
                    if len(set(found.values())) != 1 or len(found) != 3:
                        problems.append(found)
                    self.library.load("tidy", "a.txt")
                    if [info.state for info in self.library.list()] != ["approved"]:
                        problems.append(self.library.list())
                except SkillError as exc:
                    problems.append(exc)

        def only_read() -> None:  # without waiting for the lock in list()
            while not stop.is_set():
                try:
                    self.library.read("tidy")
                except SkillError as exc:
                    problems.append(exc)

        threads = [threading.Thread(target=target) for target in (read, only_read, only_read)]
        for thread in threads:
            thread.start()
        move = paths.move_entry

        def slow(source: Path, target: Path, expect: str) -> None:
            move(source, target, expect)
            time.sleep(0.02)

        with mock.patch.object(skills.paths, "move_entry", slow):
            for number in range(1, 25):
                sha = self.library.edit("tidy", sha, files(number))
        stop.set()
        for thread in threads:
            thread.join()
        self.assertEqual(problems, [])

    def test_change_by_hand_in_the_last_moment(self) -> None:
        self.make()
        sha, move = self.sha(), paths.move_entry

        def late(source: Path, target: Path, expect: str) -> None:
            if source.name == "tidy":
                (source / "SKILL.md").write_text("Late.", encoding="utf-8")
            move(source, target, expect)

        for action in (lambda: self.library.edit("tidy", sha, {"SKILL.md": "Mine."}), lambda: self.library.delete("tidy", sha)):
            self.make()
            with mock.patch.object(skills.paths, "move_entry", late), self.assertRaisesRegex(SkillError, "changed in this moment"):
                action()
            self.assertEqual(self.library.review("tidy")[1]["SKILL.md"], "Late.")
            self.assertIsNone(self.store.skill_hash("tidy"))
            self.only("tidy")

    def test_two_changes_from_the_same_page(self) -> None:
        sha, done = self.library.edit("tidy", None, {"SKILL.md": "0"}), []

        def change(number: int) -> None:
            try:
                done.append(self.library.edit("tidy", sha, {"SKILL.md": f"new {number}"}))
            except SkillError:
                pass

        threads = [threading.Thread(target=change, args=(number,)) for number in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual((len(done), self.sha()), (1, done[0]))

    def test_after_a_crash(self) -> None:
        self.make("lost")
        self.make("tidy")
        folder = self.data / "skills"
        (folder / "lost").rename(folder / f".old-{'a' * 12}-lost")
        shutil.copytree(folder / "tidy", folder / f".old-{'b' * 12}-tidy")
        (folder / f".new-{'c' * 12}").mkdir()
        (folder / ".old-mine").mkdir()  # not one of Buddy's
        self.assertEqual([info.name for info in self.library.list()], ["tidy"])
        again = SkillLibrary(self.library._config, self.store)
        self.assertTrue((folder / f".old-{'a' * 12}-lost").exists())  # perhaps another Buddy is at work, so not yet
        again.tidy()
        self.assertEqual([info.name for info in again.list()], ["lost", "tidy"])
        self.only("lost", "tidy", ".old-mine")
        self.assertEqual(len(list((self.data / "trash").iterdir())), 1)

    def test_file_in_use(self) -> None:
        sha = self.library.edit("tidy", None, {"SKILL.md": "One."})
        with open(self.data / "skills" / "tidy" / "SKILL.md", "rb"):
            for action in (lambda: self.library.edit("tidy", sha, {"SKILL.md": "x"}, new_name="b"), lambda: self.library.delete("tidy", sha)):
                with self.assertRaisesRegex(SkillError, "was not"):
                    action()
        self.assertEqual(self.library.load("tidy")[0], "One.")
        self.only("tidy")


class ZipTest(ChangeCase):
    def pack(self, *members: tuple[Any, bytes | str], method: int = zipfile.ZIP_DEFLATED) -> bytes:
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w", method) as archive:
            for name, content in members:
                archive.writestr(name, content)
        return stream.getvalue()

    def test_there_and_back(self) -> None:
        self.make(**{"a__b.txt": "\u015f"})
        (self.data / "skills" / "tidy" / "x.bin").write_bytes(b"\xff\x00")
        self.approve()
        name, data = self.library.export("tidy")
        self.assertEqual((name, data), ("tidy.zip", self.library.export("tidy")[1]))
        found = self.library.look_at_import(data, "whatever.zip")
        self.assertEqual((found.name, found.sha256, found.files["x.bin"], found.notes), ("tidy", self.sha(), None, []))
        self.assertEqual(self.library.import_difference(found.token, "tidy"), (self.sha(), []))
        self.assertEqual(self.library.import_difference(found.token, "copy")[0], None)
        self.library.save_import(found.token, "copy", None)
        self.assertEqual((self.library.get("copy").state, self.how("copy")), ("new", ["imported"]))
        self.assertEqual(self.library.read("copy"), self.library.read("tidy"))
        with self.assertRaisesRegex(SkillError, "no longer there"):
            self.library.save_import(found.token, "copy2", None)

    def test_never_approved_by_itself_and_never_silently_replaced(self) -> None:
        old = self.library.edit("tidy", None, {"SKILL.md": "One."})
        found = self.library.look_at_import(self.pack(("SKILL.md", "Two.")), "C:\\fake\\tidy.zip")
        self.assertEqual(found.name, "tidy")
        with self.assertRaisesRegex(SkillError, "changed after"):
            self.library.save_import(found.token, "tidy", None)
        sha, changes = self.library.import_difference(found.token, "tidy")
        self.assertEqual((sha, [change.change for change in changes]), (old, ["changed"]))
        self.library.save_import(found.token, "tidy", sha)
        self.refused("not approved")
        self.assertEqual(self.how(), ["imported", "edited"])
        self.approve()
        self.assertEqual(self.library.load("tidy")[0], "Two.")
        # The same content as one that was approved under this name, but whose folder is gone, is not approved either.
        shutil.rmtree(self.data / "skills" / "tidy")
        found = self.library.look_at_import(self.pack(("SKILL.md", "Two.")))
        self.library.save_import(found.token, "tidy", None)
        self.refused("not approved")

    def test_names_and_places(self) -> None:
        for members, file_name, name in ((("my-skill/SKILL.md",), "x.zip", "my-skill"), (("My Skill/SKILL.md",), "good.zip", "good"),
                                         (("SKILL.md", "sub/SKILL.md"), "../a b.zip", ""), (("top/SKILL.md", "top/sub/SKILL.md"), "", "top")):
            self.assertEqual(read_zip(self.pack(*((label, "x") for label in members)), file_name)[0], name)
        name, files, notes = read_zip(self.pack(("a/", ""), ("a/SKILL.md", "x"), ("__MACOSX/a/._SKILL.md", "y"), ("a/.DS_Store", "z"), ("a/Desktop.INI", "z")))
        self.assertEqual((name, files, len(notes)), ("a", {"SKILL.md": b"x"}, 1))

    def test_hostile_archives(self) -> None:
        link = zipfile.ZipInfo("a.txt")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        main = ("SKILL.md", "x")
        many = [(f"f{number}", "") for number in range(100)]
        cases = [
            ((main, (link, "../../x")), "a link"), ((("a/SKILL.md", "x"), ("b/SKILL.md", "x")), "several skills"),
            ((("a/SKILL.md", "x"), ("b/x", "x")), "no skill"), ((("x", "x"),), "no skill"), ((("a/b/SKILL.md", "x"),), "no skill"),
            ((main, *many), "more than 100 files"), ((main, ("big", b"0" * 1_000_001)), "larger than"), ((), "no skill"),
            ((("SKILL.md", b"\xff\xfe\x00"),), "not UTF-8"), ((("SKILL.md", ""),), "no content"), ((main, ("A.txt", "1"), ("a.TXT", "2")), "same name"),
            ((main, ("a", "1"), ("a/b", "2")), "same name")]
        for label in ("../x", "/x", "C:/x", "a/../../x", "nul.txt", "a:b", "x.", "a\u202e.txt", "//server/share/x", "skill.MD", "a" * 300,
                      "x.lnk", "a/X.URL", "x.scf", "autorun.inf", "x.library-ms", "x.pif"):
            cases.append(((main, (label, "x")), "cannot be the name"))
        for members, words in cases:
            with self.subTest(words), self.assertRaisesRegex(SkillError, words):
                read_zip(self.pack(*members))
        with self.assertRaisesRegex(SkillError, "way that Buddy does not read"):
            read_zip(self.pack(main, method=zipfile.ZIP_LZMA))
        self.assertFalse((self.data / "skills").exists())

    def test_damage_and_lies(self) -> None:
        good = self.pack(("SKILL.md", "x" * 1000), ("a.txt", "y" * 1000))
        for data in (b"", b"PK", b"x" * 100, good[:200], good[:-30]):
            with self.assertRaisesRegex(SkillError, "damaged, or it is no zip"):
                read_zip(data)
        with self.assertRaisesRegex(SkillError, "larger than 2 MB"):
            read_zip(b"x" * 2_000_001)
        central = good.index(b"PK\1\2")
        locked = bytearray(good)
        locked[central + 8] |= 1
        with self.assertRaisesRegex(SkillError, "password"):
            read_zip(bytes(locked))
        # A bomb that says it is small: 50 MB of zeros, declared as 10 bytes.
        bomb = bytearray(self.pack(("SKILL.md", "x"), ("z", b"\0" * 50_000_000)))
        place = bomb.rindex(b"PK\1\2")
        struct.pack_into("<L", bomb, place + 24, 10)
        with self.assertRaisesRegex(SkillError, "damaged|larger than"):
            read_zip(bytes(bomb))
        honest = self.pack(("SKILL.md", "x"), ("z", b"\0" * 100_000_000))
        self.assertLess(len(honest), 200_000)
        tracemalloc.start()
        try:
            with self.assertRaisesRegex(SkillError, "larger than"):
                read_zip(honest)
            self.assertLess(tracemalloc.get_traced_memory()[1], 5_000_000)  # it stops long before the end
        finally:
            tracemalloc.stop()
        for position in range(0, len(good), 3):
            data = bytearray(good)
            data[position] ^= 0xFF
            try:
                read_zip(bytes(data))
            except SkillError:
                pass

    def test_waiting_imports_are_bounded(self) -> None:
        data = self.pack(("SKILL.md", "x"))
        tokens = [self.library.look_at_import(data).token for _ in range(7)]
        with self.assertRaisesRegex(SkillError, "no longer there"):
            self.library.import_difference(tokens[1], "a")
        self.library.import_difference(tokens[2], "a")
        with mock.patch.object(skills, "WAITING_SECONDS", -1.0), self.assertRaisesRegex(SkillError, "no longer there"):
            self.library.save_import(tokens[6], "a", None)


if __name__ == "__main__":
    unittest.main()
