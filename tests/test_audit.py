import json
import os
import random
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import quote

from buddy import audit as audit_module
from buddy.audit import AuditLog
from buddy.config import Config, save_api_key
from buddy.types import Risk, RuleOffer

KEY = 'k/9"+x\\Q&z=7'
ROOT = Path(__file__).resolve().parent.parent


class AuditCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        clean = mock.patch.dict(os.environ)
        clean.start()
        self.addCleanup(clean.stop)
        os.environ.pop("BUDDY_API_KEY", None)
        self.config = Config(path=Path(folder.name) / "config.toml", data_dir=Path(folder.name))
        self.log = AuditLog(self.config)

    def files(self):
        return sorted(self.log.folder.glob("*.jsonl"))

    def records(self):
        return [json.loads(line) for path in self.files() for line in path.read_bytes().splitlines()]

    def fail_text(self):
        ok, text = AuditLog(self.config).verify()
        self.assertFalse(ok, text)
        return text


class RedactTests(AuditCase):
    def test_key_in_every_form(self):
        save_api_key(self.config, KEY)
        once = json.dumps(KEY)[1:-1]
        forms = [KEY, once, json.dumps(once)[1:-1], json.dumps(json.dumps(once)[1:-1])[1:-1], KEY.replace("/", "\\/"),
                 "".join(f"\\u{ord(char):04X}" for char in KEY), once.replace("+", "\\u002B").replace("&", "\\u0026"),
                 quote(KEY, safe=""), quote(quote(KEY, safe=""), safe=""), re.sub("%..", lambda found: found[0].lower(), quote(KEY, safe="")),
                 quote(KEY), repr(KEY)[1:-1]]
        for form in forms:
            with self.subTest(form):
                self.assertEqual(self.log.redact(f"<{form}>"), "<[redacted]>")

    def test_key_changed_while_running(self):
        save_api_key(self.config, "first-key-0001")
        self.assertNotIn("first-key-0001", self.log.redact("a first-key-0001"))
        os.environ["BUDDY_API_KEY"] = "second-key-0002"
        self.assertEqual(self.log.redact("first-key-0001 second-key-0002"), "[redacted] [redacted]")

    def test_short_key_leaves_ordinary_text_alone(self):
        for key in ("test", "elevenchars"):
            os.environ["BUDDY_API_KEY"] = key
            log = AuditLog(self.config)
            log.add_secret(key)
            for text in (f"Run the {key}s", f"C:\\work\\{key}\\a.txt", key):
                self.assertEqual(log.mask_secrets(text), text)
                self.assertEqual(log.redact(text), text)
                self.assertEqual(log.mask(text), text)
            self.assertTrue(log.key_unprotected)
            for text in (f"Authorization: Bearer {key}", f'{{"Authorization": "Bearer {key}"}}', f"authorization: {key}",
                         f"bearer {key}, next"):
                self.assertEqual(log.redact(text), text.replace(key, "[redacted]"))
            self.assertEqual(log.redact(f"bearer {key}ing"), f"bearer {key}ing")
            log.write("system", None, api_key=key, headers={"Authorization": key})
            for path in log.folder.glob("*.jsonl"):
                self.assertNotIn(f'"{key}"', path.read_text("utf-8"))

    def test_short_key_in_a_header_in_every_form(self):
        key = 'q/"z+9\\w'
        os.environ["BUDDY_API_KEY"] = key
        header = {"Authorization": f"Bearer {key}", "x": 1}
        for text in (f"Bearer {key}", json.dumps(header), json.dumps(json.dumps(header)),
                     json.dumps(header).replace("/", "\\/"), json.dumps({"authorization": key})):
            shown = self.log.redact(text)
            self.assertIn("[redacted]", shown)
            for piece in ("z+9", "q/", "q\\/"):
                self.assertNotIn(piece, shown, text)
        self.log.add_secret(key)
        for unit in ("bearer ", 'bearer q/"', "authorization:", "authorization: q", "bearer \\"):
            started = time.perf_counter()
            self.log.redact(unit * (1_000_000 // len(unit)))
            self.assertLess(time.perf_counter() - started, 3, unit)

    def test_a_key_of_twelve_characters_is_protected(self):
        self.assertFalse(self.log.key_unprotected)  # there is no key
        os.environ["BUDDY_API_KEY"] = "twelve-chars"
        self.assertFalse(self.log.key_unprotected)
        self.assertEqual(self.log.mask_secrets("a twelve-chars b"), "a [redacted] b")

    def test_sensitive_address_parameters(self):
        for name in ("access_token", "id_token", "refresh_token", "session", "session_id", "SessionId", "session-key", "sid",
                     "PHPSESSID", "connect.sid", "ASP.NET_SessionId", "sig", "signature", "X-Amz-Signature", "SAMLResponse",
                     "SAMLRequest"):
            for before, after in (("https://a.example/p?", "&x=1"), ("https://a.example/p?x=1&", "#top"), ("https://a.example/#", ""),
                                  ("/p?x=1&", " next"), ('{"url": "/p?', '", "b": 1}'), ("/p?x=1\\u0026", "\\u0026y=2")):
                text = f"{before}{name}=aB3%2Fx.y-z{after}"
                self.assertEqual(self.log.redact(text), f"{before}{name}=[redacted]{after}")
                self.assertEqual(self.log.redact(self.log.redact(text)), self.log.redact(text))
                self.assertEqual(self.log.mask_secrets(text), text)  # an approval card shows the full address
        for text, shown in (
                ("https://a.example/p;jsessionid=AB12?x=1", "https://a.example/p;jsessionid=[redacted]?x=1"),
                ("https://a.example/p;JSESSIONID=AB12/q", "https://a.example/p;JSESSIONID=[redacted]/q"),
                ("?next=%2Fb%3Fsid%3Dab%2Fc%26y%3D2&z=1", "?next=%2Fb%3Fsid%3D[redacted]%26y%3D2&z=1"),
                ("/cb?code=abc&state=xyz", "/cb?code=[redacted]&state=xyz"),
                ("/cb?state=xyz&code=abc#f", "/cb?state=xyz&code=[redacted]#f"),
                ("/cb#state=1&code=2 /x?code=3", "/cb#state=1&code=[redacted] /x?code=3")):
            self.assertEqual(self.log.redact(text), shown)
        for text in ("/x?code=TR&lang=en", "/x?code=1 and /y?state=2", "/x?code=1\n&state=2", "sid=5", "my session=1", "?inside=1",
                     "?design=1", "?sid=\nabc", "?error_code=1&state=2", "?session&x=1", "a ? sid : b"):
            self.assertEqual(self.log.redact(text), text)
        self.log.write("tool_proposed", "t", arguments={"url": "https://a.example/?access_token=abc123&x=1"})
        self.assertEqual(self.records()[-1]["fields"]["arguments"]["url"], "https://a.example/?access_token=[redacted]&x=1")

    def test_hidden_parts(self):
        self.log.add_secret("plain-key-1234567890")
        text = "a plain-key-1234567890 b bearer abcdefgh1234 plain-key-1234567890"
        self.assertEqual(self.log.hidden_parts(text), ["plain-key-1234567890", "abcdefgh1234", "plain-key-1234567890"])
        self.assertEqual(self.log.hidden_parts("nothing"), [])

    def test_token_shapes(self):
        for text in ("Authorization: Bearer abc123def456", "authorization: basic dXNlcjpwYXNz",
                     '{"Authorization": "Bearer abcdefghijklmnopqrstuv"}', "sk-abcdefghijklmnop1234",
                     "eyJhbGciOiJI.eyJzdWIiOiIx.c2lnbmF0dXJl"):
            with self.subTest(text):
                shown = self.log.redact(text)
                self.assertIn("[redacted]", shown)
                self.assertNotRegex(shown, r"abc|dXNl|eyJ")

    def test_ordinary_text_is_untouched(self):
        for text in ("The bearer certificates are here", "basic knowledge", "tokens_in = 512", "C:\\work\\a.txt", ""):
            self.assertEqual(self.log.redact(text), text)

    def test_long_input_is_quick(self):
        self.log.add_secret(KEY)
        for text in ("\\" * 200_000, "Bearer " * 30_000, "a" * 500_000, "authorization" * 20_000):
            self.log.redact(text)

    def test_masking_for_a_card_takes_exactly_the_secret(self):
        self.log.add_secret(KEY)
        once = json.dumps(KEY)[1:-1]
        forms = [KEY, once, json.dumps(once)[1:-1], KEY.replace("/", "\\/"), quote(KEY, safe=""), quote(KEY),
                 "".join(f"\\u{ord(char):04x}" for char in KEY)]
        for form in forms:
            for before, after in (("", ""), ("C:\\dir\\", "\\x"), ("a\n", "\nb"), ("\\\\", "\\\\"), ("%", "%"), ("x", "7")):
                with self.subTest(form=form, before=before):
                    self.assertEqual(self.log.mask_secrets(before + form + after, "<S>"), f"{before}<S>{after}")
        self.assertEqual(self.log.mask_secrets(KEY + KEY, "<S>"), "<S><S>")
        # A character that does not belong to the secret means that this is other text, which is shown.
        for other in (KEY.replace("9", "\\9"), KEY.replace("9", "\n9"), KEY[:-1], KEY.upper()):
            self.assertEqual(self.log.mask_secrets(other, "<S>"), other)

    def test_masking_for_a_card_never_guesses(self):
        self.log.add_secret(KEY)
        for text in ("echo bearer\n./out/payload2.ps1\necho done", "bearer =os.environ=x1=None", "sk-abcdefghijklmnop1234",
                     "Authorization: Bearer abc123def456", "eyJhbGciOiJI.eyJzdWIiOiIx.c2lnbmF0dXJl", "[redacted]"):
            self.assertEqual(self.log.mask_secrets(text), text)

    def test_no_pattern_takes_a_line_break_or_a_second_token(self):
        for text in ("echo bearer\n./out/payload2.ps1\necho done", "bearer\r\nabcdefgh1234", "authorization: basic\nabcdefgh1",
                     "authorization\n: token abcdefgh1", "authorization:\ntoken abcdefgh1", "bearer =os.environ=x1=None",
                     "bearer =Policy.always_ask=Policy.forbids=0x0", "sk-abcdefgh\nijklmnop1234", "eyJhbGciOiJI\n.eyJzdWIiOiIx.c2ln"):
            self.assertEqual(self.log.redact(text), text)
        for text, shown in (("bearer abcdefgh12 ijklmnop34", "bearer [redacted] ijklmnop34"),
                            ("bearer abcdefgh12==x=1", "bearer [redacted]x=1"),
                            ("authorization: basic dXNlcjpwYXNz next", "authorization: basic [redacted] next")):
            self.assertEqual(self.log.redact(text), shown)

    def test_random_text_keeps_its_lines_and_words(self):
        chooser = random.Random(20_260)
        pieces = ("bearer", "Bearer", "authorization", ":", "basic", "token", "sk-", "eyJ", ".", "=", "/", "+", "%20", "\\u0020",
                  "\\", '"', " ", "\t", "\n", "\r\n", "\u2028", "abc", "abcdefgh1234", "x1=y2", "./run.ps1", "\x0b")
        for _ in range(4000):
            text = "".join(chooser.choices(pieces, k=chooser.randint(1, 25)))
            self.assertEqual(self.log.mask_secrets(text), text)
            masked = self.log.mask(text)
            self.assertEqual(len(masked), len(text))
            for run in re.finditer(f"{audit_module.MASK}+", masked):
                self.assertRegex(text[run.start():run.end()], r"\A[A-Za-z0-9._~+/\-]+=*\Z", repr(text))

    def test_hostile_text_is_quick(self):
        # Every pattern gets text that starts a match again and again and never completes one.
        self.log.add_secret(KEY)
        self.log.add_secret("plain-key-1234567890")
        units = ("eyJ-", "-eyJ", "eyJaaaaaaaa.", "eyJaaaaaaaa.eyJ-", "bearer+", "bearer ", "bearer%20", "bearer aaaa,",
                 "authorization:", "authorization: basic ", "authorization\\", "sk-", "sk-a ", "\\", "\\u00", "%25", " ",
                 "+", "a", "k", "k/", "plain-key-", "p\\")
        units += ("?sid=", "&access_token=", "&access_token=a", ";jsessionid=", ";jsessionid=a?", "%26sid%3D", "%26sid%3Da%",
                  "&session", "&session_", "?asp.net_", "&x-amz-", "&code=", "&code=a", "&code=a&state=b", "&code=a&state=b ",
                  "&state=")
        texts = [unit * (1_000_000 // len(unit)) for unit in units]
        texts += [start + unit * (1_000_000 // len(unit)) for start in ("bearer", "authorization", "authorization: basic")
                  for unit in (" ", "+", "\\", "\\u0020", "%20")]
        for text in texts:
            started = time.perf_counter()
            self.log.redact(text)
            self.log.mask_secrets(text)
            self.assertLess(time.perf_counter() - started, 3, text[:40])

    def test_mask_keeps_every_other_character_in_place(self):
        self.log.add_secret("plain-key-1234567890")
        text = "a plain-key-1234567890 b Bearer abcdefgh1234\nc eyJhbGciOiJI.eyJzdWIiOiIx.c2ln end"
        masked = self.log.mask(text)
        self.assertEqual(len(masked), len(text))
        for start, end in ((0, 2), (text.index(" b "), text.index("abcdefgh")), (text.index("\nc"), text.index("eyJ")),
                           (text.index(" end"), len(text))):
            self.assertEqual(masked[start:end], text[start:end])
        for secret in ("plain", "7890", "abcdefgh1234", "eyJ", "c2ln"):
            self.assertNotIn(secret, masked)
        self.assertEqual(self.log.mask("nothing here"), "nothing here")

    def test_nested_fields(self):
        save_api_key(self.config, KEY)
        self.log.write("auth", "t1", a=[{"b": (KEY, b"xy")}], **{KEY: 1}, password="pw", tokens_in=7,
                       risk=Risk.READ, offer=RuleOffer("t", "any", KEY, "l"), bad="\ud800", path=Path("x"))
        raw = self.files()[0].read_text("utf-8")
        self.assertNotIn(json.dumps(KEY)[1:-1], raw)
        fields = self.records()[0]["fields"]
        self.assertEqual(fields["a"], [{"b": ["[redacted]", "<2 bytes>"]}])
        self.assertEqual((fields["password"], fields["tokens_in"], fields["risk"]), ("[redacted]", 7, "read"))
        self.assertEqual(fields["offer"]["value"], "[redacted]")
        self.assertTrue(self.log.verify()[0])


class ChainTests(AuditCase):
    def fill(self, count=4):
        for number in range(count):
            self.log.write("task", "t", number=number, text="çok\u2028 satır\n")

    def edit(self, change):
        path = self.files()[0]
        lines = path.read_bytes().splitlines(keepends=True)
        path.write_bytes(b"".join(change(lines)))

    def test_empty_and_intact(self):
        self.assertTrue(self.log.verify()[0])
        self.fill()
        self.assertEqual(self.log.verify(), (True, "The audit log is intact: 4 lines in 1 files."))

    def test_edit_is_found(self):
        self.fill()
        self.edit(lambda lines: [lines[0], lines[1].replace(b'"number":1', b'"number":9'), *lines[2:]])
        self.assertIn("line 2 was changed", self.fail_text())

    def test_removed_reordered_and_cut_lines_are_found(self):
        for change, expected in ((lambda l: [l[0], *l[2:]], "line 2"), (lambda l: [l[1], l[0], *l[2:]], "missing"),
                                 (lambda l: l[1:], "missing"), (lambda l: l[:-1], "newest lines"),
                                 (lambda l: [*l[:-1], l[-1][:-5]], "damaged")):
            with self.subTest(expected):
                self.setUp()
                self.fill()
                self.edit(change)
                self.assertIn(expected, self.fail_text())

    def test_days_are_chained_and_the_clock_may_go_back(self):
        with mock.patch.object(audit_module, "datetime", wraps=audit_module.datetime) as clock:
            real = audit_module.datetime.now()
            for day in (1, 2, 1):
                clock.now.side_effect = lambda *_, day=day: real.replace(year=2030, month=1, day=day)
                self.fill(1)
        self.assertEqual([path.name for path in self.files()], ["2030-01-01.jsonl", "2030-01-02.jsonl"])
        self.assertTrue(AuditLog(self.config).verify()[0])
        self.files()[0].unlink()
        self.assertIn("earlier files are missing", self.fail_text())

    def test_continues_after_an_unfinished_line(self):
        self.fill(2)
        with open(self.files()[0], "ab") as file:
            file.write(b'{"time":"half')
        again = AuditLog(self.config)
        again.write("system", None, event="start")
        self.assertEqual(again.verify(), (True, "The audit log is intact: 4 lines in 1 files."))
        self.assertEqual(self.records()[2]["fields"]["event"], "removed_unfinished_line")

    def test_threads_and_two_logs(self):
        other = AuditLog(self.config)
        threads = [threading.Thread(target=lambda log=log: [log.write("task", None, n=n) for n in range(15)])
                   for log in (self.log, other) * 3]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(self.log.verify(), (True, "The audit log is intact: 90 lines in 1 files."))

    def hold(self, path, seconds):
        """Open a file the way a careless backup program does: nobody else may use it."""
        import _winapi
        handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
        timer = threading.Timer(seconds, _winapi.CloseHandle, (handle,))
        timer.start()
        self.addCleanup(timer.join)

    def test_waits_for_a_program_that_holds_a_file_of_the_log(self):
        self.fill(1)
        for name in (self.files()[0].name, "head", ".lock"):
            with self.subTest(name):
                self.hold(self.log.folder / name, 0.6)
                AuditLog(self.config).write("task", "t", held=name)
        self.assertEqual(self.log.verify(), (True, "The audit log is intact: 4 lines in 1 files."))

    def test_gives_up_when_the_file_stays_held(self):
        self.fill(1)
        self.hold(self.files()[0], 1.5)
        with mock.patch.object(audit_module, "_OPEN_WAIT_SECONDS", 0.3, create=True), self.assertRaises(OSError):
            self.log.write("task", "t")

    def test_two_processes(self):
        code = (f"import sys,pathlib\nsys.path.insert(0, {str(ROOT)!r})\nfrom buddy.audit import AuditLog\nfrom buddy.config import Config\n"
                "log = AuditLog(Config(data_dir=pathlib.Path(sys.argv[1])))\n"
                "for n in range(20): log.write('system', None, n=n)\n")
        children = [subprocess.Popen([sys.executable, "-c", code, str(self.config.data_dir)], cwd=ROOT)
                    for _ in range(3)]
        self.assertEqual([child.wait(60) for child in children], [0, 0, 0])
        self.assertEqual(self.log.verify(), (True, "The audit log is intact: 60 lines in 1 files."))


if __name__ == "__main__":
    unittest.main()
