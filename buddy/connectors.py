"""Connectors: programs and addresses that give Buddy more tools, over the Model Context Protocol.

The user adds each one in Settings: first the exact command or address, then its tools one by one. Nothing runs
before the first yes, and no tool is used before the second. A program, script or start folder that Buddy's own file
tools could change is refused, since a yes to writing a file would become a yes to running it. Rules and waiting cards
belong to one connector exactly as the user confirmed it (``Saved.identity``). Buddy works from its own copy of what the user has
seen. When a tool, the program or a file named in the command is different later, it stays off until the user has
looked again. What a connector says about itself is foreign text and grants nothing.

A program runs as the Windows account that Buddy uses. Buddy can end it, but cannot hold it back.
"""

from __future__ import annotations

import base64
import difflib
import hashlib
import json
import ntpath
import os
import re
import secrets
import threading
import time
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from . import paths
from .config import _dpapi, _replace_file, is_loopback
from .connector_protocol import AddressTransport, Client, ConnectorError, Ended, ProgramTransport, Stopped, Transport, header_marks, is_strict
from .paths import PathError
from .processes import ProcessError, ProcessManager, child_environment, command_text, find_program

if TYPE_CHECKING:
    from .config import Config
    from .store import Store

SETTING = "connectors"
SWITCH = "connectors.on"  # nothing runs without it; it is taken away when an older database is put back
MAX_CONNECTORS = 20
MAX_TOOLS = 40  # of one connector
MAX_TOOLS_IN_ALL = 100
MAX_DESCRIPTION = 1_000
MAX_SCHEMA = 20_000
MAX_PICTURE = 5_000_000
MAX_HASHED = 500_000_000
MEMORY = 2_000_000_000
IDLE_SECONDS = 600.0
LOOK_AGAIN_SECONDS = 300.0  # the list of tools is read again after this, where the connector does not announce changes
CALLS_AT_ONCE = 4
CRASHES, CRASH_SECONDS = 3, 600.0
CHARS_PER_TOKEN = 3.2

_ID = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,18}[a-z0-9])?")
_VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,99}")
_HEADER = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,99}")
_KEY_NAME = re.compile(r"(?i)(?:key|token|secret|password|passwd|auth)(?:=|\", \")[^\s\"&]{8,}")  # an argument or a part of an address
_ARGUMENT = re.compile(r"[a-zA-Z0-9_.-]{1,64}")  # what the services that run models accept as a name
_BY_NAME = {"npx", "npm", "pnpm", "yarn", "bunx", "bun", "deno", "uvx", "uv", "pipx", "dotnet", "dnx"}  # start something by its name
_INTERPRETER = re.compile(r"(?i)(?:pythonw?|pyw?|pypy|node|deno|bun|ruby|perl|php|javaw?|lua|rscript|powershell|pwsh|cmd|[wc]script|bash|sh)[\d.]*")
_RUN_BY_FOLDER = ("__main__.py", "__init__.py", "package.json", "deno.json", "index.js", "index.mjs", "index.cjs", "index.ts")
_CODE_FOLLOWS = {"-m", "-c", "-e", "-p", "--eval", "--print", "-command", "-encodedcommand"}
_LEFT_OUT_ENDINGS = ("", ".js", ".mjs", ".cjs", ".json", ".node", ".ts", ".py")  # an interpreter may add one of these
_OWN_HEADERS = {"host", "content-length", "content-type", "accept", "transfer-encoding", "connection",
                "user-agent"}


class ConnectorChanged(ConnectorError):
    """The connector is not the one that a window showed. Nothing was changed."""

    def __init__(self) -> None:
        super().__init__("This connector was changed in another window, so nothing was changed here. Look at it again.")


class InReach(ConnectorError):
    """Buddy's own tools could change what would run."""


@dataclass(frozen=True)
class Spec:
    """What the user enters. Values of keys are never part of it."""

    id: str
    kind: str  # "program" | "address"
    argv: tuple[str, ...] = ()
    folder: str = ""
    variables: tuple[str, ...] = ()  # environment variables whose values are keys
    url: str = ""
    header: str = ""  # the header that carries the key, for example Authorization
    seconds: int = 120  # for one call


@dataclass(frozen=True)
class Plan:
    """What would run, for the user to confirm. ``mark`` identifies exactly this."""

    spec: Spec
    text: str
    warnings: tuple[str, ...]
    files: dict[str, str]  # path to SHA-256
    mark: str
    program: str = ""
    folder: str = ""


@dataclass(frozen=True)
class Definition:
    """A tool as the user saw it."""

    name: str  # the connector's own name for it
    description: str
    schema: dict[str, Any]
    mark: str  # SHA-256 over all of it
    headers: list[Any] = field(default_factory=list)  # arguments that a modern address wants as HTTP headers as well


@dataclass
class Saved:
    spec: Spec
    files: dict[str, str]
    plan: str  # the mark of the confirmed plan
    on: bool
    tools: dict[str, Definition]  # those that the user chose
    seen: dict[str, str] = field(default_factory=dict)  # name to mark of tools that the user looked at and left out
    problem: str = ""  # why it is paused; the user has to act
    made: str = ""  # a random mark from when it was added

    @property
    def identity(self) -> str:
        """Changes with every new adding, and with the command, folder, checked files, address or keys' names."""
        return hashlib.sha256(json.dumps([self.made, self.plan]).encode()).hexdigest()


@dataclass
class _Running:
    client: Client
    used: float
    calls: threading.Semaphore
    looked: float  # when its list of tools was read
    stops: int  # how often the user had stopped everything before it started
    active: int = 0


# --- Foreign definitions -----------------------------------------------------


_TYPES = {"object", "array", "string", "boolean", "integer", "number", "null"}


def clean_schema(value: Any, depth: int = 0) -> dict[str, Any]:
    """The parts of a JSON Schema that Buddy can check, in a shape that its own check cannot trip over."""
    if not isinstance(value, dict) or depth > 12:
        return {}
    clean: dict[str, Any] = {}
    for key, item in value.items():
        if key == "type":
            kinds = [item] if isinstance(item, str) else item
            if isinstance(kinds, list) and kinds and all(isinstance(kind, str) and kind in _TYPES for kind in kinds):
                clean[key] = item
        elif key == "properties":
            if isinstance(item, dict):
                clean[key] = {str(name): clean_schema(rule, depth + 1) for name, rule in item.items()}
        elif key == "required":
            if isinstance(item, list):
                clean[key] = [name for name in item if isinstance(name, str)]
        elif key == "additionalProperties":
            clean[key] = item if isinstance(item, bool) else clean_schema(item, depth + 1)
        elif key == "items":
            if isinstance(item, dict):
                clean[key] = clean_schema(item, depth + 1)
        elif key in ("anyOf", "oneOf"):
            if isinstance(item, list) and item and all(isinstance(option, dict) for option in item):
                clean[key] = [clean_schema(option, depth + 1) for option in item]
        elif key == "enum":
            if isinstance(item, list) and item:
                clean[key] = item
        elif key in ("const", "default", "examples"):
            clean[key] = item
        elif key in ("minimum", "maximum"):
            if isinstance(item, (int, float)) and not isinstance(item, bool):
                clean[key] = item
        elif key in ("minLength", "maxLength", "minItems", "maxItems"):
            if isinstance(item, int) and not isinstance(item, bool) and item >= 0:
                clean[key] = item
        elif key in ("description", "title"):
            if isinstance(item, str):
                clean[key] = _visible(item[:MAX_DESCRIPTION])
        elif key in ("format", "pattern"):
            if isinstance(item, str):
                clean[key] = item[:MAX_DESCRIPTION]
    return clean


def _visible(text: str) -> str:
    from .tools import visible

    return visible(text)


def _odd_name(schema: Mapping[str, Any], top: bool = True) -> bool:
    """Whether an argument has a name that would make a service refuse the whole request."""
    names = schema.get("properties", {})
    if any(not (_ARGUMENT.fullmatch(name) if top else 0 < len(name) <= 200 and name.isprintable()) for name in names):
        return True
    inner = [*names.values(), schema.get("items"), schema.get("additionalProperties"), *schema.get("anyOf", []), *schema.get("oneOf", [])]
    return any(_odd_name(part, False) for part in inner if isinstance(part, dict))


def read_definition(tool: Mapping[str, Any], with_headers: bool = False) -> Definition:
    """A tool from a connector's list. Raises ValueError with the reason when Buddy cannot use it."""
    name, text = tool.get("name"), tool.get("description")
    if not isinstance(name, str) or not 0 < len(name) <= 128 or not name.isprintable():
        raise ValueError("its name is not usable")
    execution = tool.get("execution")
    if isinstance(execution, dict) and execution.get("taskSupport") == "required":
        raise ValueError("it only runs as a task of the protocol, which Buddy does not support")
    try:
        schema = clean_schema(tool.get("inputSchema"))
        schema["type"] = "object"
        schema.setdefault("properties", {})
        schema.setdefault("additionalProperties", True)  # the standard's meaning; Buddy's own tools are stricter
        size = len(json.dumps(schema))
        strict = is_strict(tool)
        # Over the whole foreign entry, also over parts that Buddy does not show or use.
        mark = hashlib.sha256(json.dumps(tool, sort_keys=True).encode()).hexdigest()
    except (TypeError, ValueError, RecursionError):
        raise ValueError("the description of its arguments is damaged") from None
    if not strict:
        raise ValueError("it holds numbers or characters that JSON does not allow")
    if _odd_name(schema):
        raise ValueError("one of its arguments has a name that cannot be used")
    if size > MAX_SCHEMA:
        raise ValueError("the description of its arguments is too large")
    try:
        headers = [[way, header] for way, header in header_marks(tool.get("inputSchema"))]
    except ValueError:
        if with_headers:
            raise
        headers = []  # only matters for a modern address
    description = text if isinstance(text, str) else ""
    if len(description) > MAX_DESCRIPTION:
        description = description[:MAX_DESCRIPTION] + " [cut by Buddy]"
    return Definition(name, description, schema, mark, headers)


def tool_name(connector: str, name: str, taken: set[str]) -> str:
    """The name that the model uses: letters, digits, "_" and "-", at most 64 characters, and used once."""
    made = f"{connector}__{re.sub(r'[^A-Za-z0-9_-]', '_', name)}"
    if len(made) > 64 or made in taken or not made.endswith(f"__{name}"):
        made = f"{made[:55]}_{hashlib.sha256(name.encode('utf-8', 'surrogatepass')).hexdigest()[:8]}"
    return made


def _operand(program: str, arguments: Sequence[str], folder: str) -> str | None:
    """The first argument of an interpreter that names a place. That is what it runs; what comes later is data for it."""
    if not _INTERPRETER.fullmatch(ntpath.splitext(ntpath.basename(program))[0]):
        return None
    for part in arguments:
        if part.lower() in _CODE_FOLLOWS:
            return None  # a module by its name, or the program itself as a text; the page warns of that
        if part.startswith("-") or re.fullmatch(r"/\w{1,3}", part):
            continue
        if re.search(r"[\\/]", part) or ntpath.splitext(part)[1] or os.path.exists(ntpath.join(folder, part)):
            return part  # and not only the value of an option, such as "ignore" after -W
    return None


def _places_in(part: str, folder: str) -> set[str]:
    """Every path that an argument may hold, also behind an option such as --root= or -r, or several with semicolons."""
    texts = {part, part.partition("=")[2], part.lstrip("@")}
    inner = re.search(r"[A-Za-z]:[\\/].*|\\\\[^\\/].*", part)
    if inner:
        texts.add(inner[0])
    texts |= {piece for text in list(texts) for piece in text.split(";")}
    return {ntpath.normpath(ntpath.join(folder, text.strip('"'))) for text in texts if text.strip('"') and "\0" not in text}


# --- The service -------------------------------------------------------------


class ConnectorService:
    """All connectors of this Buddy. Safe to use from many threads."""

    def __init__(self, config: Config, store: Store, audit: Any, processes: ProcessManager) -> None:
        self._config, self._store, self._audit, self._processes = config, store, audit, processes
        self._lock = threading.RLock()
        self._starting: dict[str, threading.Lock] = {}
        self._running: dict[str, _Running] = {}
        self._crashes: dict[str, list[float]] = {}
        self._logs: dict[str, str] = {}
        self._news: dict[str, dict[str, Definition]] = {}  # what a connector offers now, where it differs
        self._tried: dict[str, dict[str, Definition]] = {}  # by plan mark: what a trial run showed the user
        self._greet_first: set[str] = set()  # plan marks of programs that end when they are asked which kind they are
        self._ending = threading.Event()
        for connector in self._load():
            self._register(self._read_keys(connector))
        threading.Thread(target=self._sweep, name="connectors", daemon=True).start()

    # What is saved

    def _load(self) -> dict[str, Saved]:
        found: dict[str, Saved] = {}
        try:
            for name, item in (self._store.get_setting(SETTING) or {}).items():
                spec = item["spec"]
                found[name] = Saved(
                    Spec(**{**spec, "argv": tuple(spec["argv"]), "variables": tuple(spec["variables"])}), item["files"],
                    item["plan"], item["on"] is True, {tool["name"]: Definition(**tool) for tool in item["tools"]},
                    dict(item.get("seen", {})), str(item.get("problem", "")), str(item.get("made", "")))
        except (ValueError, KeyError, TypeError, AttributeError):
            return {}  # damaged, or from a newer Buddy: nothing runs
        return found

    def _save(self, connectors: Mapping[str, Saved]) -> None:
        self._store.set_setting(SETTING, {name: {
            "spec": asdict(item.spec), "files": item.files, "plan": item.plan, "on": item.on,
            "tools": [asdict(tool) for tool in item.tools.values()], "seen": item.seen, "problem": item.problem,
            "made": item.made}
            for name, item in connectors.items()} or None)

    def _get(self, connector: str) -> Saved:
        saved = self._load().get(connector)
        if saved is None:
            raise ConnectorError("There is no such connector.")
        return saved

    def _check_shown(self, connector: str, identity: str | None) -> None:
        """Whether it is still the connector that a window showed. The lock is held.

        ``identity`` is that of ``overview``, "" when the window showed none with this name, or None to change it anyway.
        """
        saved = self._load().get(connector)
        if identity is not None and identity != (saved.identity if saved else ""):
            raise ConnectorChanged

    def _change(self, connector: str, **values: Any) -> None:
        with self._lock:
            saved = self._load()
            if connector not in saved:
                raise ConnectorError("There is no such connector.")
            for name, value in values.items():
                setattr(saved[connector], name, value)
            self._save(saved)

    @property
    def on(self) -> bool:
        return not self._ending.is_set() and self._store.get_setting(SWITCH) is True

    def _log(self, action: str, connector: str | None, **more: Any) -> None:
        self._audit.write("system", None, action=action, connector=connector, **more)

    # Keys

    def _key_file(self, connector: str) -> Path:
        return self._config.data_dir / "connectors" / f"{connector}.dpapi"

    def _read_keys(self, connector: str) -> dict[str, str]:
        """The keys that were saved for the connector as it is. Those of another state of it do not count."""
        saved = self._load().get(connector)
        try:
            value = json.loads(_dpapi(self._key_file(connector).read_bytes(), protect=False))
            if saved is None or value["made"] != saved.made:
                return {}
            return {str(name): str(text) for name, text in value["keys"].items()}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return {}

    def _kept_keys(self, spec: Spec, given: Mapping[str, str]) -> dict[str, str]:
        """The saved keys, if they were entered for exactly this address or command. Raises when one has to be entered again."""
        saved = self._load().get(spec.id)
        if saved is None:
            return {}
        keys = self._read_keys(spec.id)
        names = set(spec.variables) if spec.kind == "program" else {spec.header} - {""}
        old = saved.spec
        if (old.kind, old.argv, old.folder, old.url, old.header) == (spec.kind, spec.argv, spec.folder, spec.url, spec.header):
            return {name: text for name, text in keys.items() if name in names}
        if keys and names - set(given):
            raise ConnectorError(f"Enter the key {', '.join(sorted(names - set(given)))} again. The saved one belongs to what the "
                                 "connector was before, and Buddy does not send it anywhere else.")
        return {}

    def _register(self, keys: Mapping[str, str]) -> None:
        for text in keys.values():
            self._audit.add_secret(text)
            self._audit.add_secret(text.rpartition(" ")[2])  # "Bearer abc": the token alone as well

    @staticmethod
    def _check_keys(spec: Spec, keys: Mapping[str, str]) -> None:
        names = set(spec.variables) if spec.kind == "program" else {spec.header} - {""}
        if set(keys) - names:
            raise ConnectorError("A key was given for a name that the connector does not have.")
        for text in keys.values():
            if not text.strip() or len(text) > 8_000 or not all(" " <= char <= "~" for char in text):
                raise ConnectorError("A key is empty, too long, or contains a character that a key cannot have.")

    def _write_keys(self, spec: Spec, keys: Mapping[str, str], made: str) -> None:
        self._check_keys(spec, keys)
        self._register(keys)
        _replace_file(self._key_file(spec.id), _dpapi(json.dumps({"made": made, "keys": dict(keys)}).encode(), protect=True))

    # The first yes: what runs

    def plan(self, spec: Spec) -> Plan:
        """Check what the user entered, and say exactly what would run. Nothing runs here."""
        if not _ID.fullmatch(spec.id):
            raise ConnectorError("The name may have 1 to 20 small letters, digits and dashes.")
        if not 1 <= spec.seconds <= self._config.limits.max_command_timeout:
            raise ConnectorError(f"The time for a call must be 1 to {self._config.limits.max_command_timeout} seconds.")
        if spec.kind == "program":
            return self._plan_program(spec)
        if spec.kind == "address":
            return self._plan_address(spec)
        raise ConnectorError("A connector is a program or an address.")

    def _plan_program(self, spec: Spec) -> Plan:
        if not spec.argv or not spec.argv[0] or any("\0" in part for part in spec.argv):
            raise ConnectorError("Name the program.")
        folder = spec.folder or str(paths.data_folder(self._config) / "connector-start" / spec.id)
        if spec.folder and (not ntpath.isabs(folder) or not os.path.isdir(folder)):
            raise ConnectorError(f"The folder {folder} does not exist.")
        for name in spec.variables:
            if not _VARIABLE.fullmatch(name) or name.upper().startswith("BUDDY_") or name.upper() == "PATH":
                raise ConnectorError(f"{name[:60]!r} cannot be the name of a variable for a key.")
        try:
            program = find_program(spec.argv[0], folder, child_environment(self._config))
        except ProcessError as exc:
            raise ConnectorError(str(exc)) from None
        files, warnings = {program: self._hash(program)}, []
        first = _operand(program, spec.argv[1:], folder)
        others: list[tuple[str, bool]] = []  # places that are no files, and whether they are what an interpreter runs
        for part in spec.argv[1:]:
            runs = part is first
            for path in _places_in(part, folder):
                there = [path + ending for ending in (_LEFT_OUT_ENDINGS if runs else ("",)) if os.path.isfile(path + ending)]
                if runs and not there:
                    there = [name for name in (ntpath.join(path, name) for name in _RUN_BY_FOLDER) if os.path.isfile(name)]
                for name in there:
                    files[name] = self._hash(name)
                if not there:
                    others.append((path, runs))
        self._refuse_in_reach(folder, files, warnings)
        self._look_at_places(others, warnings)
        warnings.append(f"Buddy checks only the files listed here. Buddy does not check what the program loads besides {'them' if len(files) > 1 else 'it'}, "
                        "such as modules, packages and settings.")
        stem = ntpath.splitext(ntpath.basename(program))[0].lower()
        if "-m" in spec.argv[1:] or stem in _BY_NAME or any(ntpath.splitext(ntpath.basename(part))[0].lower() in _BY_NAME for part in spec.argv[1:]):
            warnings.append("This command loads a program by its name, and may even download it. Buddy cannot tell which one, or whether it is "
                            "still the same the next time.")
        warnings.append("The program runs as your Windows account. It can reach everything that you can.")
        self._warn_of_keys(json.dumps(spec.argv, ensure_ascii=False), warnings)
        listed = "\n".join(f"  {number}: {json.dumps(part, ensure_ascii=False)}" for number, part in enumerate(spec.argv[1:], 1))
        text = (f"Program: {program}\nArguments:\n{listed or '  none'}\nFolder: {folder}\n"
                f"Keys as variables: {', '.join(spec.variables) or 'none'}\nChecked files:\n"
                + "\n".join(f"  {path}\n    SHA-256 {value}" for path, value in sorted(files.items())))
        return self._planned(spec, text, warnings, files, program, folder)

    def _plan_address(self, spec: Spec) -> Plan:
        try:
            parts = urlsplit(spec.url)
            port = parts.port or (443 if parts.scheme == "https" else 80)
        except ValueError:
            raise ConnectorError("This is not a valid address.") from None
        host = parts.hostname or ""
        if parts.scheme not in ("http", "https") or not host or parts.username is not None or parts.password is not None \
                or parts.fragment or not all("!" <= char <= "~" for char in spec.url):
            raise ConnectorError("Give a full address that starts with https://, without a user name, a password or #.")
        if parts.scheme == "http" and not is_loopback(host):
            raise ConnectorError("An address on another machine must start with https://.")
        if is_loopback(host) and port == self._config.web.port:
            raise ConnectorError("This is the address of Buddy's own page.")
        if spec.header and (not _HEADER.fullmatch(spec.header) or spec.header.lower() in _OWN_HEADERS
                            or spec.header.lower().startswith("mcp-")):
            raise ConnectorError(f"{spec.header[:60]!r} cannot be the header for a key.")
        text = f"Address: {spec.url}\nKey in the header: {spec.header or 'none'}"
        warnings = ["What Buddy sends to this address leaves this PC, unless it is on this PC."]
        if is_loopback(host) and spec.header:
            warnings.append("Whatever program listens at this address of this PC gets the key, also if it is another one some day.")
        self._warn_of_keys(spec.url, warnings)
        return self._planned(spec, text, warnings, {})

    def _refuse_in_reach(self, folder: str, files: Mapping[str, str], warnings: list[str]) -> None:
        """Nothing may run from a place where writing a file is all it takes to change what runs."""
        guard = paths.PathGuard(self._config)
        places = [ntpath.join(folder, "x"), *files]
        for path in places:
            try:
                found = paths.real_path(paths.normalize(path, folder))
                reachable = guard.permits(found)
            except PathError:
                reachable, found = True, Path(path)
            shown = folder if path is places[0] else path
            if reachable:
                raise InReach(f"{shown} lies in a folder whose files Buddy may change. So Buddy could change what runs here. Move the program "
                              "to a folder that is not allowed for Buddy, and name that one.")
            for allowed in guard.allowed:
                if paths.is_inside(allowed, found.parent):
                    text = f"{allowed}, where Buddy may change files, lies in the folder {found.parent}. The program could load something from there."
                    if text not in warnings:
                        warnings.append(text)

    def _look_at_places(self, places: list[tuple[str, bool]], warnings: list[str]) -> None:
        """Folders and new files among the arguments. In a folder of Buddy they may be data, but not what the command runs."""
        guard = paths.PathGuard(self._config)
        for path, runs in places:
            try:
                found = paths.real_path(paths.normalize(path, "C:\\"))
                if not guard.permits(found if not found.is_dir() else found / "x"):
                    continue
            except PathError:
                continue  # no usable path, such as a part of a web address
            if runs:
                raise InReach(f"{path} lies in a folder whose files Buddy may change, and the command would run it as a program. So Buddy could "
                              "change what runs here. Move the program to a folder that is not allowed for Buddy, and name that one.")
            text = (f"{path} is a place where Buddy may change files. What Buddy writes there is data for this connector. If the program "
                    "ran something from there, Buddy could change what runs.")
            if text not in warnings:
                warnings.append(text)

    def _warn_of_keys(self, text: str, warnings: list[str]) -> None:
        if self._audit.redact(text) != text or _KEY_NAME.search(text):
            warnings.append("Something in this looks like a key. It is shown on cards and written to the log. Take it out, and use the field for "
                            "keys, where Buddy keeps it encrypted.")

    @staticmethod
    def _planned(spec: Spec, text: str, warnings: list[str], files: dict[str, str], program: str = "",
                 folder: str = "") -> Plan:
        mark = hashlib.sha256(json.dumps([asdict(spec), text, files], sort_keys=True).encode()).hexdigest()
        return Plan(spec, text, tuple(warnings), files, mark, program, folder)

    @staticmethod
    def _hash(path: str) -> str:
        try:
            with open(paths.long_form(path), "rb") as file:
                if os.fstat(file.fileno()).st_size > MAX_HASHED:
                    raise ConnectorError(f"{path} is too large to be checked.")
                return hashlib.file_digest(file, "sha256").hexdigest()
        except OSError as exc:
            raise ConnectorError(f"{path} cannot be read: {exc.strerror}.") from None

    # The second yes: its tools

    def try_out(self, spec: Spec, keys: Mapping[str, str], confirmed: str,
                cancel: threading.Event | None = None) -> tuple[list[Definition], str]:
        """Start what the user confirmed, and return its tools and a notice. ``confirmed`` is the mark of the plan."""
        plan = self.plan(spec)
        if plan.mark != confirmed:
            raise ConnectorError("This is not what you confirmed: something changed in the meantime. Look at it again.")
        if self._ending.is_set():
            raise ConnectorError("Buddy is stopping.")
        self._check_keys(spec, keys)
        kept = self._kept_keys(spec, keys)
        self._register(keys)
        self._log("connector_tried", spec.id, plan=plan.text)
        client = self._start_client(plan, {**kept, **keys}, cancel)
        try:
            tools, notes = self._definitions(client, cancel)
        finally:
            self._logs[spec.id] = client.error_text()
            client.close()
        with self._lock:
            self._tried[plan.mark] = {tool.name: tool for tool in tools}
            while len(self._tried) > 20:
                del self._tried[next(iter(self._tried))]
        return tools, notes

    @staticmethod
    def _definitions(client: Client, cancel: threading.Event | None) -> tuple[list[Definition], str]:
        """The tools that Buddy can use, and why it leaves the others out."""
        found: dict[str, Definition] = {}
        left_out: list[str] = []
        for tool in client.list_tools(cancel=cancel):
            try:
                if tool["name"] in found:
                    raise ValueError("it is listed twice")
                found[tool["name"]] = read_definition(tool, client.wants_headers)
            except ValueError as exc:
                left_out.append(f"{ascii(tool['name'][:60])}: {exc}")
        if not left_out:
            return list(found.values()), ""
        more = f"; and {len(left_out) - 10} more" if len(left_out) > 10 else ""
        return list(found.values()), f"Not usable: {'; '.join(left_out[:10])}{more}."

    def add(self, spec: Spec, keys: Mapping[str, str], confirmed: str, chosen: Mapping[str, str],
            identity: str | None = None) -> None:
        """Save a connector that was tried out, with the tools that the user chose. ``chosen``: name to mark.

        ``identity`` here and below: see ``_check_shown``.
        """
        plan = self.plan(spec)
        with self._lock:
            self._check_shown(spec.id, identity)
            tried = self._tried.get(confirmed)
            if plan.mark != confirmed or tried is None:
                raise ConnectorError("Try the connector out first, and look at its tools.")
            saved = self._load()
            if spec.id not in saved and len(saved) >= MAX_CONNECTORS:
                raise ConnectorError(f"Buddy takes at most {MAX_CONNECTORS} connectors.")
            tools = self._choose({(tool.name, tool.mark): tool for tool in tried.values()}, chosen)
            kept = self._kept_keys(spec, keys)
            self._log("connector_added", spec.id, plan=plan.text, tools=sorted(tools))
            made = secrets.token_hex(16)
            self._write_keys(spec, {**kept, **keys}, made)  # they count only once the rest is saved as well
            saved[spec.id] = Saved(spec, plan.files, plan.mark, True, tools,
                                   {name: tool.mark for name, tool in tried.items() if name not in tools},
                                   made=made)
            self._save(saved)
            self._news.pop(spec.id, None)
            self._crashes.pop(spec.id, None)
        self._end(spec.id)

    @staticmethod
    def _choose(offered: Mapping[tuple[str, str], Definition], chosen: Mapping[str, str]) -> dict[str, Definition]:
        if len(chosen) > MAX_TOOLS:
            raise ConnectorError(f"Choose at most {MAX_TOOLS} tools of one connector.")
        for name, mark in chosen.items():
            if (name, mark) not in offered:
                raise ConnectorError(f"The tool {name[:60]} is not the one that you looked at. Look again.")
        return {name: offered[name, mark] for name, mark in chosen.items()}

    # Changes by the user

    def set_on(self, on: bool, connector: str | None = None, identity: str | None = None) -> None:
        """The switch for all connectors, or for one. Turning on is logged first, turning off always takes effect."""
        with self._lock:
            if connector is not None:
                self._check_shown(connector, identity)
            if on:
                self._log("connectors_on", connector)
            if connector is None:
                self._store.set_setting(SWITCH, True if on else None)
            else:
                self._change(connector, on=on)
                self._crashes.pop(connector, None)
        if not on:
            if connector is None:
                self.stop_all()
            else:
                self._end(connector)
            self._log("connectors_off", connector)

    def remove(self, connector: str, identity: str | None = None) -> None:
        with self._lock:  # to the end: another one with this name could be made at once, and its key must stay
            self._check_shown(connector, identity)
            saved = self._load()
            if saved.pop(connector, None) is None:
                raise ConnectorError("There is no such connector.")
            self._save(saved)
            self._news.pop(connector, None)
            self._key_file(connector).unlink(missing_ok=True)
            self._store.drop_connector_rules(connector)
        self._end(connector)
        try:
            os.rmdir(self._config.data_dir / "connector-start" / connector)  # only when the program left nothing there
        except OSError:
            pass
        self._log("connector_removed", connector)

    def set_keys(self, connector: str, keys: Mapping[str, str], identity: str | None = None) -> None:
        with self._lock:
            self._check_shown(connector, identity)
            saved = self._get(connector)
            self._write_keys(saved.spec, {**self._read_keys(connector), **keys}, saved.made)
        self._end(connector)
        self._log("connector_key_saved", connector)

    def confirm_files(self, connector: str, confirmed: str, identity: str | None = None) -> None:
        """The user looked at what runs now, after a change or after crashes, and says yes to it."""
        with self._lock:
            self._check_shown(connector, identity)
            seen = self._get(connector)
        plan = self.plan(seen.spec)  # can take a while, so without the lock
        if plan.mark != confirmed:
            raise ConnectorError("This is not what you confirmed: something changed in the meantime. Look at it again.")
        with self._lock:
            self._check_shown(connector, seen.identity)
            self._log("connector_confirmed", connector, plan=plan.text)
            self._crashes.pop(connector, None)
            self._change(connector, files=plan.files, plan=plan.mark, problem="")
        self._end(connector)

    def choose_tools(self, connector: str, chosen: Mapping[str, str], identity: str | None = None) -> None:
        """Set the tools in use: name to mark, out of the approved ones and the news."""
        with self._lock:
            self._check_shown(connector, identity)
            saved, news = self._get(connector), self._news.get(connector, {})
            offered = {(tool.name, tool.mark): tool for tool in (*saved.tools.values(), *news.values())}
            tools = self._choose(offered, chosen)
            self._log("connector_tools", connector, tools=sorted(tools))
            marks = {**saved.seen, **{name: tool.mark for name, tool in (*saved.tools.items(), *news.items())}}
            self._change(connector, tools=tools, seen={name: mark for name, mark in marks.items()
                                                       if name not in tools or tools[name].mark != mark})
            self._news.pop(connector, None)

    # What the page shows

    def overview(self) -> dict[str, Any]:
        fitting, too_big = self._fitting()
        shown = []
        for name, saved in self._load().items():
            plan_now: Plan | None = None
            if saved.problem:
                try:
                    plan_now = self.plan(saved.spec)
                except ConnectorError:
                    pass
            running = self._running.get(name)
            log = running.client.error_text() if running else self._logs.get(name, "")
            shown.append({
                "id": name, "identity": saved.identity, "spec": asdict(saved.spec), "on": saved.on, "running": running is not None,
                "problem": saved.problem, "too_big": name in too_big, "keys": sorted(self._read_keys(name)),
                "plan_now": asdict(plan_now) if plan_now else None, "tools": [asdict(tool) for tool in saved.tools.values()],
                "news": [{**asdict(tool), "difference": _difference(saved.tools.get(tool.name), tool)}
                         for tool in self._news.get(name, {}).values()],
                "log": self._audit.redact(log)[-10_000:]})
        return {"on": self.on, "connectors": shown, "tools_in_use": len(fitting)}

    def needs_attention(self) -> int:
        """How many connectors wait for the user."""
        return sum(bool(saved.on and (saved.problem or self._news.get(name))) for name, saved in self._load().items())

    # Tools for the model

    def _fitting(self) -> tuple[list[tuple[str, str, Saved, Definition]], set[str]]:
        """The tools that fit in a fifth of the context, and the connectors that did not fit."""
        room = self._config.api.context_tokens / 5 * CHARS_PER_TOKEN
        found: list[tuple[str, str, Saved, Definition]] = []
        too_big: set[str] = set()
        taken: set[str] = set()
        for connector, saved in sorted(self._load().items()):
            if not saved.on or saved.problem:
                continue
            size = sum(len(json.dumps([tool.name, tool.description, tool.schema], ensure_ascii=False).encode("utf-8", "replace"))
                       + 200 for tool in saved.tools.values())
            if size > room or len(found) + len(saved.tools) > MAX_TOOLS_IN_ALL:
                too_big.add(connector)  # all or none: half a connector would only confuse the model
                continue
            room -= size
            for tool in saved.tools.values():
                name = tool_name(connector, tool.name, taken)
                taken.add(name)
                found.append((name, connector, saved, tool))
        return found, too_big

    def usable(self) -> list[tuple[str, str, Saved, Definition]]:
        """Name for the model, connector, its settings and the definition, for every tool in use now. Never waits."""
        if not self.on:
            return []
        news = dict(self._news)
        return [item for item in self._fitting()[0] if item[3].name not in news.get(item[1], {})]

    def tools(self, task_id: str) -> dict[str, Any]:
        """The tools for the next step of a task."""
        from .tools.connectors import make_tools

        return make_tools(self)

    def find(self, connector: str, tool: str, mark: str, identity: str | None = None) -> Saved | None:
        """The settings, if exactly this tool may be used at this moment."""
        return next((saved for _, name, saved, found in self.usable()
                     if name == connector and found.name == tool and found.mark == mark
                     and identity in (None, saved.identity)), None)

    def is_void(self, value: str) -> bool:
        """Whether a rule can never match again, because its connector or the tool is not what it was."""
        parts = value.split(":")
        saved = self._load().get(parts[0])
        return saved is None or not any(rule_value(parts[0], saved, tool).split(":") == parts[:2] for tool in saved.tools.values())

    def call(self, connector: str, tool: str, mark: str, arguments: dict[str, Any], seconds: float,
             cancel: threading.Event, identity: str | None = None) -> dict[str, Any]:
        """Call a tool that is still the one the user looked at. Raises ConnectorError.

        ``identity`` is that of the connector for which the call was allowed.
        """
        limit = time.monotonic() + seconds
        try:
            running = self._ready(connector, cancel)
        except ConnectorError as exc:
            exc.uncertain = False  # the call was not sent
            raise
        saved = self.find(connector, tool, mark, identity)
        if saved is None:
            raise ConnectorError("This tool changed or was switched off, so it was not called. The user has to look at it.")
        deadline = min(limit, time.monotonic() + saved.spec.seconds)
        while time.monotonic() > deadline or not running.calls.acquire(timeout=0.1):
            if cancel.is_set() or time.monotonic() > deadline:
                raise ConnectorError("The connector is busy with other calls, or took too long to start, so this one was not sent.")
        with self._lock:
            running.active += 1
        try:
            return running.client.call(tool, arguments, max(1.0, deadline - time.monotonic()), cancel, saved.tools[tool].headers)
        except ConnectorError:
            if not running.client.alive:
                self._gone(connector, running)
            raise
        finally:
            with self._lock:
                running.active -= 1
                running.used = time.monotonic()
            running.calls.release()

    # Start and end

    def _ready(self, connector: str, cancel: threading.Event | None) -> _Running:
        with self._lock:
            lock = self._starting.setdefault(connector, threading.Lock())
        with lock:
            running = self._running.get(connector)
            if running is not None and running.client.alive:
                old = not running.client.announces_changes and time.monotonic() - running.looked > LOOK_AGAIN_SECONDS
                if running.client.tools_changed.is_set() or old:
                    self._compare(connector, running.client, cancel)
                    running.looked = time.monotonic()
                return running
            if running is not None:
                self._gone(connector, running)
            saved = self._get(connector)
            if not saved.on or not self.on:
                raise ConnectorError("The connector is switched off.")
            if saved.problem:
                raise ConnectorError(f"The connector is paused: {saved.problem} The user has to look at it.")
            try:
                plan = self.plan(saved.spec)
            except InReach as exc:
                self._change(connector, problem=str(exc))
                raise
            if plan.mark != saved.plan:
                self._change(connector, problem="Its program, or a file in its command, is not the one that you confirmed.")
                raise ConnectorError("The connector is paused: its program or a file of it changed. The user has to look at it.")
            stops = self._processes.stops
            try:
                client = self._start_client(plan, self._read_keys(connector), cancel)
            except ConnectorError:
                if self._processes.stops == stops and not self._ending.is_set() and not (cancel is not None and cancel.is_set()):
                    self._count_crash(connector)
                raise
            try:
                self._compare(connector, client, cancel)
                running = _Running(client, time.monotonic(), threading.Semaphore(CALLS_AT_ONCE), time.monotonic(), stops)
                with self._lock:
                    if not self.on or not self._get(connector).on:
                        raise ConnectorError("The connector is switched off.")
                    self._running[connector] = running
            except ConnectorError:
                self._logs[connector] = client.error_text()
                client.close()
                raise
            self._log("connector_started", connector)
            return running

    def _start_client(self, plan: Plan, keys: Mapping[str, str], cancel: threading.Event | None) -> Client:
        """Start exactly what the plan says, and greet it.

        Some old programs end, or stay silent, when they are asked which kind they are. One that ended is started once
        more without the question, and Buddy remembers that until it stops. No tool was called by then.
        """
        if plan.mark in self._greet_first:
            try:
                return self._start_once(plan, keys, cancel, probe=False)
            except Stopped:
                raise
            except ConnectorError:
                self._greet_first.discard(plan.mark)  # perhaps it was updated
        try:
            return self._start_once(plan, keys, cancel, probe=True)
        except Ended:
            if self._ending.is_set():
                raise
        client = self._start_once(plan, keys, cancel, probe=False)
        self._greet_first.add(plan.mark)
        return client

    def _start_once(self, plan: Plan, keys: Mapping[str, str], cancel: threading.Event | None, probe: bool) -> Client:
        spec = plan.spec
        if spec.kind == "address":
            headers = {spec.header: keys[spec.header]} if spec.header in keys else {}
            return self._greeted(Client(AddressTransport(spec.url, headers, self._config.api.ca_file)), spec.id, cancel, probe)
        try:
            # Nobody can write to the checked files until the program has read them and answered.
            with ExitStack() as held:
                for path, value in plan.files.items():
                    held.enter_context(paths.unchanged_file(Path(path), value))
                if not spec.folder:
                    os.makedirs(paths.long_form(plan.folder), exist_ok=True)
                transport: Transport = ProgramTransport(
                    self._processes, [plan.program, *spec.argv[1:]], plan.folder,
                    {name: keys[name] for name in spec.variables if name in keys},
                    label=f"connector {spec.id}: {command_text(list(spec.argv))}", memory=MEMORY)
                return self._greeted(Client(transport), spec.id, cancel, probe)
        except PathError as exc:
            raise ConnectorError(str(exc)) from None
        except OSError as exc:
            raise ConnectorError(f"The start folder of the connector cannot be made: {exc.strerror}.") from None

    def _greeted(self, client: Client, connector: str, cancel: threading.Event | None, probe: bool) -> Client:
        try:
            client.start(cancel=cancel, probe=probe)
        except BaseException:
            self._logs[connector] = client.error_text()
            client.close()
            raise
        return client

    def _compare(self, connector: str, client: Client, cancel: threading.Event | None) -> None:
        """Look at what the connector offers now. What is new or different waits for the user."""
        offered, _ = self._definitions(client, cancel)
        saved = self._get(connector)
        news = {tool.name: tool for tool in offered
                if saved.tools.get(tool.name, tool).mark != tool.mark
                or (tool.name not in saved.tools and saved.seen.get(tool.name) != tool.mark)}
        with self._lock:
            before = self._news.get(connector, {})
            if news:
                self._news[connector] = news
            else:
                self._news.pop(connector, None)
        if news and news != before:
            self._log("connector_changed", connector, tools=sorted(news))

    def _gone(self, connector: str, running: _Running) -> None:
        """It does not run any more. That counts as a crash, unless the user or a forgotten session ended it."""
        with self._lock:
            if self._running.get(connector) is not running:
                return
            del self._running[connector]
        self._logs[connector] = running.client.error_text()
        running.client.close()
        if not running.client.expired and self._processes.stops == running.stops:
            self._count_crash(connector)

    def _count_crash(self, connector: str) -> None:
        now = time.monotonic()
        with self._lock:
            recent = [moment for moment in self._crashes.get(connector, []) if now - moment < CRASH_SECONDS] + [now]
            self._crashes[connector] = recent
        self._log("connector_failed", connector)
        if len(recent) >= CRASHES:
            try:
                self._change(connector, problem=f"It failed {CRASHES} times within {CRASH_SECONDS / 60:.0f} minutes.")
            except ConnectorError:
                pass  # it was removed in the meantime

    def _end(self, connector: str) -> None:
        with self._lock:
            running = self._running.pop(connector, None)
        if running is not None:
            self._logs[connector] = running.client.error_text()
            running.client.close()

    def _sweep(self) -> None:
        while not self._ending.wait(1.0):
            now = time.monotonic()
            with self._lock:
                idle = [name for name, running in self._running.items()
                        if not running.active and now - running.used > IDLE_SECONDS]
            for name in idle:
                self._end(name)

    def stop_all(self) -> None:
        """End every connector now, all at the same time. The next call starts it again."""
        threads = [threading.Thread(target=self._end, args=(name,), name="connector-end", daemon=True) for name in list(self._running)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)

    def stop(self) -> None:
        self._ending.set()
        self.stop_all()


def rule_value(connector: str, saved: Saved, tool: Definition, arguments: Mapping[str, Any] | None = None) -> str:
    """What a standing rule is bound to: the tool of this connector as it is, or exactly this call of it."""
    value = f"{connector}:{hashlib.sha256(json.dumps([saved.identity, tool.name, tool.mark]).encode()).hexdigest()}"
    if arguments is None:
        return value
    return f"{value}:{hashlib.sha256(json.dumps(arguments, sort_keys=True).encode()).hexdigest()}"


def _difference(old: Definition | None, new: Definition) -> str:
    """How a tool changed, for the user. Empty for a new one."""
    if old is None:
        return ""

    def lines(tool: Definition) -> list[str]:
        return [*tool.description.split("\n"), *json.dumps(tool.schema, indent=1, ensure_ascii=False, sort_keys=True).split("\n")]

    found = list(difflib.unified_diff(lines(old), lines(new), lineterm="", n=2))[2:]
    return "\n".join(found) or "A part changed that Buddy does not show, such as what the connector claims about the tool."


def text_and_pictures(result: Mapping[str, Any]) -> tuple[str, list[bytes]]:
    """The content of a tool's answer. Links are only named, never opened."""
    parts: list[str] = []
    pictures: list[bytes] = []
    content = result.get("content")
    for item in content if isinstance(content, list) else []:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "text" and isinstance(item.get("text"), str):
            parts.append(item["text"])
        elif kind == "image" and isinstance(item.get("data"), str):
            try:
                data = base64.b64decode(item["data"], validate=True)
            except ValueError:
                data = b""
            if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) <= MAX_PICTURE and len(pictures) < 5:
                pictures.append(data)
                parts.append("[a picture]")
            else:
                parts.append("[a picture that Buddy cannot show]")
        elif kind == "resource_link":
            parts.append(f"[link: {str(item.get('name') or '')[:200]} {str(item.get('uri') or '')[:2_000]}]")
        elif kind == "resource" and isinstance(item.get("resource"), dict):
            inner = item["resource"]
            parts.append(inner["text"] if isinstance(inner.get("text"), str) else f"[data: {str(inner.get('uri') or '')[:2_000]}]")
        else:
            parts.append(f"[something that Buddy cannot show: {str(kind)[:40]}]")
    if not parts and result.get("structuredContent") is not None:
        parts.append(json.dumps(result["structuredContent"], ensure_ascii=False, indent=1))
    return "\n".join(parts), pictures
