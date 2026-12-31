import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from buddy.policy import (ALL_COMMANDS_KEY, AllCommands, Policy, all_commands, canonical_exact, normalise_host, prefix_value,
                          set_all_commands)
from buddy.record import LogFailure
from buddy.store import Store
from buddy.types import Risk, RuleOffer, Tool, ToolContext, ToolResult, Verdict
from tests.test_store import remove_folder


def make_tool(name, risk, **options):
    given = risk if callable(risk) else lambda args, ctx: risk
    return Tool(name, "", {"type": "object", "properties": {}}, lambda args, ctx: ToolResult("ran"), given,
                lambda args, ctx: name, **options)


class PolicyCase(unittest.TestCase):
    def setUp(self):
        self.folder = Path(os.path.realpath(tempfile.mkdtemp(prefix="buddy-policy-")))
        self.addCleanup(remove_folder, self.folder)
        self.store = Store(self.folder / "data" / "buddy.db")
        self.addCleanup(self.store.close)
        self.work = self.folder / "work"
        self.work.mkdir()
        self.policy = Policy(self.store)
        self.ctx = self.context(self.work)

    def context(self, workspace):
        return ToolContext("t", "c", 0, workspace, None, self.store, None, threading.Event(), {}, 0.0)

    def verdict(self, tool, args, ctx=None):
        return self.policy.decide(tool, args, ctx or self.ctx).verdict

    def allowed(self, tool, args, ctx=None):
        return self.verdict(tool, args, ctx) is Verdict.ALLOW


class BasicTests(PolicyCase):
    def test_reads_run_and_the_rest_asks(self):
        self.assertEqual(self.verdict(make_tool("r", Risk.READ), {}), Verdict.ALLOW)
        for risk in (Risk.WRITE, Risk.EXECUTE, Risk.EXTERNAL, Risk.CONTROL):
            self.assertEqual(self.verdict(make_tool("w", risk), {}), Verdict.ASK)

    def test_never_allow_when_unsure(self):
        def broken(args, ctx):
            raise RuntimeError("no")

        self.store.add_rule("x", "any", "")
        self.assertEqual(self.verdict(None, {}), Verdict.DENY)
        self.assertEqual(self.verdict(make_tool("x", broken), {}), Verdict.ASK)
        self.assertEqual(self.verdict(make_tool("x", lambda args, ctx: "read"), {}), Verdict.ASK)
        self.assertEqual(self.verdict(make_tool("x", lambda args, ctx: None), {}), Verdict.ASK)
        self.assertEqual(self.verdict(make_tool("x", Risk.READ, forbid=broken), {}), Verdict.DENY)
        self.assertEqual(self.verdict(make_tool("y", Risk.WRITE, offers=broken), {}), Verdict.ASK)

    def test_forbid_beats_rules_and_reads(self):
        self.store.add_rule("x", "any", "")
        tool = make_tool("x", Risk.WRITE, forbid=lambda args, ctx: "Outside.")
        self.assertEqual(self.policy.decide(tool, {}, self.ctx).reason, "Outside.")
        self.assertEqual(self.verdict(tool, {}), Verdict.DENY)
        self.assertEqual(self.verdict(make_tool("x", Risk.READ, forbid=lambda args, ctx: ""), {}), Verdict.DENY)

    def test_rules_never_cover_control_or_always_ask(self):
        args = {"a": 1}
        for match, value in (("any", ""), ("exact", canonical_exact(args, self.work))):
            self.store.add_rule("x", match, value)
        offer = [RuleOffer("x", "any", "", "Always")]
        for tool in (make_tool("x", Risk.CONTROL, offers=lambda args, ctx: offer),
                     make_tool("x", Risk.WRITE, offers=lambda args, ctx: offer, always_ask=True),
                     make_tool("x", Risk.READ, always_ask=True)):
            decision = self.policy.decide(tool, args, self.ctx)
            self.assertEqual((decision.verdict, decision.offers), (Verdict.ASK, ()))

    def test_rule_is_for_one_tool(self):
        self.store.add_rule("write_file", "any", "")
        self.assertTrue(self.allowed(make_tool("write_file", Risk.WRITE), {}))
        self.assertFalse(self.allowed(make_tool("delete_path", Risk.WRITE), {}))
        self.assertFalse(self.allowed(make_tool("write_file", Risk.EXECUTE), {}))

    def test_policy_functions_cannot_change_the_arguments(self):
        def nasty(args, ctx):
            args["path"] = "changed"
            return Risk.WRITE

        args = {"path": "a"}
        self.policy.decide(make_tool("x", nasty, offers=lambda args, ctx: args.clear() or []), args, self.ctx)
        self.assertEqual(args, {"path": "a"})

    def test_foreign_or_useless_offers_are_dropped(self):
        offers = [RuleOffer("other", "any", "", "a"), RuleOffer("x", "folder", str(self.folder / "data"), "b"),
                  RuleOffer("x", "folder", str(self.work), "c"), "junk"]
        tool = make_tool("x", Risk.WRITE, offers=lambda args, ctx: offers)
        decision = self.policy.decide(tool, {"path": "a.txt"}, self.ctx)
        self.assertEqual([offer.label for offer in decision.offers], ["c"])


class CommandTests(PolicyCase):
    def setUp(self):
        super().setUp()
        self.tool = make_tool("run_command", Risk.EXECUTE)

    def test_exact(self):
        args = {"command": "git status", "cwd": "."}
        self.store.add_rule("run_command", "exact", canonical_exact(args, self.work))
        self.assertTrue(self.allowed(self.tool, dict(reversed(args.items()))))
        for changed in ({"command": "git status "}, {"command": "git status; del x"}, {"cwd": ".."}, {"env": {"A": "1"}}):
            self.assertFalse(self.allowed(self.tool, {**args, **changed}), changed)
        self.assertFalse(self.allowed(self.tool, args, self.context(self.folder)))

    def test_exact_offer_covers_all_arguments(self):
        tool = make_tool("run_command", Risk.EXECUTE, offers=lambda args, ctx: [
            RuleOffer("run_command", "exact", args["command"], "Always this command")])
        args = {"command": "dir", "cwd": "."}
        (offer,) = self.policy.decide(tool, args, self.ctx).offers
        self.store.add_rule(offer.tool, offer.match, offer.value)
        self.assertTrue(self.allowed(tool, args))
        self.assertFalse(self.allowed(tool, {"command": "dir", "cwd": "sub"}))

    def add_prefix(self, *prefix, folder=None, workspace=None):
        self.store.add_rule("run_command", "prefix", prefix_value(list(prefix), folder or self.work, workspace or self.work))

    def test_prefix_is_tied_to_folder_and_workspace(self):
        (self.work / "sub").mkdir()
        call = {"argv": ["git", "log", "-5"]}
        self.add_prefix("git", "log")
        self.assertTrue(self.allowed(self.tool, call))
        self.assertTrue(self.allowed(self.tool, {**call, "cwd": str(self.work)}))
        self.assertFalse(self.allowed(self.tool, {**call, "cwd": "sub"}))
        self.assertFalse(self.allowed(self.tool, call, self.context(self.folder)))
        self.assertFalse(self.allowed(self.tool, {**call, "cwd": "work"}, self.context(self.folder)))
        tool = make_tool("run_command", Risk.EXECUTE, offers=lambda args, ctx: [
            RuleOffer("run_command", "prefix", '["git", "log"]', "x")])
        (offer,) = self.policy.decide(tool, {**call, "cwd": "sub"}, self.ctx).offers
        self.store.add_rule(offer.tool, offer.match, offer.value)
        self.assertTrue(self.allowed(self.tool, {**call, "cwd": "sub"}))

    def test_prefix_rule_without_a_folder_no_longer_counts(self):
        self.store.add_rule("run_command", "prefix", '["git","log"]')
        self.assertFalse(self.allowed(self.tool, {"argv": ["git", "log"]}))

    def test_prefix_needs_an_argv_list(self):
        self.add_prefix("git", "log")
        self.assertTrue(self.allowed(self.tool, {"argv": ["git", "log", "-5"]}))
        self.assertTrue(self.allowed(self.tool, {"command": ["git", "log"], "timeout": 5, "cwd": "."}))
        for args in (
            {"command": "git log -5"},
            {"command": "git log; del x"},
            {"argv": ["git", "logs"]},
            {"argv": ["git"]},
            {"argv": ["GIT", "log"]},
            {"argv": []},
            {"argv": ["git", "log", 5]},
            {"argv": ["git", "log"], "command": "del x"},
            {"argv": ["git", "log"], "env": {"GIT_PAGER": "evil"}},
            {"argv": ["git", "log"], "stdin": "x"},
            {"argv": ["git", "log"], "cwd": ".."},
            {"argv": ["git", "log"], "cwd": 5},
        ):
            self.assertFalse(self.allowed(self.tool, args), args)

    def test_prefix_and_shell_syntax(self):
        self.add_prefix("git", "log")
        for extra in (";", "a;b", "|", "a|b", "&", "&&", "\n", "a\r\nb", "$(x)", "${x}", ">", "2>x", "<", "`x`", "%PATH%",
                      "^", '"', "\0"):
            self.assertFalse(self.allowed(self.tool, {"argv": ["git", "log", extra]}), repr(extra))

    def test_prefix_never_covers_a_shell(self):
        for prefix in (["cmd", "/c"], ["CMD.EXE", "/c", "dir"], ["C:\\Windows\\System32\\cmd.exe", "/c"],
                       ["powershell", "-Command"], ["pwsh.exe", "-c"], ["cmd.", "/c"], ["python", "-c"], ["py", "-3.13"],
                       ["node", "-e"], ["git"], ["tool.bat", "x"], ["wsl", "ls"], ["", "x"]):
            self.add_prefix(*prefix)
            self.assertFalse(self.allowed(self.tool, {"argv": [*prefix, "x"]}), prefix)

    def test_bad_prefix_values(self):
        folder = json.dumps(str(self.work))
        for value in ("git log", "[]", "{}", "[1]", "", "null", '{"argv": ["git", "log"]}',
                      f'{{"argv": "git", "folder": {folder}, "workspace": {folder}}}',
                      f'{{"argv": ["git", "log"], "folder": {folder}, "workspace": {folder}, "more": 1}}'):
            self.store.add_rule("run_command", "prefix", value)
        self.assertFalse(self.allowed(self.tool, {"argv": ["git", "log"]}))

    def test_prefix_offer_as_text_is_translated(self):
        for value in ("git log", '["git", "log"]'):
            tool = make_tool("run_command", Risk.EXECUTE, offers=lambda args, ctx: [
                RuleOffer("run_command", "prefix", value, "Always git log")])
            (offer,) = self.policy.decide(tool, {"argv": ["git", "log", "-1"]}, self.ctx).offers
            self.assertEqual(json.loads(offer.value), {"argv": ["git", "log"], "folder": str(self.work),
                                                       "workspace": str(self.work)})
            self.assertEqual(self.policy.decide(tool, {"command": "git log -1"}, self.ctx).offers, ())

    def test_wide_rules_do_not_cover_commands(self):
        self.store.add_rule("run_command", "any", "")
        self.store.add_rule("run_command", "folder", str(self.work))
        self.assertFalse(self.allowed(self.tool, {"command": "dir", "cwd": "."}))


class FolderTests(PolicyCase):
    def setUp(self):
        super().setUp()
        self.tool = make_tool("write_file", Risk.WRITE)
        (self.folder / "work-other").mkdir()
        self.store.add_rule("write_file", "folder", str(self.work))

    def test_inside(self):
        for path in ("a.txt", "sub/deep/a.txt", str(self.work / "a.txt"), str(self.work).upper() + "\\A.TXT",
                     "sub\\..\\a.txt", "."):
            self.assertTrue(self.allowed(self.tool, {"path": path, "content": "C:\\x is a path\nand text"}), path)

    def test_outside_or_odd(self):
        for path in ("..\\x", "..\\work-other\\x", str(self.folder / "work-other" / "x"), "sub\\..\\..\\x", "\\x", "C:x",
                     "a.txt:stream", "a.txt::$DATA", "NUL", "con.txt", "a.txt.", "a \\b", "\\\\?\\C:\\x", "\\\\.\\C:", "",
                     "a\0b", "\\\\host\\share\\x"):
            self.assertFalse(self.allowed(self.tool, {"path": path}), repr(path))

    def test_every_path_counts(self):
        outside = str(self.folder / "x")
        for args in ({}, {"content": "x"}, {"path": None}, {"path": 5}, {"path": []}, {"path": {"a": "b"}},
                     {"source": "a", "destination": outside}, {"paths": ["a", outside]}, {"path": "a", "backup_path": outside},
                     {"path": "a", "elsewhere": outside}):
            self.assertFalse(self.allowed(self.tool, args), args)
        self.assertTrue(self.allowed(self.tool, {"source": "a", "destination": "b"}))

    def test_junction_out_of_the_folder(self):
        link = self.work / "link"
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(self.folder / "work-other")],
                              capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual(made.returncode, 0, made.stderr)
        self.addCleanup(os.rmdir, link)
        self.assertFalse(self.allowed(self.tool, {"path": "link\\x.txt"}))

    def junction(self, link, target):
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
        self.addCleanup(lambda: os.path.lexists(link) and os.rmdir(link))

    def test_rule_for_deleting_looks_at_the_link_itself(self):
        inside = self.work / "tmp"
        inside.mkdir()
        self.junction(self.work / "elsewhere", inside)
        self.junction(inside / "out", self.folder / "work-other")
        for name, inner in (("delete_path", {"path": "tmp\\x"}), ("move_path", {"source": "tmp\\x", "destination": "tmp\\y"})):
            self.store.add_rule(name, "folder", str(inside))
            tool, first = make_tool(name, Risk.WRITE), next(iter(inner))
            self.assertTrue(self.allowed(tool, inner), name)
            for path in ("elsewhere", "tmp", "tmp\\.", "TMP", "tmp\\out\\x"):
                self.assertFalse(self.allowed(tool, {**inner, first: path}), (name, path))
            self.assertTrue(self.allowed(tool, {**inner, first: "tmp\\out"}), name)  # removes only the link
        self.assertFalse(self.allowed(make_tool("move_path", Risk.WRITE), {"source": "tmp\\x", "destination": "z"}))

    def test_rule_for_writing_follows_the_link(self):
        self.junction(self.work / "out", self.folder / "work-other")
        self.assertFalse(self.allowed(self.tool, {"path": "out"}))

    def test_rule_value_must_be_a_full_path(self):
        self.store.add_rule("other", "folder", "work")
        self.store.add_rule("other", "folder", "")
        self.assertFalse(self.allowed(make_tool("other", Risk.WRITE), {"path": "a"}))


class HostTests(PolicyCase):
    def tool(self, host, match="host"):
        return make_tool("browser_click", Risk.EXTERNAL, offers=lambda args, ctx: [
            RuleOffer("browser_click", match, host, "Always here")])

    def test_normalise(self):
        for text, expected in (
            ("Intranet.Example", "intranet.example"), ("https://intranet.example/a?b", "intranet.example"),
            ("intranet.example.", "intranet.example"), ("https://intranet.example:443", "intranet.example"),
            ("intranet.example:8080", "intranet.example:8080"), ("http://bücher.example", "xn--bcher-kva.example"),
            ("[::1]:80", "[::1]:80"), ("*.example", None), ("", None), ("a b", None), ("https://", None),
            ("https://good.example@evil.example", None), ("good.example\\@evil.example", None), ("x:99999", None),
        ):
            self.assertEqual(normalise_host(text), expected, text)

    def test_host_rule(self):
        self.store.add_rule("browser_click", "host", "intranet.example")
        self.assertTrue(self.allowed(self.tool("https://INTRANET.example/page"), {"element": 5}))
        for host in ("intranet.example.evil.example", "evil.example", "sub.intranet.example", "intranet.example:8080", ""):
            self.assertFalse(self.allowed(self.tool(host), {"element": 5}), host)
        self.assertFalse(self.allowed(self.tool("intranet.example"), {"url": "https://evil.example"}))
        self.assertFalse(self.allowed(make_tool("browser_click", Risk.EXTERNAL), {"element": 5}))

    def test_wildcard_rule_matches_nothing(self):
        for value in ("*", "*.example", ""):
            self.store.add_rule("browser_click", "host", value)
        self.assertFalse(self.allowed(self.tool("a.example"), {}))


class Log:
    """The one method of the audit log that counts here. ``broken`` is a full disk."""

    def __init__(self, broken=False):
        self.lines, self.broken = [], broken

    def write(self, kind, task_id, **fields):
        if self.broken:
            raise OSError("the disk is full")
        self.lines.append((kind, fields["action"], fields["by"]))


class AllCommandsTests(PolicyCase):
    """The user's switch that lets commands run without asking."""

    COMMANDS = (("run_command", Risk.EXECUTE), ("start_process", Risk.EXECUTE), ("stop_process", Risk.WRITE))

    def switch(self, on=True):
        return set_all_commands(self.store, Log(), on, "page")

    def test_off_by_default_and_read_at_every_decision(self):
        self.assertEqual(all_commands(self.store), AllCommands(False))
        for on in (False, True, False, True):
            self.switch(on)
            for name, risk in self.COMMANDS:
                decision = self.policy.decide(make_tool(name, risk), {"command": "x"}, self.ctx)
                self.assertEqual(decision.verdict, Verdict.ALLOW if on else Verdict.ASK, name)
                if on:
                    self.assertIn("allow all commands", decision.reason)

    def test_nothing_else_changes(self):
        self.switch()
        for name, risk in (("write_file", Risk.WRITE), ("delete_path", Risk.WRITE), ("notes__send", Risk.EXTERNAL),
                           ("browser_click", Risk.WRITE), ("desktop_click", Risk.CONTROL), ("self_test", Risk.EXECUTE), ("new_tool", Risk.EXECUTE),
                           ("Run_Command", Risk.EXECUTE), ("save_skill", Risk.CONTROL)):
            self.assertEqual(self.verdict(make_tool(name, risk), {"command": "x"}), Verdict.ASK, name)

        def broken(args, ctx):
            raise RuntimeError("no")
        for name, _ in self.COMMANDS:
            for risk in (Risk.CONTROL, Risk.EXTERNAL, broken, lambda args, ctx: None):
                self.assertEqual(self.verdict(make_tool(name, risk), {}), Verdict.ASK, name)
            self.assertEqual(self.verdict(make_tool(name, Risk.EXECUTE, always_ask=True), {}), Verdict.ASK)
            for forbid in (lambda args, ctx: "Outside.", broken):
                self.assertEqual(self.verdict(make_tool(name, Risk.EXECUTE, forbid=forbid), {}), Verdict.DENY)

    def test_steps_on_allowed_sites(self):
        for name in ("browser_open", "browser_sign_in", "browser_click", "browser_type", "browser_select", "browser_key", "browser_download"):
            tool = make_tool(name, Risk.EXTERNAL)
            self.switch(False)
            self.assertEqual((self.verdict(tool, {}), self.policy.goes_on(tool, Risk.EXTERNAL)), (Verdict.ASK, False), name)
            self.switch()
            self.assertEqual((self.verdict(tool, {}), self.policy.goes_on(tool, Risk.EXTERNAL)), (Verdict.ALLOW, True), name)
            self.assertEqual(self.verdict(make_tool(name, Risk.EXTERNAL, forbid=lambda args, ctx: "Not one of the allowed sites."), {}), Verdict.DENY)
            for risk in (Risk.CONTROL, None):
                self.assertFalse(self.policy.goes_on(tool, risk))
        self.assertFalse(self.policy.goes_on(make_tool("run_command", Risk.EXECUTE), Risk.EXECUTE))

    def test_a_rule_of_the_user_is_named_first(self):
        """It would cover the call without the switch too, so the log says so."""
        self.switch()
        rule = self.store.add_rule("stop_process", "any", "")
        self.assertIn(rule.id, self.policy.decide(make_tool("stop_process", Risk.WRITE), {}, self.ctx).reason)

    def test_a_damaged_value_is_off(self):
        good = {"on": True, "by": "page", "at": 5.0}
        self.store.set_setting(ALL_COMMANDS_KEY, good)
        self.assertEqual(all_commands(self.store), AllCommands(True, "page", 5.0))
        for value in (True, 1, "on", [], {}, {"on": True}, {**good, "on": 1}, {**good, "on": "true"}, {**good, "on": False},
                      {**good, "by": ""}, {**good, "by": None}, {**good, "at": None}, {**good, "at": True}, {**good, "at": "5"}):
            self.store.set_setting(ALL_COMMANDS_KEY, value)
            self.assertEqual(all_commands(self.store), AllCommands(False), value)
            self.assertEqual(self.verdict(make_tool("run_command", Risk.EXECUTE), {}), Verdict.ASK)
        with self.store._tx() as con:
            con.execute("UPDATE settings SET value='{' WHERE key=?", (ALL_COMMANDS_KEY,))
        self.assertFalse(all_commands(self.store).on)
        self.assertTrue(self.switch().on)  # and it can be turned on properly again

    def test_who_when_the_log_and_the_event(self):
        log, before, start = Log(), time.time(), self.store.last_event_seq()
        first = set_all_commands(self.store, log, True, "page")
        self.assertEqual((first.on, first.by), (True, "page"))
        self.assertTrue(before <= first.at <= time.time())
        self.assertEqual(set_all_commands(self.store, log, True, "somebody"), first)  # nothing new, so nothing changes
        self.assertEqual(all_commands(self.store), first)
        self.assertEqual(set_all_commands(self.store, log, False, "page"), AllCommands(False))
        set_all_commands(self.store, log, False, "page")
        self.assertEqual(log.lines, [("policy", "all commands on", "page"), ("policy", "all commands off", "page")])
        events = [event.payload for event in self.store.events_after(start) if event.kind == "setting"]
        self.assertEqual(events, [{"key": ALL_COMMANDS_KEY}] * 2)
        for on, by in ((1, "page"), ("yes", "page"), (None, "page"), (True, ""), (True, None)):
            with self.assertRaises(ValueError):
                set_all_commands(self.store, log, on, by)
        self.assertFalse(all_commands(self.store).on)

    def test_a_broken_log_keeps_it_off_but_never_keeps_it_on(self):
        with self.assertRaises(LogFailure):
            set_all_commands(self.store, Log(broken=True), True, "page")
        self.assertFalse(all_commands(self.store).on)
        self.switch()
        self.assertFalse(set_all_commands(self.store, Log(broken=True), False, "page").on)
        self.assertFalse(all_commands(self.store).on)

    def test_no_tool_can_reach_it(self):
        """The tools do not even name it, nor anything else with which it could be set."""
        import buddy.tools
        files = list(Path(buddy.tools.__file__).parent.rglob("*.py"))
        self.assertGreater(len(files), 8)
        for path in files:
            text = path.read_text(encoding="utf-8")
            for name in ("all_commands", "set_setting", "add_rule", "decide_approval"):
                self.assertNotIn(name, text, path.name)


if __name__ == "__main__":
    unittest.main()
