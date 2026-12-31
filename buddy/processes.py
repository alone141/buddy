"""Child processes that cannot outlive Buddy.

Every child is created suspended inside a Job Object that kills on close, and
only then allowed to run. Whatever it starts lands in the same job. Buddy holds
the only handle to the job, so a crash of Buddy ends the whole tree as well.
Creation and job are one step, so there is no moment at which a crash of Buddy
could leave the child behind.

This controls lifetime, not permission. A child can still do anything that the
Windows account can do, including asking another service to start a program.
"""

from __future__ import annotations

import codecs
import contextlib
import ctypes
import msvcrt
import ntpath
import os
import queue
import re
import secrets
import struct
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .audit import MASK, MIN_SECRET, AuditLog

if TYPE_CHECKING:
    from .config import Config

Command = str | Sequence[str]  # a string is a PowerShell script, a list is a program and its arguments

MAX_COMMAND_LINE = 32_766
MAX_OUTPUT_CHARS = 1_000_000
MAX_BACKGROUND = 20
KEEP_FINISHED = 50

# "Open no window" must reach a Buddy that a child starts, such as a test run. Otherwise that one opens windows.
_KEPT_BUDDY_NAMES = {"BUDDY_NO_WINDOW"}

_POLL_SECONDS = 0.05
_DRAIN_SECONDS = 0.5
_KILL_SECONDS = 5.0
_LONG_LINE = 65_536
_LONG_WORD = 65_536
_LONGEST_SECRET = 8_192
_LONGEST_HELD = 1_000_000
_TOKEN_AHEAD = re.compile(r"(?i)bearer|authorization")

_CREATE_SUSPENDED = 0x00000004
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_EXTENDED_STARTUPINFO = 0x00080000
_CREATE_NO_WINDOW = 0x08000000
_USE_STD_HANDLES = 0x00000100
_ATTRIBUTE_HANDLE_LIST = 0x00020002
_ATTRIBUTE_JOB_LIST = 0x0002000D  # Windows 10 and later
_JOB_ACCOUNTING, _JOB_EXTENDED_LIMITS = 1, 9
_KILL_ON_JOB_CLOSE = 0x2000
_JOB_MEMORY = 0x0200
_DIE_ON_UNHANDLED_EXCEPTION = 0x0400  # no crash dialog that waits for a click
_WAIT_OBJECT_0 = 0
_DUPLICATE_SAME_ACCESS = 2

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


class _StartupInfo(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR), ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD), ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD), ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD), ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE),
        ("lpAttributeList", ctypes.c_void_p),
    ]


class _ProcessInformation(ctypes.Structure):
    _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]


def _declare(name: str, result: object, *arguments: object) -> None:
    function = getattr(_kernel32, name)
    function.restype = result
    function.argtypes = list(arguments)


_declare("CreateJobObjectW", wintypes.HANDLE, ctypes.c_void_p, wintypes.LPCWSTR)
_declare("SetInformationJobObject", wintypes.BOOL, wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
_declare("QueryInformationJobObject", wintypes.BOOL, wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
         wintypes.DWORD, ctypes.c_void_p)
_declare("AssignProcessToJobObject", wintypes.BOOL, wintypes.HANDLE, wintypes.HANDLE)
_declare("TerminateJobObject", wintypes.BOOL, wintypes.HANDLE, wintypes.UINT)
_declare("TerminateProcess", wintypes.BOOL, wintypes.HANDLE, wintypes.UINT)
_declare("CreateProcessW", wintypes.BOOL, wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
         wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p)
_declare("InitializeProcThreadAttributeList", wintypes.BOOL, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
         ctypes.POINTER(ctypes.c_size_t))
_declare("UpdateProcThreadAttribute", wintypes.BOOL, ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t,
         ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p)
_declare("DeleteProcThreadAttributeList", None, ctypes.c_void_p)
_declare("ResumeThread", wintypes.DWORD, wintypes.HANDLE)
_declare("WaitForSingleObject", wintypes.DWORD, wintypes.HANDLE, wintypes.DWORD)
_declare("GetExitCodeProcess", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
_declare("CreatePipe", wintypes.BOOL, ctypes.POINTER(wintypes.HANDLE), ctypes.POINTER(wintypes.HANDLE),
         ctypes.c_void_p, wintypes.DWORD)
_declare("DuplicateHandle", wintypes.BOOL, wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE,
         ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
_declare("CloseHandle", wintypes.BOOL, wintypes.HANDLE)
_declare("GetSystemDirectoryW", wintypes.UINT, wintypes.LPWSTR, wintypes.UINT)


class ProcessError(Exception):
    """The program could not be started. The message is safe to show."""


@dataclass(frozen=True)
class ProcessResult:
    exit_code: int | None  # None when Buddy ended the process
    output: str  # standard output and standard error in the order they came
    seconds: float
    timed_out: bool = False
    cancelled: bool = False
    killed: bool = False  # ended by kill or kill_all
    truncated: bool = False


@dataclass(frozen=True)
class ProcessInfo:
    id: str
    command: str
    cwd: str
    pid: int
    task_id: str | None
    background: bool
    running: bool
    exit_code: int | None
    started_at: float  # time.time()
    finished_at: float | None


# --- Commands ----------------------------------------------------------------


def powershell_argv(script: str) -> list[str]:
    """Windows PowerShell 5.1 running ``script`` with UTF-8 output and a truthful exit code."""
    before = ("$ProgressPreference='SilentlyContinue';"
              "try{[Console]::OutputEncoding=New-Object Text.UTF8Encoding $false;"
              "$OutputEncoding=[Console]::OutputEncoding}catch{}")
    # "powershell -Command" reports 1 for every failure. This returns the code of the last program,
    # and does not count a program that only wrote to standard error as failed.
    after = ("$BuddyOk=$?;if($BuddyOk){exit 0};"
             "if($LASTEXITCODE){exit $LASTEXITCODE};"
             "if($LASTEXITCODE -eq 0 -and $Error.Count -and "
             "$Error[0].FullyQualifiedErrorId -like 'NativeCommandError*'){exit 0};exit 1")
    program = ntpath.join(_system_folder(), "WindowsPowerShell", "v1.0", "powershell.exe")
    # The empty line keeps a trailing backtick or comment from swallowing the last part.
    return [program, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", f"{before}\n{script}\n\n{after}"]


def command_text(command: Command) -> str:
    return command if isinstance(command, str) else subprocess.list2cmdline(command)


def _system_folder() -> str:
    buffer = ctypes.create_unicode_buffer(260)
    _kernel32.GetSystemDirectoryW(buffer, 260)
    return buffer.value


def find_program(name: str, cwd: str | Path, env: Mapping[str, str]) -> str:
    """The full path of a program. The current folder is searched only when the name says so."""
    if not name or "\0" in name:
        raise ProcessError("The program name is empty or not valid.")
    folders = [str(cwd)]
    if not any(mark in name for mark in "\\/:"):
        search = next((value for key, value in env.items() if key.upper() == "PATH"), "")
        folders = [_system_folder(), *(folder.strip('"') for folder in search.split(";"))]
        folders = [folder for folder in folders if ntpath.isabs(folder)]
    endings = [""] if ntpath.splitext(name)[1] else [".exe", ".com", ".bat", ".cmd"]
    for folder in folders:
        for ending in endings:
            path = ntpath.normpath(ntpath.join(folder, name + ending))
            if not os.path.isfile(path):
                continue
            if path.lower().endswith((".bat", ".cmd")):
                raise ProcessError(f"{path} is a batch file, and Windows reads its arguments in an unsafe way. "
                                   "Pass the whole command as PowerShell text instead of a list.")
            return path
    raise ProcessError(f"The program {name!r} was not found.")


def child_environment(config: Config, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Buddy's environment without the API key, the blocked names and Buddy's own settings, plus ``extra``."""
    merged = {name.upper(): (name, value) for name, value in os.environ.items()
              if not name.upper().startswith("BUDDY_") or name.upper() in _KEPT_BUDDY_NAMES}
    merged.setdefault("PYTHONIOENCODING", ("PYTHONIOENCODING", "utf-8"))
    for name, value in (extra or {}).items():
        if not name or "=" in name or "\0" in name + value:
            raise ProcessError(f"The environment variable {name!r} is not valid.")
        merged[name.upper()] = (name, value)
    blocked = {name.upper() for name in ("BUDDY_API_KEY", config.api.key_env, *config.shell.env_block)}
    keys = config.known_keys()

    def holds_key(value: str) -> bool:
        # A short key may be an ordinary word, and must not take PATH along.
        return any(key in value if len(key) >= MIN_SECRET else key == value for key in keys)

    return {name: value for upper, (name, value) in merged.items() if upper not in blocked and not holds_key(value)}


# --- Output ------------------------------------------------------------------


class OutputDecoder:
    """Turns chunks of bytes into text: UTF-8 when a line is valid UTF-8, else the console code page.

    A chunk may end inside a character. Those bytes wait for the next chunk.
    """

    def __init__(self) -> None:
        self._waiting = b""

    def feed(self, data: bytes, final: bool = False) -> str:
        data = self._waiting + data
        self._waiting = b""
        if not final:
            cut = data.rfind(b"\n") + 1
            # Plain ASCII means the same in both encodings, so it need not wait for its line to end.
            while cut < len(data) and data[cut] < 0x80:
                cut += 1
            if len(data) - cut > _LONG_LINE:
                cut = len(data) - _unfinished_tail(data)
            data, self._waiting = data[:cut], data[cut:]
        return "".join(_decode_line(line) for line in data.splitlines(keepends=True)).replace("\0", "")


def _unfinished_tail(data: bytes) -> int:
    """How many bytes at the end are the start of an unfinished UTF-8 character."""
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    decoder.decode(data[-4:])
    return len(decoder.getstate()[0])


def _decode_line(line: bytes) -> str:
    try:
        return line.decode("utf-8")
    except UnicodeDecodeError:
        return line.decode("oem", "replace")


class SecretFilter:
    """Redacts a stream. Text is let through only up to a place where no secret can be cut in two.

    That is the end of the last whole word, or of the last whole line when the line announces a token.
    The last word of an unfinished line therefore appears a little later than the program wrote it.
    """

    def __init__(self, audit: AuditLog) -> None:
        self._audit = audit
        self._held = ""

    def feed(self, text: str, final: bool = False) -> str:
        held = self._held + text
        cut = len(held) if final else self._safe_cut(held)
        self._held = held[cut:]
        return self._audit.redact(held[:cut]) if cut else ""

    def _safe_cut(self, held: str) -> int:
        cut = held.rfind("\n") + 1
        line = held[cut:]
        if not _TOKEN_AHEAD.search(line):
            cut = len(held) - len(line) + max((line.rfind(blank) for blank in " \t\r"), default=-1) + 1
        if len(held) - cut <= _LONG_WORD:
            return cut
        # A word without an end. Let its start go, but keep more than the longest spelling of a key, and do
        # not cut inside something that is already known to be secret.
        masked = self._audit.mask(held)
        end = len(held) - _LONGEST_SECRET
        while end > cut and masked[end - 1] == masked[end] == MASK:
            end -= 1
        # A megabyte that is one single secret does not exist, so it is no reason to hold back even more.
        return len(held) if end <= cut and len(held) > _LONGEST_HELD else end


class _Output:
    """Keeps the start and the end of a long output, and counts what was dropped between them."""

    def __init__(self, limit: int) -> None:
        self._half = limit // 2
        self._head = ""
        self._tail = ""
        self._total = 0
        self._lock = threading.Lock()

    def add(self, text: str) -> None:
        with self._lock:
            self._total += len(text)
            room = self._half - len(self._head)
            if room > 0:
                self._head += text[:room]
                text = text[room:]
            self._tail += text
            if len(self._tail) > 2 * self._half:
                self._tail = self._tail[-self._half:]

    def read(self, offset: int = 0, limit: int | None = None) -> tuple[str, int, int]:
        """Text from ``offset`` on, the offset after it, and how many characters in it were dropped."""
        with self._lock:
            tail = self._tail[-self._half:]
            tail_start = self._total - len(tail)
            offset = min(max(offset, 0), self._total)
            text, missing = self._head[offset:], 0
            if offset <= len(self._head):
                missing = tail_start - len(self._head)
            elif offset < tail_start:
                missing = tail_start - offset
            if missing:
                text += f"\n[... {missing:,} characters were not kept ...]\n"
            text += tail[max(0, offset - tail_start):]
            if limit is not None and len(text) > limit:
                if not missing:
                    return text[:limit], offset + limit, 0
                text = text[-limit:]
            return text, self._total, missing


# --- One child tree ----------------------------------------------------------


class _Child:
    """One job, its first process, and the thread that reads its output."""

    def __init__(self, info: ProcessInfo, limit: int) -> None:
        self.id = info.id
        self.info = info
        self.output = _Output(limit)
        self.finished = threading.Event()
        self.killed = False
        self.process = 0
        self.job = 0
        self.lock = threading.Lock()  # guards the handles against use after close
        self.reader: threading.Thread | None = None

    def exited(self, seconds: float) -> bool:
        return _kernel32.WaitForSingleObject(self.process, int(seconds * 1000)) == _WAIT_OBJECT_0

    def exit_code(self) -> int | None:
        code = wintypes.DWORD()
        if not _kernel32.GetExitCodeProcess(self.process, ctypes.byref(code)):
            return None
        return ctypes.c_int32(code.value).value if code.value >= 0xC0000000 else code.value

    def active(self) -> int:
        with self.lock:
            return _active_processes(self.job) if self.job else 0

    def terminate(self) -> None:
        """End every process in the job and wait until they are gone."""
        with self.lock:
            if not self.job:
                return
            _kernel32.TerminateJobObject(self.job, 1)
            limit = time.monotonic() + _KILL_SECONDS
            while _active_processes(self.job) and time.monotonic() < limit:
                time.sleep(0.005)

    def close(self) -> None:
        with self.lock:
            for handle in (self.job, self.process):
                if handle:
                    _kernel32.CloseHandle(handle)
            self.job = self.process = 0


def _active_processes(job: int) -> int:
    data = ctypes.create_string_buffer(48)
    if not _kernel32.QueryInformationJobObject(job, _JOB_ACCOUNTING, data, 48, None):
        return 0
    return struct.unpack_from("<I", data, 40)[0]


def _create_job(memory: int | None = None) -> int:
    job = _kernel32.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = ctypes.create_string_buffer(144)  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION on x64
    flags = _KILL_ON_JOB_CLOSE | _DIE_ON_UNHANDLED_EXCEPTION
    if memory is not None:
        flags |= _JOB_MEMORY
        struct.pack_into("<Q", limits, 120, memory)  # JobMemoryLimit
    struct.pack_into("<I", limits, 16, flags)
    if not _kernel32.SetInformationJobObject(job, _JOB_EXTENDED_LIMITS, limits, 144):
        error = ctypes.WinError(ctypes.get_last_error())
        _kernel32.CloseHandle(job)
        raise error
    return job


def _pipe() -> tuple[int, int]:
    read, write = wintypes.HANDLE(), wintypes.HANDLE()
    if not _kernel32.CreatePipe(ctypes.byref(read), ctypes.byref(write), None, 0):
        raise ctypes.WinError(ctypes.get_last_error())
    return read.value, write.value


def _inheritable(handle: int) -> int:
    copy, this = wintypes.HANDLE(), wintypes.HANDLE(-1)
    if not _kernel32.DuplicateHandle(this, handle, this, ctypes.byref(copy), 0, True, _DUPLICATE_SAME_ACCESS):
        raise ctypes.WinError(ctypes.get_last_error())
    return copy.value


# Windows then reports an error only to the program, and opens no box that waits for a click.
_NO_ERROR_BOXES = 0x0001 | 0x0002 | 0x8000  # SEM_FAILCRITICALERRORS, SEM_NOGPFAULTERRORBOX, SEM_NOOPENFILEERRORBOX


def no_error_boxes() -> None:
    """For this process and, because they inherit it, for every program that it starts from now on."""
    _kernel32.SetErrorMode(_kernel32.GetErrorMode() | _NO_ERROR_BOXES)


@contextlib.contextmanager
def _no_box_here() -> Iterator[None]:
    """The same for this thread only, while it starts a program that may be damaged."""
    before = wintypes.DWORD()
    changed = _kernel32.SetThreadErrorMode(_NO_ERROR_BOXES, ctypes.byref(before))
    try:
        yield
    finally:
        if changed:
            _kernel32.SetThreadErrorMode(before.value, None)


def _create_suspended(program: str, line: str, cwd: str, env: Mapping[str, str],
                      handles: tuple[int, int, int], job: int | None) -> _ProcessInformation:
    """Create a process that has not run yet and that inherits exactly the three given handles.

    With ``job`` it is in that job from its first moment. Without, the caller has to put it there.
    """
    # Windows reads these arrays only when it creates the process, so they must live until then.
    values = {_ATTRIBUTE_HANDLE_LIST: (wintypes.HANDLE * 3)(*handles)}
    if job is not None:
        values[_ATTRIBUTE_JOB_LIST] = (wintypes.HANDLE * 1)(job)
    size = ctypes.c_size_t()
    _kernel32.InitializeProcThreadAttributeList(None, len(values), 0, ctypes.byref(size))
    attributes = ctypes.create_string_buffer(size.value)
    if not _kernel32.InitializeProcThreadAttributeList(attributes, len(values), 0, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        for attribute, value in values.items():
            if not _kernel32.UpdateProcThreadAttribute(attributes, 0, attribute, value, ctypes.sizeof(value),
                                                       None, None):
                raise ctypes.WinError(ctypes.get_last_error())
        startup = _StartupInfo(cb=ctypes.sizeof(_StartupInfo), dwFlags=_USE_STD_HANDLES, hStdInput=handles[0],
                               hStdOutput=handles[1], hStdError=handles[2],
                               lpAttributeList=ctypes.addressof(attributes))
        block = ctypes.create_unicode_buffer(
            "\0".join(f"{name}={env[name]}" for name in sorted(env, key=str.upper)) + "\0")
        created = _ProcessInformation()
        flags = _CREATE_SUSPENDED | _CREATE_UNICODE_ENVIRONMENT | _EXTENDED_STARTUPINFO | _CREATE_NO_WINDOW
        with _no_box_here():
            done = _kernel32.CreateProcessW(program, ctypes.create_unicode_buffer(line), None, None, True, flags,
                                            block, cwd, ctypes.byref(startup), ctypes.byref(created))
            error = ctypes.get_last_error()
        if not done:
            raise ctypes.WinError(error)
        return created
    finally:
        _kernel32.DeleteProcThreadAttributeList(attributes)


class Connection:
    """A program that Buddy talks with. Made by ``ProcessManager.connect``."""

    def __init__(self, manager: ProcessManager, child: _Child, inbox: queue.Queue[bytes | None]) -> None:
        self._manager, self._child, self._inbox = manager, child, inbox

    @property
    def running(self) -> bool:
        return not self._child.finished.is_set()

    @property
    def exit_code(self) -> int | None:
        return self._child.info.exit_code

    def write(self, data: bytes) -> None:
        """Queue data for the program. Raises ProcessError when it ended, or does not take its input."""
        if not self.running:
            raise ProcessError("The program has ended.")
        try:
            self._inbox.put_nowait(data)
        except queue.Full:
            raise ProcessError("The program does not take its input any more.") from None

    def end_input(self) -> None:
        while True:
            try:
                return self._inbox.put_nowait(None)
            except queue.Full:
                try:
                    self._inbox.get_nowait()
                except queue.Empty:
                    pass

    def error_text(self) -> str:
        return self._child.output.read()[0]

    def close(self, seconds: float = 2.0) -> None:
        """Close its input, which asks it to end, and end the whole tree if it does not within ``seconds``."""
        self.end_input()
        if not self._child.finished.wait(seconds):
            self._manager._kill([self._child])


# --- The manager -------------------------------------------------------------


class ProcessManager:
    def __init__(self, config: Config, output_limit: int = MAX_OUTPUT_CHARS) -> None:
        self._config = config
        self._audit = AuditLog(config)  # only to redact: output is cleaned before it is kept, cut or passed on
        self._output_limit = output_limit
        self._children: dict[str, _Child] = {}
        self.stops = 0  # counts kill_all, so that whoever waits to start something can see it
        self._lock = threading.Lock()

    def run(self, command: Command, cwd: str | Path, env: Mapping[str, str] | None = None,
            timeout: float | None = None, cancel: threading.Event | None = None,
            on_output: Callable[[str], None] | None = None, *, task_id: str | None = None,
            stdin: bytes | Iterable[bytes] | None = None, label: str | None = None,
            memory: int | None = None, output_limit: int | None = None) -> ProcessResult:
        """Run to the end. Whatever is still alive in the tree afterwards is ended too.

        ``memory`` is the most bytes that the whole tree may use together; requests beyond it fail.
        ``output_limit`` is the most characters to keep, in place of the manager's own limit.
        ``env`` is added to Buddy's own cleaned environment. ``on_output`` is called on another thread, and so
        are the parts of ``stdin`` when it is not plain bytes. Secrets are already removed from the output.
        Raises ProcessError when the program cannot be started.
        """
        if timeout is None:
            timeout = self._config.limits.command_timeout
        started = time.monotonic()
        if cancel is not None and cancel.is_set():
            return ProcessResult(None, "", 0.0, cancelled=True)
        child = self._launch(command, cwd, env, on_output, task_id, stdin, label, background=False, memory=memory,
                             output_limit=output_limit)
        timed_out = cancelled = False
        try:
            while not child.exited(_POLL_SECONDS):
                cancelled = cancel is not None and cancel.is_set()
                timed_out = not cancelled and time.monotonic() - started >= timeout
                if cancelled or timed_out:
                    break
        finally:
            code = self._finish(child, forced=cancelled or timed_out)
        text, _, missing = child.output.read()
        return ProcessResult(code, text, time.monotonic() - started, timed_out, cancelled, child.killed, bool(missing))

    def start(self, command: Command, cwd: str | Path, env: Mapping[str, str] | None = None,
              on_output: Callable[[str], None] | None = None, *, task_id: str | None = None) -> ProcessInfo:
        """Start a background process. It runs until it ends, is killed, or Buddy ends."""
        with self._lock:
            running = sum(child.info.background and not child.finished.is_set() for child in self._children.values())
        if running >= MAX_BACKGROUND:
            raise ProcessError(f"{running} background processes are already running. Stop one first.")
        child = self._launch(command, cwd, env, on_output, task_id, None, None, background=True)
        threading.Thread(target=self._watch, args=(child,), name=f"watch-{child.id}", daemon=True).start()
        return child.info

    def connect(self, command: Sequence[str], cwd: str | Path, env: Mapping[str, str] | None,
                on_data: Callable[[bytes], None], *, label: str, memory: int | None = None) -> Connection:
        """Start a program to talk with over its standard input and output, until it is closed or Buddy ends.

        ``on_data`` gets the raw output on another thread, and b"" at the end. It is foreign data and not
        redacted. Error output is kept apart, and redacted. The program is not one of the background processes
        that a task can see or stop.
        """
        inbox: queue.Queue[bytes | None] = queue.Queue(100)
        child = self._launch(command, cwd, env, None, None, iter(inbox.get, None), label, background=False,
                             memory=memory, output_limit=100_000, on_data=on_data)
        connection = Connection(self, child, inbox)

        def watch() -> None:
            self._watch(child)
            connection.end_input()

        threading.Thread(target=watch, name=f"watch-{child.id}", daemon=True).start()
        return connection

    def list(self) -> list[ProcessInfo]:
        """Running processes, and recently finished background ones. Oldest first."""
        with self._lock:
            return [child.info for child in self._children.values()]

    def get(self, process_id: str) -> ProcessInfo | None:
        with self._lock:
            child = self._children.get(process_id)
        return child.info if child else None

    def read(self, process_id: str, offset: int = 0, limit: int | None = None) -> tuple[str, int]:
        """Output from ``offset`` on, and the offset to continue from. Raises KeyError for an unknown id."""
        with self._lock:
            child = self._children[process_id]
        text, following, _ = child.output.read(offset, limit)
        return text, following

    def wait(self, process_id: str, timeout: float) -> bool:
        """True when the process has finished, or is unknown."""
        with self._lock:
            child = self._children.get(process_id)
        return child is None or child.finished.wait(timeout)

    def kill(self, process_id: str) -> bool:
        """End a process and everything it started. False when it is not running."""
        with self._lock:
            child = self._children.get(process_id)
        return child is not None and self._kill([child]) == 1

    def kill_task(self, task_id: str) -> int:
        with self._lock:
            children = [child for child in self._children.values() if child.info.task_id == task_id]
        return self._kill(children)

    def kill_all(self) -> int:
        """End every child tree. Returns how many were running."""
        self.stops += 1
        with self._lock:
            children = list(self._children.values())
        return self._kill(children)

    def _kill(self, children: Sequence[_Child]) -> int:
        running = [child for child in children if not child.finished.is_set()]
        for child in running:
            child.killed = True
            child.terminate()
        for child in running:
            child.finished.wait(_KILL_SECONDS)
        return len(running)

    # One child from start to end

    def _launch(self, command: Command, cwd: str | Path, env: Mapping[str, str] | None,
                on_output: Callable[[str], None] | None, task_id: str | None, stdin: bytes | Iterable[bytes] | None,
                label: str | None, background: bool, memory: int | None = None,
                output_limit: int | None = None, on_data: Callable[[bytes], None] | None = None) -> _Child:
        cwd = str(cwd)
        if not os.path.isdir(cwd):
            raise ProcessError(f"The folder {cwd} does not exist.")
        environment = child_environment(self._config, env)
        argv = powershell_argv(command) if isinstance(command, str) else list(command)
        if not argv or any("\0" in part for part in argv):
            raise ProcessError("The command is empty or contains a zero character.")
        program = find_program(argv[0], cwd, environment)
        line = subprocess.list2cmdline(argv)
        if len(line) > MAX_COMMAND_LINE:
            raise ProcessError(f"The command is too long for Windows ({len(line):,} characters, at most "
                               f"{MAX_COMMAND_LINE:,}). Write it to a file and run that.")
        info = ProcessInfo(secrets.token_hex(4), label or command_text(command), cwd, 0, task_id, background, True,
                           None, time.time(), None)
        child = _Child(info, output_limit or self._output_limit)
        try:
            self._create(child, program, line, cwd, environment, on_output, stdin, memory, on_data)
        except OSError as exc:
            raise ProcessError(f"{program} could not be started: {exc.strerror}") from None
        return child

    def _create(self, child: _Child, program: str, line: str, cwd: str, env: Mapping[str, str],
                on_output: Callable[[str], None] | None, stdin: bytes | Iterable[bytes] | None,
                memory: int | None, on_data: Callable[[bytes], None] | None = None) -> None:
        ours: list[int] = []  # handles to close here whatever happens
        created = None
        try:
            output_read, output_write = _pipe()
            ours += [output_read, output_write]
            input_write = None
            if stdin is None:
                with open(os.devnull, "rb") as nothing:
                    ours.append(_inheritable(msvcrt.get_osfhandle(nothing.fileno())))
            else:
                input_read, input_write = _pipe()
                ours += [input_read, input_write]
                ours.append(_inheritable(input_read))
            inherited = [ours[-1]]
            data_read = None
            if on_data is not None:
                data_read, data_write = _pipe()
                ours += [data_read, data_write]
            for pipe in (output_write if data_read is None else data_write, output_write):
                inherited.append(_inheritable(pipe))
                ours.append(inherited[-1])

            child.job = _create_job(memory)
            try:
                created = _create_suspended(program, line, cwd, env, tuple(inherited), child.job)
                child.process = created.hProcess
            except OSError:  # in two steps instead, which also gives the plain error when the program is at fault
                created = _create_suspended(program, line, cwd, env, tuple(inherited), None)
                child.process = created.hProcess
                if not _kernel32.AssignProcessToJobObject(child.job, child.process):
                    raise ctypes.WinError(ctypes.get_last_error())
            child.info = _changed(child.info, pid=created.dwProcessId)

            ours.remove(output_read)
            reader = os.fdopen(msvcrt.open_osfhandle(output_read, os.O_RDONLY | os.O_BINARY), "rb", buffering=0)
            child.reader = threading.Thread(target=_read_output,
                                            args=(reader, child.output, on_output, SecretFilter(self._audit)),
                                            name=f"output-{child.id}", daemon=True)
            child.reader.start()
            if data_read is not None and on_data is not None:
                ours.remove(data_read)
                data = os.fdopen(msvcrt.open_osfhandle(data_read, os.O_RDONLY | os.O_BINARY), "rb", buffering=0)
                threading.Thread(target=_read_data, args=(data, on_data), name=f"data-{child.id}", daemon=True).start()
            if input_write is not None:
                ours.remove(input_write)
                writer = os.fdopen(msvcrt.open_osfhandle(input_write, os.O_WRONLY | os.O_BINARY), "wb", buffering=0)
                threading.Thread(target=_write_input, args=(writer, stdin), name=f"input-{child.id}",
                                 daemon=True).start()

            # Registered before it runs, so kill_all can never miss a running child.
            with self._lock:
                self._children[child.id] = child
            if _kernel32.ResumeThread(created.hThread) == 0xFFFFFFFF:
                raise ctypes.WinError(ctypes.get_last_error())
        except BaseException:
            with self._lock:
                self._children.pop(child.id, None)
            if child.process:
                _kernel32.TerminateProcess(child.process, 1)
            child.close()
            child.finished.set()
            raise
        finally:
            for handle in ours:
                _kernel32.CloseHandle(handle)
            if created is not None:
                _kernel32.CloseHandle(created.hThread)

    def _watch(self, child: _Child) -> None:
        while not child.exited(1.0):
            pass
        # A launcher may end while the server it started goes on. That still counts as running.
        while child.active():
            time.sleep(0.2)
        self._finish(child, forced=False)

    def _finish(self, child: _Child, forced: bool) -> int | None:
        """End what is left of the tree, collect the last output and release the handles."""
        code = None if forced or child.killed else child.exit_code()
        if not forced and child.reader is not None:
            child.reader.join(_DRAIN_SECONDS)
        child.terminate()
        if child.reader is not None:
            child.reader.join(_KILL_SECONDS)
        child.close()
        child.info = _changed(child.info, running=False, exit_code=code, finished_at=time.time())
        with self._lock:
            if not child.info.background:
                self._children.pop(child.id, None)
            done = [key for key, other in self._children.items() if not other.info.running]
            for key in done[:-KEEP_FINISHED]:
                del self._children[key]
        child.finished.set()
        return code


def _changed(info: ProcessInfo, **values: object) -> ProcessInfo:
    return ProcessInfo(**{**info.__dict__, **values})  # type: ignore[arg-type]


def _read_output(stream: object, output: _Output, on_output: Callable[[str], None] | None,
                 clean: SecretFilter) -> None:
    decoder = OutputDecoder()
    with stream:  # type: ignore[attr-defined]
        while True:
            try:
                data = stream.read(65_536)  # type: ignore[attr-defined]
            except OSError:
                data = b""
            text = clean.feed(decoder.feed(data or b"", final=not data), final=not data)
            if text:
                output.add(text)
                if on_output is not None:
                    try:
                        on_output(text)
                    except Exception:  # a broken listener must not block the child
                        on_output = None
            if not data:
                return


def _read_data(stream: object, on_data: Callable[[bytes], None]) -> None:
    with stream:  # type: ignore[attr-defined]
        while True:
            try:
                data = stream.read(65_536)  # type: ignore[attr-defined]
            except OSError:
                data = b""
            try:
                on_data(data or b"")
            except Exception:  # a broken listener must not block the program
                on_data = lambda _: None
            if not data:
                return


def _write_input(stream: object, data: bytes | Iterable[bytes]) -> None:
    parts = iter([data] if isinstance(data, bytes) else data)
    try:
        with stream:  # type: ignore[attr-defined]
            for part in parts:
                view = memoryview(part)
                while view:
                    view = view[stream.write(view):]  # type: ignore[attr-defined]
    except OSError:
        pass  # the child ended or stopped reading
    finally:
        if hasattr(parts, "close"):
            parts.close()  # a generator ends here and now, not when it is collected
