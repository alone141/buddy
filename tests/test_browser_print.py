"""One PDF from the real hidden browser, read back by the real reader.

Every module whose name starts with test_browser starts a browser. Only one of them may run at a time on a PC.
"""

from __future__ import annotations

import importlib.util
import unittest

from tests import test_browser, test_documents, test_tools_files  # the modules: with a class, its tests would run here again


@unittest.skipIf(importlib.util.find_spec("playwright") is None, "Playwright is not here")
class RealPrintTest(test_tools_files.Bench):
    """One PDF from the real hidden browser, read back by the real reader."""

    def test_pdf_there_and_back(self) -> None:
        if test_browser.playwright_missing() or test_browser.find_test_browser() is None:
            self.skipTest("there is no browser for tests")
        test_documents.setUpModule()
        self.addCleanup(unittest.doModuleCleanups)
        service = self.services["browser"] = test_browser.engine.BrowserService(
            test_browser.make_config(self.root / "browser", []), self.audit, test_browser.SAFE_SWITCHES)
        self.addCleanup(service.stop)
        self.ok("write_document", path="a.pdf", text="# Rapor\n\nTürkçe ığüşöç <b> first\n\n| Ad | N |\n|--|--|\n| x | 5 |\n\n1. one")
        self.assertTrue((self.work / "a.pdf").read_bytes().startswith(b"%PDF-"))
        if importlib.util.find_spec("pypdf") is not None:
            text = self.ok("read_document", path="a.pdf")
            for part in ("PDF, 1 page,", "Rapor", "Türkçe ığüşöç <b> first", "Ad N", "x 5", "1. one"):
                self.assertIn(part, text)


if __name__ == "__main__":
    unittest.main()
