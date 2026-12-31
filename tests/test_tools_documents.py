"""read_document and write_document through the real loop, policy and store, and "put back the old one"."""

from __future__ import annotations

import importlib.util
import threading
import unittest
from dataclasses import replace
from typing import Any
from unittest import mock

from buddy import paths
from buddy.tools.browser_parts.errors import BrowserError
from buddy.types import ApprovalStatus, CallState, TaskStatus
from tests import test_documents as documents_test
from tests.test_tools_files import Bench


class Printer:
    """Stands in for the browser. ``print_pdf`` is the function agreed with it."""

    def __init__(self) -> None:
        self.pages: list[str] = []
        self.answer: Any = b"%PDF-1.7 made"

    def print_pdf(self, html: str, *, timeout: float = 60.0, cancel: threading.Event | None = None) -> bytes:
        self.pages.append(html)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class DocumentToolsTest(Bench):
    def setUp(self) -> None:
        super().setUp()
        self.printer = self.services["browser"] = Printer()

    def test_scan_as_pictures(self) -> None:
        if importlib.util.find_spec("pypdf") is None:
            self.skipTest("pypdf is not here")
        pages = [(documents_test.ScanTest.JPEG, documents_test.jpeg()), (documents_test.ScanTest.GREY, bytes(8)), ("/Width 5/Height 5/Filter/JBIG2Decode/ColorSpace/DeviceGray", b"x"), (documents_test.ScanTest.GREY, bytes(8)), (documents_test.ScanTest.GREY, bytes(8))]
        (self.work / "scan.pdf").write_bytes(documents_test.scan(*pages, more="/Rotate 270"))
        self.assertIn("images are turned off in the settings", self.ok("read_document", path="scan.pdf"))
        self.fails("read_document", "images are turned off", path="scan.pdf", pictures_from_page=1)
        config = replace(self.config, api=replace(self.config.api, images=True))
        ctx = replace(self.context(), config=config)
        self.assertIn("call read_document with pictures_from_page", self.call("read_document", ctx, path="scan.pdf").text)
        result = self.call("read_document", ctx, path="scan.pdf", pictures_from_page=1)
        self.assertEqual([picture[:3] for picture in result.images], [b"\xff\xd8\xff", b"\x89PN"])
        self.assertEqual(result.text.split("\n")[1:], [
            "Page 1: picture 1. The page shows it turned to the right by 270 degrees.",
            "Page 2: picture 2. The page shows it turned to the right by 270 degrees.",
            "Page 3: no picture, because it is saved as JBIG2, which Buddy cannot turn into a picture for a model.",
            "[More pages follow. Continue with pictures_from_page=4.]"])
        self.assertFalse(result.is_error)
        last = self.call("read_document", ctx, path="scan.pdf", pictures_from_page=5)
        self.assertEqual((len(last.images), "More pages" in last.text), (1, False))
        self.assertIn("only 5 pages", self.call("read_document", ctx, path="scan.pdf", pictures_from_page=6).text)
        (self.outside / "x.pdf").write_bytes(documents_test.scan(*pages))
        self.fails("read_document", "outside the allowed", path=str(self.outside / "x.pdf"), pictures_from_page=1)

    def test_twenty_pages_as_pictures_for_a_task(self) -> None:
        if importlib.util.find_spec("pypdf") is None:
            self.skipTest("pypdf is not here")
        (self.work / "scan.pdf").write_bytes(documents_test.scan(*[(documents_test.ScanTest.GREY, bytes(8))] * 40))
        self.config = replace(self.config, api=replace(self.config.api, images=True))
        ctx = replace(self.context(), config=self.config)
        title = self.tools["read_document"].summary({"path": "scan.pdf", "pictures_from_page": 4}, ctx)
        self.assertEqual(title, "Look at pages 4 to 6 of scan.pdf as pictures")
        for shown in (0, 17, 18, 20):
            record = mock.Mock(images=["x"] * shown)
            other = mock.Mock(images=["x"] * 50)
            calls = [mock.Mock(id="a", tool="read_document"), mock.Mock(id="b", tool="browser_screenshot")]
            with mock.patch.object(self.store, "calls", return_value=calls), mock.patch.object(self.store, "call_records", return_value={"a": record, "b": other}):
                result = self.call("read_document", ctx, path="scan.pdf", pictures_from_page=1)
            self.assertEqual(len(result.images), min(3, 20 - shown))
            self.assertEqual("already looked at 20 pages" in result.text, shown == 20)

    def test_write_read_and_replace(self) -> None:
        result = self.call("write_document", path="out/a.docx", text="# Title\n\nHello")
        self.assertFalse(result.is_error, result.text)
        self.assertEqual(result.data["files"][0]["change"], "created")
        self.assertIn("Word document, 2 lines of text)\n1\t# Title\n2\tHello", self.ok("read_document", path="out/a.docx"))
        self.assertIn("2\tHello", self.ok("read_document", path="out/a.docx", start_line=2))
        self.fails("read_document", "nothing from line 9", path="out/a.docx", start_line=9)
        entry = self.call("write_document", path="out/a.docx", text="New").data["files"][0]
        self.assertEqual(entry["change"], "changed")
        paths.put_back(self.config, entry["kept"])
        self.assertIn("Hello", self.ok("read_document", path="out/a.docx"))
        self.assertIn("already has", self.ok("write_document", path="out/a.docx", text="# Title\n\nHello"))

    def test_sheet_and_pdf(self) -> None:
        self.ok("write_document", path="a.xlsx", sheets=[{"name": "S", "rows": [["a", {"formula": "1+1"}, "=x"]]}])
        self.assertIn('1: A="a" | B=no saved result (=1+1) | C="=x"', self.ok("read_document", path="a.xlsx"))
        self.ok("write_document", path="a.pdf", text="# Hi <b>")
        self.assertEqual((self.work / "a.pdf").read_bytes(), b"%PDF-1.7 made")
        self.assertIn("<h1>Hi &lt;b&gt;</h1>", self.printer.pages[0])

    def test_pdf_that_cannot_be_made(self) -> None:
        for answer in (BrowserError("No browser was found."), b"oops"):
            self.printer.answer = answer
            self.fails("write_document", "could not be made: No browser|did not return a PDF", path="a.pdf", text="x")
        del self.services["browser"]
        self.fails("write_document", "switched off in the settings", path="a.pdf", text="x")
        self.assertFalse((self.work / "a.pdf").exists())

    def test_refusals(self) -> None:
        good = [{"name": "S", "rows": [["a"]]}]
        for args, words in (({"path": "a.txt", "text": "x"}, "must end in"), ({"path": "a.docx", "sheets": good}, "needs text"),
                            ({"path": "a.xlsx", "text": "x"}, "needs sheets"), ({"path": "a.xlsx"}, "needs sheets"),
                            ({"path": "a.docx", "text": "x", "sheets": good}, "needs text"), ({"path": "a.docx", "text": " "}, "is empty"),
                            ({"path": "../a.docx", "text": "x"}, "outside"), ({"path": ".buddy/a.docx", "text": "x"}, "off limits"),
                            ({"path": "a.docx", "text": "KEY=[redacted]"}, "stands for a secret"),
                            ({"path": "a.docx", "text": "a\0b"}, "cannot hold"),
                            ({"path": "a.xlsx", "sheets": [{"name": "S", "rows": [[{"formula": "WEBSERVICE(A1)"}]]}]}, "not allowed")):
            self.fails("write_document", words, **args)
        self.fails("read_document", "does not exist", path="none.pdf")
        self.fails("read_document", "outside", path="../x.pdf")

    def test_card_shows_everything_and_rule_covers_the_folder(self) -> None:
        sheets = [{"name": "S\u202e", "rows": [["=1+1", 5, {"formula": "SUM(A1)"}, None, True]]}]
        task = self.begin([("write_document", {"path": "b/a.xlsx", "sheets": sheets})])
        self.assertIs(task.status, TaskStatus.WAITING_APPROVAL)
        card = self.pending()
        self.assertIn('--- Sheet S[U+202E]\n1: "=1+1" | 5 | formula =SUM(A1) | null | true', card.detail)
        self.assertIn("invisible or direction-changing", card.detail)
        offer = next(offer for offer in card.offers if offer.match == "folder")
        self.assertIs(self.approve(task, rule=offer).status, TaskStatus.DONE)
        self.assertIs(self.last_call(task).state, CallState.DONE)
        self.assertIs(self.begin([("write_document", {"path": "b/c.docx", "text": "x"})]).status, TaskStatus.DONE)
        self.assertIs(self.begin([("write_document", {"path": "c.docx", "text": "x"})]).status, TaskStatus.WAITING_APPROVAL)
        self.assertIn("Whole content:\nx", self.pending().detail)

    def test_card_warns_of_text_that_starts_like_a_formula(self) -> None:
        rows = [["=1", " +2", "@x", "\uff1d1", "a=b", -5, {"formula": "1+1"}]]
        card = self.detail("write_document", path="a.xlsx", sheets=[{"name": "S", "rows": rows}])
        self.assertIn("Note: 4 text cells start with =, +, - or @. In this file they stay text. Saved as CSV", card)
        self.assertNotIn("Note:", self.detail("write_document", path="a.xlsx", sheets=[{"name": "S", "rows": [["a", -5]]}]))

    def test_changed_after_the_approval(self) -> None:
        self.write("a.docx", b"old")
        task = self.begin([("write_document", {"path": "a.docx", "text": "x"})])
        self.assertIn("All of its present content (3 bytes) goes", self.pending().detail)
        self.write("a.docx", b"newer")
        self.assertIs(self.approve(task).status, TaskStatus.WAITING_APPROVAL)
        self.assertEqual((self.work / "a.docx").read_bytes(), b"newer")

    def test_schema_takes_what_a_model_sends(self) -> None:
        from buddy.loop import schema_problem
        schema = self.tools["write_document"].parameters
        sheets = [{"name": "S", "rows": [["a", 1, 1.5, None, False, {"formula": "A1"}]]}]
        self.assertIsNone(schema_problem(schema, {"path": "a", "sheets": sheets}))
        for bad in ([["a"]], [[{"x": 1}]], "x"):
            self.assertIsNotNone(schema_problem(schema, {"path": "a", "sheets": [{"name": "S", "rows": bad if bad != [["a"]] else [bad]}]}))


class ReportedFilesTest(Bench):
    def files(self, name: str, **args: Any) -> list[dict[str, Any]]:
        result = self.call(name, **args)
        self.assertFalse(result.is_error, result.text)
        return result.data["files"]

    def test_every_tool_reports_what_it_did(self) -> None:
        path = str(self.work / "a.txt")
        entry, = self.files("write_file", path="a.txt", content="one\n")
        self.assertEqual((entry["path"], entry["change"], "kept" in entry), (path, "created", False))
        entry, = self.files("edit_file", path="a.txt", old_string="one", new_string="two")
        self.assertEqual((entry["path"], entry["change"]), (path, "changed"))
        self.assertRegex(entry["sha256"], "^[0-9a-f]{64}$")
        moved = self.files("move_path", source="a.txt", destination="b.txt")
        self.assertEqual(moved, [{"path": path, "change": "deleted"}, {"path": str(self.work / "b.txt"), "change": "created"}])
        self.write("folder/x.txt", "x")
        self.assertTrue(all(entry["folder"] for entry in self.files("move_path", source="folder", destination="other")))
        entry, = self.files("delete_path", path="other")
        self.assertEqual((entry["change"], entry["folder"]), ("deleted", True))
        paths.put_back(self.config, entry["kept"])
        self.assertEqual((self.work / "other/x.txt").read_text(), "x")

    def test_store_keeps_what_the_tool_reported(self) -> None:
        self.write("a.txt", "one\n")
        task = self.begin([("edit_file", {"path": "a.txt", "old_string": "one", "new_string": "two"})],
                          [("edit_file", {"path": "a.txt", "old_string": "two", "new_string": "three"})])
        self.approve(self.approve(task))
        file, = self.store.task_files(task.id)
        self.assertEqual((file.path, file.change), (str(self.work / "a.txt"), "changed"))
        with self.assertRaises(paths.Changed):
            paths.put_back(self.config, file.kept)
        paths.put_back(self.config, file.kept, left=file.sha256)
        self.assertEqual((self.work / "a.txt").read_text(), "one\n")

    def test_card_says_when_the_old_version_is_not_kept(self) -> None:
        self.write("a.txt", "one\n")
        self.write("a.docx", b"old")
        self.assertIn("The old version is kept", self.detail("write_file", path="a.txt", content="two\n"))
        self.assertNotIn("old version", self.detail("write_file", path="new.txt", content="x"))
        with mock.patch.object(paths.shutil, "disk_usage", return_value=mock.Mock(free=1000)):
            # With a rule nobody sees a card, so nothing is lost without a word.
            self.fails("write_file", "was not written: its old version cannot be kept, because there is not enough room",
                       path="a.txt", content="two\n")
            self.assertEqual((self.work / "a.txt").read_text(), "one\n")
            for call in (("write_file", {"path": "a.txt", "content": "two\n"}), ("write_document", {"path": "a.docx", "text": "x"})):
                task = self.begin([call])
                self.assertIn("WARNING: the old version will NOT be kept, because there is not enough room on the disk. This cannot be "
                              "undone.", self.pending().detail)
                self.assertIs(self.approve(task).status, TaskStatus.DONE)
                self.assertIs(self.last_call(task).state, CallState.DONE)
        self.assertEqual((self.work / "a.txt").read_text(), "two\n")
        self.assertFalse((self.data / "trash").exists())

    def test_approval_does_not_cover_a_loss_that_the_card_did_not_name(self) -> None:
        self.write("a.txt", "one\n")
        args = {"path": "a.txt", "content": "WARNING: the old version will NOT be kept\n"}
        self.begin([("write_file", args)])
        approval = self.pending()
        self.store.decide_approval(approval.id, ApprovalStatus.APPROVED, "user")
        ctx = replace(self.context(), call_id=approval.call_id)
        with mock.patch.object(paths.shutil, "disk_usage", return_value=mock.Mock(free=1000)):
            self.assertIn("was not written", self.call("write_file", ctx, **args).text)
        self.assertEqual((self.work / "a.txt").read_text(), "one\n")

    def test_failed_write_keeps_nothing(self) -> None:
        path = self.write("a.txt", "one\n")
        with open(path, "ab"):
            self.fails("write_file", "another program", path="a.txt", content="two\n")
        self.assertEqual(list((self.data / "trash").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
