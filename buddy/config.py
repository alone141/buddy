"""Settings: loading, checking and saving them, and finding the API key.

The key is never a setting. It comes from an environment variable, a file, or a
file encrypted by Windows for the current account (DPAPI).
"""

from __future__ import annotations

import ctypes
import ipaddress
import json
import os
import re
import sys
import tempfile
import tomllib
import types
from ctypes import wintypes
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any, Union, get_args, get_origin, get_type_hints
from urllib.parse import urlsplit

EFFORT_NAMES = ("low", "high", "xhigh", "max")
EFFORT_HELP = "low, high, xhigh, max, or a whole number from 1 to 100"
EFFORT_LOCATIONS = ("chat_template_kwargs", "top_level", "none")
TOOL_MODES = ("native", "text")
# The offline package puts its browser beside its own Python.
BUNDLED_BROWSER = Path(sys.prefix).parent / "chromium" / "chrome-win64" / "chrome.exe"
BROWSER_CHANNELS = ("chromium", "chrome", "msedge")


class ConfigError(ValueError):
    """A setting is missing or wrong. The message is safe to show."""


@dataclass(frozen=True)
class Api:
    base_url: str = ""
    model: str = ""
    key_env: str = "BUDDY_API_KEY"
    key_file: Path | None = None
    ca_file: Path | None = None
    proxy: str | None = None  # system proxies are ignored; this one is used if set
    reasoning_effort: str | int = "high"
    effort_location: str = "chat_template_kwargs"
    timeout_seconds: int = 300
    max_retries: int = 4
    context_tokens: int = 64000
    max_output_tokens: int = 8192
    stream: bool = False
    images: bool = False
    tool_mode: str = "native"


@dataclass(frozen=True)
class Limits:
    max_steps: int = 100
    max_active_seconds: int = 3600
    max_tokens: int = 2_000_000
    command_timeout: int = 120
    max_command_timeout: int = 1800
    tool_output_chars: int = 20000
    max_depth: int = 2
    max_children: int = 8
    retention_days: int = 0  # finished tasks, saved outputs and trash older than this go; 0 keeps them


@dataclass(frozen=True)
class Files:
    allowed: list[Path] = field(default_factory=list)  # the first is the default workspace
    denied: list[Path] = field(default_factory=list)


@dataclass(frozen=True)
class Shell:
    enabled: bool = True
    env_block: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Browser:
    enabled: bool = True
    channel: str = "chromium"
    executable: Path | None = None
    headless: bool = True
    allowed_hosts: list[str] = field(default_factory=list)
    downloads: bool = False


@dataclass(frozen=True)
class Desktop:
    enabled: bool = False


@dataclass(frozen=True)
class SelfEdit:
    enabled: bool = True  # Buddy may propose changes to its own code; each one needs approval


@dataclass(frozen=True)
class Web:
    host: str = "127.0.0.1"
    port: int = 8765
    tls_cert: Path | None = None
    tls_key: Path | None = None
    session_hours: int = 12


def _default_folder() -> Path:
    local = os.environ.get("LOCALAPPDATA")
    return (Path(local) if local else Path.home() / "AppData" / "Local") / "Buddy"


def default_config_path() -> Path:
    named = os.environ.get("BUDDY_CONFIG")
    return Path(named) if named else _default_folder() / "config.toml"


@dataclass(frozen=True)
class Config:
    path: Path = field(default_factory=default_config_path)
    data_dir: Path = field(default_factory=_default_folder)
    api: Api = field(default_factory=Api)
    limits: Limits = field(default_factory=Limits)
    files: Files = field(default_factory=Files)
    shell: Shell = field(default_factory=Shell)
    browser: Browser = field(default_factory=Browser)
    desktop: Desktop = field(default_factory=Desktop)
    web: Web = field(default_factory=Web)
    self_edit: SelfEdit = field(default_factory=SelfEdit)
    workers: int = 2

    @property
    def ready(self) -> bool:
        """True when first-time setup is complete. The key is checked separately."""
        return bool(self.api.base_url and self.api.model and self.files.allowed)

    def api_key(self) -> str | None:
        """Read the key now. None when there is none. Raises ConfigError when it cannot be read."""
        for read in (self._key_from_env, self._key_from_file, self._key_from_dpapi):
            key = read()
            if key:
                return key
        return None

    def key_source(self) -> str | None:
        """Where api_key() finds the key: "environment", "key_file", "saved" or None."""
        if self._key_from_env():
            return "environment"
        if self._key_from_file():
            return "key_file"
        return "saved" if self._key_from_dpapi() else None

    def known_keys(self) -> list[str]:
        """Every key that can be read, used or not, so that all of them can be redacted."""
        found: list[str] = []
        for read in (self._key_from_env, self._key_from_file, self._key_from_dpapi):
            try:
                key = read()
            except (ConfigError, OSError):
                continue
            if key and key not in found:
                found.append(key)
        return found

    def key_fingerprint(self) -> tuple[Any, ...]:
        """Changes whenever a key may have changed. Cheap enough to call often."""
        return (os.environ.get(self.api.key_env), _stamp(self.api.key_file), _stamp(self.dpapi_path))

    @property
    def dpapi_path(self) -> Path:
        return self.data_dir / "api_key.dpapi"

    def _key_from_env(self) -> str | None:
        return os.environ.get(self.api.key_env, "").strip() or None

    def _key_from_file(self) -> str | None:
        if self.api.key_file is None:
            return None
        try:
            raw = self.api.key_file.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ConfigError(f"The key file {self.api.key_file} cannot be read: {exc.strerror}.") from None
        # PowerShell's ">" writes UTF-16, and Notepad may add a byte order mark.
        encoding = "utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
        try:
            return raw.decode(encoding).strip() or None
        except UnicodeDecodeError:
            raise ConfigError(f"The key file {self.api.key_file} is not plain text.") from None

    def _key_from_dpapi(self) -> str | None:
        try:
            blob = self.dpapi_path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ConfigError(f"The saved API key cannot be read: {exc.strerror}.") from None
        try:
            return _dpapi(blob, protect=False).decode("utf-8").strip() or None
        except (OSError, UnicodeDecodeError):
            raise ConfigError(
                "The saved API key cannot be decrypted. Windows ties it to the account that saved it. "
                "Enter the key again while signed in as the account that runs Buddy."
            ) from None


def _stamp(path: Path | None) -> tuple[int, int] | None:
    if path is None:
        return None
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_mtime_ns, info.st_size


# --- Windows data protection -------------------------------------------------


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_char))]


def _dpapi(data: bytes, protect: bool) -> bytes:
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    call = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    call.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                     ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob)]
    call.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    buffer = ctypes.create_string_buffer(data, len(data))
    source = _Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    result = _Blob()
    ui_forbidden = 0x1  # never show a prompt; the scope is the current user
    if not call(ctypes.byref(source), None, None, None, None, ui_forbidden, ctypes.byref(result)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        kernel32.LocalFree(result.data)


def save_api_key(config: Config, key: str) -> None:
    """Encrypt the key for the current Windows account and store it in the data folder."""
    key = key.strip()
    if not key:
        raise ConfigError("The API key is empty.")
    if not all("!" <= char <= "~" for char in key):
        raise ConfigError("The API key contains a space or another character that a key cannot have.")
    _replace_file(config.dpapi_path, _dpapi(key.encode("utf-8"), protect=True))


# --- Loading -----------------------------------------------------------------


def load_config(path: Path | None = None) -> Config:
    """Load settings. A missing file gives defaults with ``ready`` False."""
    target = Path(path) if path is not None else default_config_path()
    target = Path(os.path.abspath(target))
    try:
        raw = target.read_bytes()
    except FileNotFoundError:
        return build_config(target, {})
    except OSError as exc:
        raise ConfigError(f"{target} cannot be read: {exc.strerror}.") from None
    try:
        values = tomllib.loads(raw.decode("utf-8-sig"))
    except UnicodeDecodeError:
        raise ConfigError(f"{target} is not saved as UTF-8.") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(
            f"{target} is not valid TOML: {exc}. "
            "Write Windows paths in single quotes, for example 'C:\\work'."
        ) from None
    return build_config(target, values)


def build_config(path: Path, values: dict[str, Any]) -> Config:
    """Check a nested dict that has the shape of the config file and turn it into a Config."""
    given = dict(values)
    # Data sits beside the config file unless the file says otherwise. For the
    # default path this is %LOCALAPPDATA%\Buddy.
    given.setdefault("data_dir", str(Path(path).parent))
    config = _build(Config, given, "", extra={"path": Path(path)})
    _check(config)
    return config


def _build(cls: type, values: Any, prefix: str, extra: dict[str, Any] | None = None) -> Any:
    if not isinstance(values, dict):
        raise ConfigError(f"{prefix.rstrip('.')} must be a table of settings.")
    hints = get_type_hints(cls)
    names = [item.name for item in fields(cls) if item.name not in (extra or {})]
    for name in values:
        if name not in names:
            if re.fullmatch(r"(?i)(api_?)?(key|token|secret)", str(name)):
                raise ConfigError(
                    f"{prefix}{name} is not a setting. The API key does not belong in this file. "
                    "Save it on the setup page."
                )
            raise ConfigError(f"Unknown setting: {prefix}{name}. Known settings here: {', '.join(names)}.")
    built = {name: _convert(value, hints[name], prefix + name)
             for name, value in values.items() if value is not None}
    return cls(**built, **(extra or {}))


def _convert(value: Any, hint: Any, name: str) -> Any:
    if is_dataclass(hint):
        return _build(hint, value, name + ".")
    if get_origin(hint) is list:
        if not isinstance(value, (list, tuple)):
            raise ConfigError(f"{name} must be a list.")
        return [_convert(item, get_args(hint)[0], name) for item in value]
    options = get_args(hint) if get_origin(hint) in (Union, types.UnionType) else (hint,)
    if Path in options:
        if isinstance(value, Path) or (isinstance(value, str) and value.strip()):
            return _path(str(value), name)
        if value == "" and type(None) in options:
            return None
        raise ConfigError(f"{name} must be a path.")
    if bool in options:
        if isinstance(value, bool):
            return value
        raise ConfigError(f"{name} must be true or false.")
    if int in options and isinstance(value, int) and not isinstance(value, bool):
        return value
    if str in options and isinstance(value, str):
        text = value.strip()
        return None if not text and type(None) in options else text
    if str in options and int not in options:
        raise ConfigError(f"{name} must be text.")
    raise ConfigError(f"{name} must be a whole number." if str not in options
                      else f"{name} must be {EFFORT_HELP}.")


def _path(text: str, name: str) -> Path:
    path = Path(os.path.expanduser(os.path.expandvars(text.strip())))
    if not path.is_absolute():
        raise ConfigError(f"{name} must be a full path such as C:\\work, not {text!r}.")
    return Path(os.path.normpath(path))


def check_effort(value: Any) -> str | int:
    """Return a usable reasoning effort or raise ConfigError with the accepted list."""
    if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 100:
        return value
    if isinstance(value, str) and value in EFFORT_NAMES:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,3}", value) and 1 <= int(value) <= 100:
        return int(value)
    raise ConfigError(f"api.reasoning_effort cannot be {value!r}. Accepted: {EFFORT_HELP}.")


def _check(config: Config) -> None:
    api, limits, web = config.api, config.limits, config.web
    object.__setattr__(api, "reasoning_effort", check_effort(api.reasoning_effort))
    object.__setattr__(api, "base_url", _check_url(api.base_url, "api.base_url"))
    if api.proxy:
        object.__setattr__(api, "proxy", _check_url(api.proxy, "api.proxy", ("http",)))
    _one_of("api.effort_location", api.effort_location, EFFORT_LOCATIONS)
    _one_of("api.tool_mode", api.tool_mode, TOOL_MODES)
    _one_of("browser.channel", config.browser.channel, BROWSER_CHANNELS)
    if config.browser.executable is None and config.browser.channel == "chromium" and BUNDLED_BROWSER.is_file():
        object.__setattr__(config.browser, "executable", BUNDLED_BROWSER)
    # The value is not repeated: a key pasted here by mistake must not be shown.
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", api.key_env):
        raise ConfigError("api.key_env must be the name of an environment variable, not the key itself.")

    for name, value, low in (
        ("workers", config.workers, 1),
        ("api.timeout_seconds", api.timeout_seconds, 1),
        ("api.max_retries", api.max_retries, 0),
        ("api.max_output_tokens", api.max_output_tokens, 1),
        ("api.context_tokens", api.context_tokens, 1),
        ("limits.max_steps", limits.max_steps, 1),
        ("limits.max_active_seconds", limits.max_active_seconds, 1),
        ("limits.max_tokens", limits.max_tokens, 1),
        ("limits.command_timeout", limits.command_timeout, 1),
        ("limits.max_command_timeout", limits.max_command_timeout, 1),
        ("limits.tool_output_chars", limits.tool_output_chars, 100),
        ("limits.max_depth", limits.max_depth, 0),
        ("limits.max_children", limits.max_children, 0),
        ("limits.retention_days", limits.retention_days, 0),
        ("web.port", web.port, 0),
        ("web.session_hours", web.session_hours, 1),
    ):
        if value < low:
            raise ConfigError(f"{name} must be at least {low}.")
    if api.context_tokens <= api.max_output_tokens:
        raise ConfigError("api.context_tokens must be larger than api.max_output_tokens.")
    if limits.max_command_timeout < limits.command_timeout:
        raise ConfigError("limits.max_command_timeout must not be smaller than limits.command_timeout.")
    if web.port > 65535:
        raise ConfigError("web.port must be 65535 or less.")

    for host in config.browser.allowed_hosts:
        if not re.fullmatch(r"\*|(\*\.)?[^\s/\\*@?#]+", host):
            raise ConfigError(f"browser.allowed_hosts: {host!r} must be a host name such as "
                              "intranet.example or *.example, without http:// or a path.")

    if bool(web.tls_cert) != bool(web.tls_key):
        raise ConfigError("web.tls_cert and web.tls_key must be set together.")
    if not is_loopback(web.host) and not web.tls_cert:
        raise ConfigError("web.host is reachable from other machines, so web.tls_cert and web.tls_key "
                          "are required. Use 127.0.0.1 to keep the page on this machine.")


def _one_of(name: str, value: str, accepted: tuple[str, ...]) -> None:
    if value not in accepted:
        raise ConfigError(f"{name} cannot be {value!r}. Accepted: {', '.join(accepted)}.")


def is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _check_url(url: str, name: str, schemes: tuple[str, ...] = ("http", "https")) -> str:
    if not url:
        return ""
    # The address is not repeated in these messages, in case it holds a secret.
    try:
        parts = urlsplit(url)
        port_ok = parts.port is None or parts.port > 0
    except ValueError:
        raise ConfigError(f"{name} is not a valid address.") from None
    if parts.scheme not in schemes or not parts.hostname or not port_ok or re.search(r"\s", url):
        raise ConfigError(f"{name} must be a full address starting with {' or '.join(s + '://' for s in schemes)}.")
    if parts.username is not None or parts.password is not None:
        raise ConfigError(f"{name} must not contain a user name or password.")
    if parts.query or parts.fragment:
        raise ConfigError(f"{name} must not contain ? or #. The API key does not belong in the address.")
    return url.rstrip("/").removesuffix("/chat/completions").rstrip("/")


# --- Saving ------------------------------------------------------------------


def config_values(config: Config) -> dict[str, Any]:
    """The settings as a nested dict of plain values: change it, then give it to write_config."""
    def plain(value: Any) -> Any:
        if is_dataclass(value):
            return {item.name: plain(getattr(value, item.name)) for item in fields(value)
                    if getattr(value, item.name) is not None}
        if isinstance(value, Path):
            return str(value)
        return [plain(item) for item in value] if isinstance(value, list) else value

    values = plain(config)
    del values["path"]
    if config.browser.executable == BUNDLED_BROWSER:
        del values["browser"]["executable"]  # found again at each start, wherever Buddy is installed
    return values


def write_config(path: Path, values: dict[str, Any]) -> Config:
    """Check the settings, then replace the whole file atomically. Returns the new Config.

    ``values`` is complete: a setting left out goes back to its default. To change
    a few settings, start from ``config_values(config)``.
    """
    path = Path(os.path.abspath(path))
    values = _plain_values(values)
    config = build_config(path, values)
    for key in config.known_keys():
        if len(key) >= 12 and _mentions(values, key):  # shorter ones are ordinary words, see audit.py
            raise ConfigError("One of the settings contains the API key. The key is never written to this file.")
    text = _to_toml(values)
    if tomllib.loads(text) != values:
        raise ConfigError("The settings could not be written exactly. Nothing was changed.")
    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError:
        raise ConfigError("A setting contains text that cannot be saved.") from None
    _replace_file(path, data)
    return config


def _plain_values(values: Any) -> Any:
    if isinstance(values, dict):
        return {str(name): _plain_values(value) for name, value in values.items() if value is not None}
    if isinstance(values, (list, tuple)):
        return [_plain_values(item) for item in values]
    return str(values) if isinstance(values, Path) else values


def _mentions(value: Any, key: str) -> bool:
    if isinstance(value, dict):
        return any(_mentions(item, key) for item in value.values())
    if isinstance(value, list):
        return any(_mentions(item, key) for item in value)
    return isinstance(value, str) and key in value


def _to_toml(values: dict[str, Any]) -> str:
    lines = ["# Buddy settings. The API key is not stored here."]
    lines += [f"{name} = {_toml_value(value)}" for name, value in values.items() if not isinstance(value, dict)]
    for name, table in values.items():
        if isinstance(table, dict):
            lines += ["", f"[{name}]"]
            lines += [f"{key} = {_toml_value(value)}" for key, value in table.items()]
    return "\n".join(lines) + "\n"


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    # A JSON string is a valid TOML string, except that TOML also escapes DEL.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _replace_file(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise
