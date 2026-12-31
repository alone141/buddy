"""Decides whether a tool call runs, asks the user, or is refused.

The decision comes from the tool, its arguments and the user's standing rules. When
anything here is unsure, the answer is ASK. ALLOW needs a clear reason.

What a rule value means:

- ``exact``: the canonical JSON of all arguments plus the workspace.
- ``prefix``: a JSON object with ``argv`` (the first items of an argv list), ``folder`` and ``workspace``. It holds
  only in that folder and workspace, because the same program can do other things elsewhere. Never for a command string.
- ``folder``: a full folder path. Every path that the tool would act on must lie inside it.
- ``host``: one host name, with a port when it is not the usual one. No wildcards.
- ``tool``: one tool of a connector as it is now. The value stands for its definition, and the tool's own offer must
  give the same value, so a changed definition asks again.
- ``any``: every call of the tool. Only for tools that write.

Beside the rules there is one switch, ``set_all_commands``. While it is on, the command tools run without asking, in
every task. It is not a rule: no card offers it, and only the user's page sets it.

A task can belong to a Buddy that may use only some kinds of tools (``Buddy.can``). That comes first and only takes
away: what is left is decided as for every task.
"""

from __future__ import annotations

import copy
import json
import ntpath
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable
from urllib.parse import urlsplit

from . import paths
from .record import Record
from .store import ALL_COMMANDS_KEY
from .types import CAPABILITIES, Decision, Risk, Rule, RuleOffer, Tool, ToolContext, Verdict

if TYPE_CHECKING:
    from .store import Store

_KINDS_BY_RISK = {
    Risk.READ: (),
    Risk.WRITE: ("exact", "folder", "any"),
    Risk.EXECUTE: ("exact", "prefix"),
    Risk.EXTERNAL: ("exact", "host", "tool"),
    Risk.CONTROL: (),
}
# By name, so that no other tool can come under the switch by being like these.
_COMMAND_TOOLS = {"run_command", "start_process", "stop_process"}
# The same switch covers what Buddy does on the allowed sites. Which sites these are is not a question that it answers.
_SITE_TOOLS = {"browser_open", "browser_sign_in", "browser_click", "browser_type", "browser_select", "browser_key", "browser_download"}
# What each tool needs of a Buddy's ``can``. A tool that is not in here is for those who may do everything.
_NEEDS = {
    **dict.fromkeys(("ask_user", "report_progress", "run_subtasks", "say_to_group", "read_group", "suggest_buddy", "search_notes",
                     "read_note", "save_note", "delete_note", "search_tasks", "list_skills", "use_skill", "save_skill", "change_skill", "list_schedules",
                     "add_schedule", "remove_schedule"), None),
    **dict.fromkeys(("read_file", "list_folder", "search_files", "read_document", "add_trigger"), "files"),
    **dict.fromkeys(("write_file", "edit_file", "move_path", "delete_path", "write_document"), "change_files"),
    **dict.fromkeys(("run_command", "start_process", "stop_process", "list_processes", "read_process"), "commands"),
    **dict.fromkeys(("browser_open", "browser_sign_in", "browser_read", "browser_wait", "browser_screenshot", "browser_back",
                     "browser_scroll", "browser_tabs", "browser_click", "browser_type", "browser_select", "browser_key",
                     "browser_download"), "browser"),
    **dict.fromkeys(("desktop_windows", "desktop_screenshot", "desktop_click", "desktop_type", "desktop_key", "desktop_scroll"),
                    "desktop"),
}
ALL_COMMANDS_REASON = "You chose to allow all commands."
_PATH_ARGUMENTS = {
    "path", "paths", "file", "files", "folder", "folders", "directory", "dir", "cwd", "workspace",
    "source", "destination", "src", "dst", "from", "to", "target", "old_path", "new_path",
}
# These act on the entry itself: a link is moved or deleted, not what it points to. They can also take the
# folder of the rule away, so being that folder is not enough: the entry must lie in it.
_ENTRY_TOOLS = {"move_path", "delete_path"}
_URL_ARGUMENTS = {"url", "href", "uri", "address", "host"}
_ARGV_ARGUMENTS = ("argv", "command", "args")
# Arguments that do not change what a command does.
_HARMLESS_COMMAND_ARGUMENTS = {"timeout", "timeout_seconds", "cwd", "description", "reason", "name", "title"}
# These run code given in later arguments, so a prefix says nothing about what runs.
_SHELLS = {
    "cmd", "powershell", "powershell_ise", "pwsh", "bash", "sh", "dash", "zsh", "wsl", "ssh", "wscript", "cscript",
    "mshta", "rundll32", "regsvr32", "msiexec", "forfiles", "conhost", "start", "explorer", "runas", "schtasks",
    "wmic", "env", "busybox",
}
_INTERPRETERS = re.compile(
    r"(python[\d.]*w?|pythonw[\d.]*|py|pyw|node|nodejs|deno|bun|npx|perl[\d.]*|ruby[\d.]*|php[\d.]*|java|javaw|dotnet"
    r"|lua[\d.]*|tclsh|rscript|uv|uvx)")
# A .cmd or .bat file behind a plain name goes through cmd.exe, where these are live.
_SHELL_SYNTAX = re.compile(r"[;|&<>`^%\"\r\n\x00]|\$\(|\$\{")


def canonical_exact(args: dict[str, Any], workspace: Path | str) -> str:
    return json.dumps({"arguments": args, "workspace": str(workspace)}, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"))


def normalise_host(text: str) -> str | None:
    """Lower-case ASCII host from a URL or a bare host. None when it is not one plain host."""
    text = text.strip()
    if not text or re.search(r"[\s\\\x00-\x1f*]", text):
        return None
    try:
        parts = urlsplit(text if "://" in text else "//" + text)
        host, port = parts.hostname, parts.port
        if "@" in parts.netloc or not host:
            return None
        if ":" not in host:
            host = host.rstrip(".").encode("idna").decode("ascii").lower()
    except (ValueError, UnicodeError):
        return None
    if not host:
        return None
    if port is None or (parts.scheme, port) in (("http", 80), ("https", 443)):
        return host
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def resolve_path(text: str, workspace: Path | str, follow_last: bool = True) -> Path | None:
    """The real, link-free path, found the same way as the file tools find it. None when it is refused.

    With ``follow_last`` False, a link in the last position stands for itself.
    """
    try:
        return paths.real_path(paths.normalize(text, workspace), follow_last)
    except (paths.PathError, OSError, ValueError):
        return None


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _argv(args: dict[str, Any]) -> list[str] | None:
    """The argv list, only when the call holds exactly one and no command text beside it."""
    found = [name for name in _ARGV_ARGUMENTS if args.get(name) is not None]
    if len(found) != 1:
        return None
    value = args[found[0]]
    if not isinstance(value, list) or not value or not all(isinstance(item, str) for item in value):
        return None
    others = {name for name, item in args.items() if name != found[0] and item is not None}
    return value if others <= _HARMLESS_COMMAND_ARGUMENTS else None


def _prefix_is_meaningful(prefix: list[str]) -> bool:
    if len(prefix) < 2 or not all(prefix):
        return False
    program = re.split(r"[\\/]", prefix[0].lower())[-1].rstrip(". ")
    extension = ntpath.splitext(program)[1]
    if extension in (".cmd", ".bat", ".ps1", ".vbs", ".js", ".lnk"):
        return False
    if extension in (".exe", ".com"):
        program = program[: -len(extension)]
    if program in _SHELLS:
        return False
    return not (_INTERPRETERS.fullmatch(program) and prefix[1].startswith("-"))


def _parse_prefix(value: str) -> list[str] | None:
    try:
        parsed = json.loads(value)
    except ValueError:
        return None
    if isinstance(parsed, list) and parsed and all(isinstance(item, str) for item in parsed):
        return parsed
    return None


def prefix_value(prefix: list[str], folder: Path | str, workspace: Path | str) -> str:
    return json.dumps({"argv": prefix, "folder": str(folder), "workspace": str(workspace)}, ensure_ascii=False)


def _parse_prefix_rule(value: str) -> tuple[list[str], str, str] | None:
    try:
        parsed = json.loads(value)
    except ValueError:
        return None
    if not isinstance(parsed, dict) or set(parsed) != {"argv", "folder", "workspace"}:
        return None
    prefix, folder, workspace = _parse_prefix(json.dumps(parsed["argv"])), parsed["folder"], parsed["workspace"]
    if prefix is None or not isinstance(folder, str) or not isinstance(workspace, str):
        return None
    return prefix, folder, workspace


def _command_places(args: dict[str, Any], ctx: ToolContext) -> tuple[Path, Path] | None:
    """The real folder that a command runs in, and the real workspace."""
    cwd = args.get("cwd")
    if cwd is not None and not isinstance(cwd, str):
        return None
    folder, workspace = resolve_path(cwd or ".", ctx.workspace), resolve_path(".", ctx.workspace)
    return None if folder is None or workspace is None else (folder, workspace)


@dataclass(frozen=True)
class AllCommands:
    """Whether commands, and steps on the allowed sites, run without asking, and who turned that on when."""

    on: bool
    by: str = ""
    at: float | None = None


def all_commands(store: "Store") -> AllCommands:
    """The state of the switch. Anything but a complete record of turning it on means off."""
    try:
        value = store.get_setting(ALL_COMMANDS_KEY)
    except ValueError:
        return AllCommands(False)
    if not isinstance(value, dict) or value.get("on") is not True:
        return AllCommands(False)
    by, at = value.get("by"), value.get("at")
    if not isinstance(by, str) or not by or not isinstance(at, (int, float)) or isinstance(at, bool):
        return AllCommands(False)
    return AllCommands(True, by, float(at))


def set_all_commands(store: "Store", audit: Any, on: bool, by: str) -> AllCommands:
    """Turn the switch on or off for the user. Never call this for the model. Returns the new state.

    Turning it on is logged first, so it raises ``LogFailure`` and stays off if the log cannot be written.
    Turning it off always takes effect. Repeating the present state changes and logs nothing.
    """
    if not isinstance(on, bool) or not isinstance(by, str) or not by:
        raise ValueError("Say on or off, and who decided it.")
    record, now = Record.of(audit, store), all_commands(store)
    if on and not now.on:
        record.write("policy", None, action="all commands on", by=by)
        store.set_setting(ALL_COMMANDS_KEY, {"on": True, "by": by, "at": time.time()})
    elif now.on and not on:
        store.set_setting(ALL_COMMANDS_KEY, None)
        record.note("policy", None, action="all commands off", by=by)
    return all_commands(store)


def may_use(tool: str, can: frozenset[str] | None) -> bool:
    """Whether a Buddy with these capabilities may use a tool at all. None: the task belongs to no Buddy."""
    if can is None or can >= set(CAPABILITIES):
        return True
    needs = "connectors" if "__" in tool else _NEEDS.get(tool, "everything")
    return needs is None or needs in can


class Policy:
    def __init__(self, store: "Store") -> None:
        self.store = store

    def decide(self, tool: Tool | None, args: dict[str, Any], ctx: ToolContext) -> Decision:
        return self.assess(tool, args, ctx)[0]

    def assess(self, tool: Tool | None, args: dict[str, Any], ctx: ToolContext) -> tuple[Decision, Risk | None]:
        """The decision, and the risk it was based on (None when the risk could not be worked out)."""
        if tool is None:
            return Decision(Verdict.DENY, "There is no tool with this name."), None
        refusal = self.forbidden(tool, args, ctx)
        risk = self.risk_of(tool, args, ctx)
        if refusal is not None:
            return Decision(Verdict.DENY, refusal), risk
        if risk is None:
            return Decision(Verdict.ASK, "Buddy could not work out how risky this is."), None
        if risk is Risk.READ and not tool.always_ask:
            return Decision(Verdict.ALLOW, "Reading is allowed."), risk
        if tool.always_ask or risk is Risk.CONTROL:
            return Decision(Verdict.ASK, "This always needs your approval."), risk

        offered = self._offered(tool, args, ctx)
        for rule in self.store.list_rules():
            if self._matches(rule, tool, risk, args, ctx, offered):
                return Decision(Verdict.ALLOW, f"Allowed by your rule {rule.id}."), risk
        if self._free(tool, risk):
            return Decision(Verdict.ALLOW, ALL_COMMANDS_REASON), risk
        return Decision(Verdict.ASK, f"This is a {risk.value} action.",
                        self._offers(tool, risk, args, ctx, offered)), risk

    def _free(self, tool: Tool, risk: Risk) -> bool:
        covered = risk in (Risk.WRITE, Risk.EXECUTE) if tool.name in _COMMAND_TOOLS else risk is Risk.EXTERNAL and tool.name in _SITE_TOOLS
        return covered and all_commands(self.store).on

    def goes_on(self, tool: Tool, risk: Risk | None) -> bool:
        """Whether a step on a site runs again, without a question, when its page changed just before it and nothing was sent."""
        return risk is Risk.EXTERNAL and not tool.always_ask and tool.name in _SITE_TOOLS and self._free(tool, risk)

    def offers_for(self, tool: Tool, risk: Risk | None, args: dict[str, Any], ctx: ToolContext) -> tuple[RuleOffer, ...]:
        """The rules that a card for this call may offer."""
        if risk is None or risk is Risk.CONTROL or tool.always_ask:
            return ()
        return self._offers(tool, risk, args, ctx, self._offered(tool, args, ctx))

    def forbidden(self, tool: Tool, args: dict[str, Any], ctx: ToolContext) -> str | None:
        """A refusal that nothing overrides, or None. A check that breaks is a refusal."""
        if not may_use(tool.name, self.store.groups.can(ctx.task_id)):
            return (f"The user did not give this Buddy the right to use {tool.name}. Do not look for another way. Say in your "
                    "reply what is needed.")
        if tool.forbid is None:
            return None
        try:
            refusal = tool.forbid(copy.deepcopy(args), ctx)
        except Exception as error:
            return f"Buddy could not check whether this is permitted ({type(error).__name__}: {error})."
        if refusal is None:
            return None
        return str(refusal) or "This is not permitted."

    @staticmethod
    def risk_of(tool: Tool, args: dict[str, Any], ctx: ToolContext) -> Risk | None:
        try:
            risk = tool.risk(copy.deepcopy(args), ctx)
        except Exception:
            return None
        return risk if isinstance(risk, Risk) else None

    @staticmethod
    def _offered(tool: Tool, args: dict[str, Any], ctx: ToolContext) -> list[RuleOffer]:
        if tool.offers is None:
            return []
        try:
            offers = list(tool.offers(copy.deepcopy(args), ctx) or [])
        except Exception:
            return []
        return [offer for offer in offers if isinstance(offer, RuleOffer) and offer.tool == tool.name]

    def _offers(self, tool: Tool, risk: Risk, args: dict[str, Any], ctx: ToolContext,
                offered: list[RuleOffer]) -> tuple[RuleOffer, ...]:
        """The tool's own offers in this module's value format. Drops any that would not cover this call."""
        result: list[RuleOffer] = []
        for offer in offered:
            value: str | None = offer.value
            if offer.match == "exact":
                value = canonical_exact(args, ctx.workspace)
            elif offer.match == "prefix":
                value = self._prefix_value(offer.value, args, ctx)
            elif offer.match == "host":
                value = normalise_host(offer.value)
            if value is None:
                continue
            fixed = RuleOffer(offer.tool, offer.match, value, offer.label)
            rule = Rule("", fixed.tool, fixed.match, fixed.value, 0.0, "")
            if fixed not in result and self._matches(rule, tool, risk, args, ctx, offered):
                result.append(fixed)
        return tuple(result)

    @staticmethod
    def _prefix_value(value: str, args: dict[str, Any], ctx: ToolContext) -> str | None:
        prefix = _parse_prefix(value)
        argv = _argv(args)
        if prefix is None and argv is not None:
            for count in range(1, len(argv) + 1):
                if value in (" ".join(argv[:count]), subprocess.list2cmdline(argv[:count])):
                    prefix = argv[:count]
                    break
        places = _command_places(args, ctx)
        return None if prefix is None or places is None else prefix_value(prefix, *places)

    def _matches(self, rule: Rule, tool: Tool, risk: Risk, args: dict[str, Any], ctx: ToolContext,
                 offered: list[RuleOffer]) -> bool:
        if rule.tool != tool.name or rule.match not in _KINDS_BY_RISK[risk]:
            return False
        if rule.match != "tool" and any(offer.match == "tool" for offer in offered):
            return False  # it only knows the name of the tool, and another connector may have one of the same name
        try:
            if rule.match == "any":
                return True
            if rule.match == "exact":
                return rule.value == canonical_exact(args, ctx.workspace)
            if rule.match == "prefix":
                return self._prefix_matches(rule.value, args, ctx)
            if rule.match == "folder":
                return self._folder_matches(rule.value, tool.name, args, ctx)
            if rule.match == "host":
                return self._host_matches(rule.value, args, offered)
            if rule.match == "tool":
                return bool(rule.value) and any(offer.match == "tool" and offer.value == rule.value for offer in offered)
        except Exception:
            return False
        return False

    @staticmethod
    def _prefix_matches(value: str, args: dict[str, Any], ctx: ToolContext) -> bool:
        rule, argv, places = _parse_prefix_rule(value), _argv(args), _command_places(args, ctx)
        if rule is None or argv is None or places is None:
            return False
        prefix, folder, workspace = rule
        if argv[: len(prefix)] != prefix or not _prefix_is_meaningful(prefix):
            return False
        if any(_SHELL_SYNTAX.search(item) for item in argv):
            return False
        return paths.same_path(places[0], folder) and paths.same_path(places[1], workspace)

    @staticmethod
    def _folder_matches(value: str, tool: str, args: dict[str, Any], ctx: ToolContext) -> bool:
        folder = resolve_path(value, value) if ntpath.isabs(value) else None
        if folder is None:
            return False
        entry = tool in _ENTRY_TOOLS
        checked = 0
        for name, argument in args.items():
            if argument is None:
                continue
            if name.lower() in _PATH_ARGUMENTS or name.lower().endswith(("_path", "_file", "_folder", "_dir")):
                texts = list(_strings(argument))
                if not texts or not isinstance(argument, (str, list)):
                    return False
                for text in texts:
                    path = resolve_path(text, ctx.workspace, follow_last=not entry)
                    if path is None or not paths.is_inside(path, folder):
                        return False
                    if entry and paths.same_path(path, folder):
                        return False
                    checked += 1
            elif any("\n" not in text and re.match(r"([A-Za-z]:|\\\\|//)", text) for text in _strings(argument)):
                return False  # looks like a path under a name this module does not know
        return checked > 0

    @staticmethod
    def _host_matches(value: str, args: dict[str, Any], offered: list[RuleOffer]) -> bool:
        wanted = normalise_host(value)
        # Only the tool knows which page is open, so its own offer must name the host.
        hosts = [normalise_host(offer.value) for offer in offered if offer.match == "host"]
        if wanted is None or not hosts:
            return False
        for name, argument in args.items():
            if name.lower() in _URL_ARGUMENTS and argument is not None:
                hosts.append(normalise_host(argument) if isinstance(argument, str) else None)
        return all(host == wanted for host in hosts)
