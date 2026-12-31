"""Which addresses the browser may use, and Buddy's own page and the model API, which it never may."""

from __future__ import annotations

import ctypes
import ipaddress
import os
import re
import socket
import struct
from ctypes import wintypes
from typing import TYPE_CHECKING, Iterable
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from ...config import Config


def canonical_host(host: str) -> str:
    """One spelling per host: lower case, ASCII, and IP addresses in their usual form."""
    host = host.strip().strip("[]").rstrip(".").lower().split("%")[0]
    try:
        address = ipaddress.ip_address(host)
        mapped = getattr(address, "ipv4_mapped", None)
        return str(mapped or address)
    except ValueError:
        pass
    if re.fullmatch(r"(0x[0-9a-f]*|\d+)(\.(0x[0-9a-f]*|\d+)){0,3}", host):
        try:
            return socket.inet_ntoa(socket.inet_aton(host))  # 2130706433, 0x7f.1 and similar
        except OSError:
            return host
    try:
        return host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return host


def split_port(text: str) -> tuple[str, int | None]:
    match = re.fullmatch(r"(\[[^\]]*\]|[^:]*)(?::(\d+))?", text)
    if match is None:
        return text, None  # a bare IPv6 address
    return match[1], int(match[2]) if match[2] else None


# Chromium contacts these for itself, for example with the names of form fields. No page needs them.
BROWSER_SERVICES = {
    "content-autofill.googleapis.com", "optimizationguide-pa.googleapis.com", "update.googleapis.com",
    "safebrowsing.googleapis.com", "safebrowsingohttpgateway.googleapis.com", "clients2.google.com",
    "connectivitycheck.gstatic.com",
}


def _is_local_address(address: str) -> bool:
    """True when the address belongs to this machine. Only such an address can be bound."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if ip.is_loopback or ip.is_unspecified:
        return True
    try:
        with socket.socket(socket.AF_INET6 if ip.version == 6 else socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind((address, 0))
        return True
    except OSError:
        return False


_MODEL_API = "This is the model's own API. The agent can never open it."


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _is_local_name(host: str) -> bool:
    return host == "localhost" or host.endswith(".localhost") or _is_local_address(host)


def tcp_table(family: int) -> list[tuple[str, int, str, int, int]]:
    """Every TCP connection and listener on this PC: local address and port, remote address and port, process id."""
    get_table = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
    get_table.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL, wintypes.ULONG, ctypes.c_int, wintypes.ULONG]
    size = wintypes.DWORD(0)
    table = None
    for _attempt in range(5):  # the table can grow between two calls
        if get_table(table, ctypes.byref(size), False, family, 5, 0) == 0 and table is not None:  # TCP_TABLE_OWNER_PID_ALL
            break
        size.value += 4096
        table = ctypes.create_string_buffer(size.value)
    else:
        raise OSError("Windows did not list the network connections.")
    count = struct.unpack_from("<I", table, 0)[0]
    port = lambda value: socket.ntohs(value & 0xFFFF)
    if family == socket.AF_INET:
        rows = (struct.unpack_from("<6I", table, 4 + 24 * row) for row in range(count))
        name = lambda value: socket.inet_ntoa(struct.pack("<I", value))
        return [(name(row[1]), port(row[2]), name(row[3]), port(row[4]) if row[0] != 2 else 0, row[5]) for row in rows]
    rows = (struct.unpack_from("<16sII16sIIII", table, 4 + 56 * row) for row in range(count))
    name = lambda value: socket.inet_ntop(socket.AF_INET6, value)
    return [(name(row[0]), port(row[2]), name(row[3]), port(row[5]) if row[6] != 2 else 0, row[7]) for row in rows]


def _own_listening_ports() -> set[int]:
    return {local for family in (socket.AF_INET, socket.AF_INET6) for _address, local, _other, remote, pid in tcp_table(family)
            if remote == 0 and pid == os.getpid()}


_page_ports: set[int] = set()


def this_is_buddy(ports: Iterable[int]) -> None:
    """The ports that Buddy's page really uses in this process. After a failed start they differ from the settings."""
    _page_ports.clear()
    _page_ports.update(ports)


class SiteRules:
    """The allowed sites from the settings, and Buddy's own page, which is never allowed."""

    def __init__(self, config: Config) -> None:
        self.settings_path = config.path
        self.web_port = config.web.port
        self.web_host = canonical_host(config.web.host)
        self.any_host = "*" in config.browser.allowed_hosts
        api = urlsplit(config.api.base_url)
        self.api_host = canonical_host(api.hostname or "")
        self.api_port = api.port or (443 if api.scheme == "https" else 80)
        self.api_addresses: set[str] = {self.api_host} if _is_ip(self.api_host) else set()
        self.entries: list[tuple[str, int | None]] = []
        for entry in config.browser.allowed_hosts:
            host, port = split_port(entry)
            wildcard = host.startswith("*.")
            name = canonical_host(host[2:] if wildcard else host)
            if host != "*" and name:
                self.entries.append(("*." + name if wildcard else name, port))

    def _where(self) -> str:
        return f"The user can add it in Buddy's settings under allowed sites (browser.allowed_hosts in {self.settings_path})."

    def learn_api_addresses(self) -> None:
        """Look up the model API, so that another name or its bare address does not lead there. Waits for the network."""
        if not self.api_host or _is_ip(self.api_host) or _is_local_name(self.api_host):
            return
        try:
            found = socket.getaddrinfo(self.api_host, self.api_port, type=socket.SOCK_STREAM)
        except OSError:
            return
        self.api_addresses = {canonical_host(item[4][0]) for item in found}

    def _is_own_port(self, port: int) -> bool:
        """The port in the settings, and the ones that the page really has. With web.port = 0 Windows chooses the
        port, so every port that this process listens on counts."""
        return port in _page_ports or (port == self.web_port if self.web_port else port in _own_listening_ports())

    def listed(self, host: str, port: int) -> bool:
        """True when a named entry covers the host. The entry "*" does not count here."""
        host = canonical_host(host)
        return any((entry_port is None or entry_port == port)
                   and (host.endswith(name[1:]) if name.startswith("*.") else host == name)
                   for name, entry_port in self.entries)

    def check_host(self, host: str, port: int) -> str | None:
        """Why this host may not be contacted, or None."""
        name = canonical_host(host)
        local = (name == "localhost" or name.endswith(".localhost") or name == canonical_host(socket.gethostname()) or _is_local_address(name))
        if (local or name == self.web_host) and self._is_own_port(port):
            return "This is Buddy's own page. The agent can never open it."
        if self.api_host and (name == self.api_host or (local and _is_local_name(self.api_host))) \
                and (not _is_local_name(self.api_host) or port == self.api_port):
            return _MODEL_API
        if name in self.api_addresses and port == self.api_port and not _is_local_name(name):
            return _MODEL_API
        if name in BROWSER_SERVICES:
            return "This is a service of the browser's maker, not a site."
        if self.any_host or self.listed(name, port):
            return None
        if not self.entries:
            return "No sites are allowed yet, so the browser cannot open anything. " + self._where().replace("it", "sites", 1)
        return f"{name}:{port} is not one of the allowed sites. {self._where()}"

    def check_address(self, host: str, port: int, address: str) -> str | None:
        """The same question after the name was looked up, so that a name cannot stand for Buddy's page."""
        address = canonical_host(address)
        if _is_local_address(address) and self._is_own_port(port):
            return "This is Buddy's own page. The agent can never open it."
        if address in self.api_addresses and port == self.api_port and not _is_local_name(address):
            return _MODEL_API
        name = canonical_host(host)
        ip = ipaddress.ip_address(address)
        named_locally = name == "localhost" or name.endswith(".localhost") or name == address
        if (ip.is_loopback or ip.is_unspecified) and not named_locally and not self.any_host \
                and not self.listed("localhost", port) and not self.listed(address, port):
            return f"{name} points to this PC ({address}), which is not one of the allowed sites."
        return None

    def check_url(self, url: str) -> str | None:
        """Why this address may not be opened, or None."""
        if len(url) > 4000:
            return "The address is too long."
        if re.search(r"[\s\\\x00-\x1f\x7f]", url):
            return "The address contains a space, a backslash or a control character."
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            return "This is not a valid address."
        if parts.scheme.lower() not in ("http", "https"):
            return "Only addresses that start with http:// or https:// can be opened."
        if "@" in parts.netloc:
            return "Addresses with a user name or password in them cannot be opened."
        if not parts.hostname:
            return "The address has no host name."
        return self.check_host(parts.hostname, port or (443 if parts.scheme.lower() == "https" else 80))

    def host_of(self, url: str) -> str:
        """Host for a standing rule, with the port when it is not the usual one. Empty when there is none."""
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            return ""
        if not parts.hostname or parts.scheme not in ("http", "https"):
            return ""
        host = canonical_host(parts.hostname)
        host = f"[{host}]" if ":" in host else host
        return host if port in (None, 443 if parts.scheme == "https" else 80) else f"{host}:{port}"
