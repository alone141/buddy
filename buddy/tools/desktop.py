"""Desktop tools: see windows and the screen, click, type, press keys and scroll.

Off by default. Everything asks each time. The user approves in Buddy's own page, so that page is in
front at that moment. An action therefore brings the approved window to the front first, checks that it
really is the same window, and does nothing otherwise.
"""

from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Callable

from .. import screen
from ..screen import KeyEvent, MouseEvent, Rect, Window
from ..types import ApprovalStatus, Risk, Tool, ToolContext, ToolResult
from .browser_parts.private import looks_like_card, private_name
from .browser_parts.sites import _own_listening_ports
from .browser_parts.text import clean, shorten, for_card

if TYPE_CHECKING:
    from ..config import Config

MAX_SIDE = 1400  # longest side of a picture for the model
TYPE_CHUNK = 20
CLOSE_BY = 24  # lines of the picture above and below a click that must still look the same, over the whole width of the window

# Windows of web browsers, by what the browser engine calls them. The programs are only a second net.
_BROWSER_CLASSES = ("Chrome_WidgetWin_", "Mozilla", "IEFrame", "ApplicationFrameWindow", "Windows.UI.Core.CoreWindow")
_BROWSERS = {"chrome.exe", "msedge.exe", "chromium.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe", "iexplore.exe",
             "msedgewebview2.exe"}
_BUDDY_TITLE = re.compile(r"(\(\d+\)\s*)?buddy\b", re.IGNORECASE)  # the page's own title, with its count of waiting questions
_SIGN_IN_PROGRAMS = {"consent.exe", "logonui.exe", "credentialuibroker.exe", "lockapp.exe", "winlogon.exe"}
_KEYS = {
    "enter": 0x0D, "return": 0x0D, "tab": 0x09, "escape": 0x1B, "esc": 0x1B, "space": 0x20, "backspace": 0x08, "delete": 0x2E,
    "insert": 0x2D, "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22, "up": 0x26, "down": 0x28, "left": 0x25,
    "right": 0x27, "arrowup": 0x26, "arrowdown": 0x28, "arrowleft": 0x25, "arrowright": 0x27, "menu": 0x5D,
    **{f"f{number}": 0x6F + number for number in range(1, 13)},
    **{char: ord(char.upper()) for char in "abcdefghijklmnopqrstuvwxyz0123456789"},
}
_MODIFIERS = {"ctrl": 0x11, "control": 0x11, "alt": 0x12, "shift": 0x10, "win": 0x5B, "windows": 0x5B}


class DesktopError(Exception):
    """A refusal or failure. The message is shown to the model."""


@dataclass(frozen=True)
class View:
    """The last picture a task took. Click positions refer to it."""

    origin: tuple[int, int]
    scale: float  # screen pixels for one pixel of the picture
    size: tuple[int, int]
    window: Window | None
    rects: dict[int, Rect]  # where every window was at that moment
    area: Rect
    png: bytes


@dataclass(frozen=True)
class Target:
    """What an approval is about."""

    args: dict[str, Any]
    window: Window
    point: tuple[int, int] | None = None
    over: int = 0  # the window that was visible at the point when Buddy asked: this one or its menu. 0: it was covered
    control: str = ""  # what is at the point, as Windows says, or as the model says when it was covered
    view: View | None = None  # the picture that the point was taken from


def parse_combination(text: str) -> tuple[list[int], int]:
    """Virtual key codes: the keys to hold, and the key to press. Raises DesktopError."""
    *held, key = [piece.strip().lower() for piece in text.split("+")]
    unknown = [name for name in held if name not in _MODIFIERS] or ([key] if key not in _KEYS else [])
    if unknown:
        raise DesktopError(f"{unknown[0]!r} is not a known key. Examples: enter, ctrl+s, alt+f4, pagedown.")
    codes = list(dict.fromkeys(_MODIFIERS[name] for name in held))
    if {0x11, 0x12} <= set(codes) and key == "delete":
        raise DesktopError("Ctrl+Alt+Delete belongs to Windows.")
    if 0x5B in codes and key == "l":
        raise DesktopError("Buddy does not lock the PC.")
    return codes, _KEYS[key]


def _tell(ctx: ToolContext, text: str, limit: int = 150) -> str:
    """Text of other programs for the model. Redacted before it is cut: a piece of a key is not recognised."""
    line = clean(text)
    return shorten(line if ctx.audit is None else ctx.audit.redact(line), limit)


def _describe(window: Window, show: Callable[[str], str]) -> str:
    return f"\"{show(window.title) or '(no title)'}\" ({window.process or 'unknown program'})"


def _same_name(first: str, second: str) -> bool:
    return clean(first).casefold() == clean(second).casefold()


class DesktopTools:
    def __init__(self, config: Config, native: Any = None) -> None:
        self.config = config
        self.native = native or screen.Native()
        self._views: OrderedDict[str, View] = OrderedDict()  # by task
        self._one_at_a_time = threading.Lock()  # two tasks must not type into each other's windows
        self._sent = False  # whether the running action sent any input
        self._targets: OrderedDict[str, Target] = OrderedDict()  # by call

    @staticmethod
    def _remember(table: OrderedDict[str, Any], key: str, value: Any, most: int = 200) -> None:
        table[key] = value
        table.move_to_end(key)
        while len(table) > most:
            table.popitem(last=False)

    # Which windows are off limits

    @staticmethod
    def _browser_of(ctx: ToolContext) -> Any:
        return (ctx.services or {}).get("browser")

    def refusal(self, window: Window, ctx: ToolContext) -> str | None:
        """Why Buddy may not act on this window, or None."""
        pids, console = self.native.own_windows()
        browser = self._browser_of(ctx)
        # Buddy's own browser too: the user may be signing in there by hand.
        if window.pid in pids or window.handle == console or self._shows_buddy(window) or (browser is not None and browser.owns_process(window.pid)):
            return "This is Buddy's own window. The agent can never act on it."
        if window.process in _SIGN_IN_PROGRAMS or "credential" in window.class_name.lower():
            return "This is a Windows sign-in or security prompt. Only the user can answer it."
        if not window.process or self.native.runs_higher(window.pid):
            return "This program runs with more rights than Buddy, so Buddy cannot act on it."
        return None

    def _shows_buddy(self, window: Window) -> bool:
        """Whether a browser window shows Buddy's page, by its title, or by its address while it loads."""
        if window.process not in _BROWSERS and not window.class_name.startswith(_BROWSER_CLASSES):
            return False
        title = clean(window.title)
        port = self.config.web.port
        ports = {port} if port else _own_listening_ports()
        return bool(_BUDDY_TITLE.match(title)) or any(re.search(rf"(?<![\w.]){re.escape(host)}:{number}\b", title)
                                                     for number in ports for host in ("localhost", "127.0.0.1", "[::1]", self.config.web.host))

    def _window(self, handle: int) -> Window:
        window = self.native.window(handle)
        if window is None:
            raise DesktopError(f"There is no window {handle}. Use desktop_windows to list them.")
        return window

    # Approval

    def _target(self, args: dict[str, Any], ctx: ToolContext) -> Target:
        known = self._targets.get(ctx.call_id)
        if known is not None:
            return known
        window = self._window(args["window"])
        target = Target(args, window)
        if "x" in args or "y" in args:
            target = self._target_at(args, ctx, window)
        self._remember(self._targets, ctx.call_id, target)
        return target

    def _belongs(self, handle: int, window: Window) -> bool:
        """The window itself, or a menu, list or dialog of it. Another window of the same program does not count."""
        return handle == window.handle or (handle != 0 and self.native.owner_of(handle) == window.handle)

    def _target_at(self, args: dict[str, Any], ctx: ToolContext, window: Window) -> Target:
        point = self._point(args, ctx, window)
        over = self.native.window_at(*point)
        if not self._belongs(over, window):
            if "direction" not in args and not args.get("label"):
                raise DesktopError("Another window covers this position, so the approval card cannot show what is there. Give label: the "
                                   "exact name of the control, as you read it in the picture. Buddy checks it right before it clicks.")
            return Target(args, window, point, 0, args.get("label") or "", self._views.get(ctx.task_id))
        name = self._name_at(point)
        if args.get("label") and not self._is_named(name, args["label"], ctx):
            raise DesktopError(self._other_name(name, args["label"], ctx))
        return Target(args, window, point, over, name, self._views.get(ctx.task_id))

    def _name_at(self, point: tuple[int, int]) -> str:
        found = self.native.control_at(*point)
        return clean(found.name) if found is not None else ""

    @staticmethod
    def _is_named(name: str, label: str, ctx: ToolContext) -> bool:
        # A name that holds a key never fits, or the answers would confirm guesses of it.
        hidden = ctx.audit is not None and ctx.audit.redact(name) != name
        return bool(name) and not hidden and _same_name(name, label)

    @staticmethod
    def _other_name(name: str, label: str, ctx: ToolContext) -> str:
        there = f'"{_tell(ctx, name)}" is at this position, not' if name else "The program does not say what is at this position, so Buddy cannot confirm"
        return f'{there} "{_tell(ctx, label)}".'

    def _point(self, args: dict[str, Any], ctx: ToolContext, window: Window) -> tuple[int, int]:
        if "x" not in args or "y" not in args:
            raise DesktopError("Give both x and y.")
        view = self._views.get(ctx.task_id)
        if view is None:
            raise DesktopError("Take a picture with desktop_screenshot first. x and y are positions in that picture.")
        if args["x"] >= view.size[0] or args["y"] >= view.size[1]:
            raise DesktopError(f"The position is outside the last picture, which is {view.size[0]} by {view.size[1]}.")
        if view.window is not None and view.window.handle != window.handle:
            raise DesktopError("The last picture shows another window. Take a new picture.")
        if window.minimized or view.rects.get(window.handle) != window.rect:
            raise DesktopError("The window moved since the last picture, or was not in it. Take a new picture.")
        x = view.origin[0] + int((args["x"] + 0.5) * view.scale)
        y = view.origin[1] + int((args["y"] + 0.5) * view.scale)
        left, top, right, bottom = window.rect
        if not (left <= x < right and top <= y < bottom):
            raise DesktopError("The position is outside this window.")
        return x, y

    def _same_window(self, target: Target, ctx: ToolContext) -> Window:
        show = lambda text: _tell(ctx, text)
        now = self.native.window(target.window.handle)
        was = target.window
        if now is None or (now.pid, now.process, now.class_name) != (was.pid, was.process, was.class_name):
            raise DesktopError(f"The window {_describe(was, show)} is gone.")
        if now.title != was.title:
            raise DesktopError(f"The window was {_describe(was, show)} and is now {_describe(now, show)}.")
        if target.point is not None and now.rect != was.rect and not now.minimized:
            raise DesktopError("The window moved or changed its size. Take a new picture.")
        return now

    def forbid(self, args: dict[str, Any], ctx: ToolContext) -> str | None:
        try:
            target = self._targets.get(ctx.call_id)
            if target is not None:
                self._same_window(target, ctx)
            else:
                # After a restart Buddy no longer knows which window the user saw on the card.
                approval = ctx.store.approval_for_call(ctx.call_id) if ctx.store is not None else None
                if approval is not None and approval.status is ApprovalStatus.APPROVED:
                    return "Buddy was restarted since this was approved, so it cannot check the window. Propose it again."
                target = self._target(args, ctx)
            if "key" in args:
                parse_combination(args["key"])
        except DesktopError as error:
            return str(error)
        if "text" in args:
            if looks_like_card(args["text"]):
                return "The text contains a payment card number. Buddy never types these."
            if any(len(key) >= 8 and key in args["text"] for key in ctx.config.known_keys()):
                return "The text contains Buddy's API key. Buddy never types it."
        return self.refusal(target.window, ctx)

    def card(self, phrase: Callable[[dict[str, Any], Target], str]) -> Callable[[dict[str, Any], ToolContext], str]:
        def summary(args: dict[str, Any], ctx: ToolContext) -> str:
            target = self._target(args, ctx)
            shown = replace(target, control=for_card(ctx, target.control, 200))
            return f"{phrase(args, shown)} in {_describe(target.window, lambda text: for_card(ctx, text, 200))}"
        return summary

    def detail(self, args: dict[str, Any], ctx: ToolContext) -> str:
        target = self._target(args, ctx)
        window = target.window
        show = lambda text: for_card(ctx, text)
        lines = [f"Window: {show(window.title)}", f"Program: {window.process}, process {window.pid}"]
        if target.point is not None:
            lines.append(f"Position on the screen: {target.point[0]}, {target.point[1]}")
            if target.over:
                lines.append(f"What is there: {show(target.control) or 'the program does not say what is there'}")
            elif target.control:
                lines.append(f"What is there: \"{show(target.control)}\", the model says. Another window covers the place, so Buddy "
                             "could not look. Right before the click it checks the name, and does nothing if it differs.")
        if "text" in args:
            lines += ["Text to type (a line break presses Enter):", args["text"]]
        if "key" in args:
            lines.append(f"Key: {args['key']}")
        if "x" in args and "direction" not in args:
            lines.append("Right before the click Buddy compares the whole row of this place, as wide as the window, with the model's picture, and does nothing if they look different.")
        return "\n".join([*lines, "Buddy brings this window to the front, then acts. If the window changed, it does nothing."])

    # Acting

    def _bring_to_front(self, target: Target, ctx: ToolContext) -> None:
        if self.native.secure_desktop():
            raise DesktopError("The PC is locked or Windows shows a security prompt.")
        reason = self.refusal(self._same_window(target, ctx), ctx)
        if reason:
            raise DesktopError(reason)
        if not self.native.activate(target.window.handle):
            raise DesktopError("Windows did not let Buddy bring the window to the front.")
        self._same_window(target, ctx)

    def _still_in_front(self, target: Target, ctx: ToolContext) -> None:
        if self.native.secure_desktop() or self.native.foreground() != target.window.handle:
            raise DesktopError("Another window came to the front, so Buddy stopped.")
        # A key can lead a browser window to Buddy's own page, and its title then says so.
        now = self.native.window(target.window.handle)
        reason = self.refusal(now, ctx) if now is not None else "The window is gone."
        if reason:
            raise DesktopError(reason)

    def _check_focus(self, target: Target) -> None:
        """Typing is refused when the control is private, and also when Buddy cannot tell."""
        control = self.native.focused_control()
        if control is None:
            raise DesktopError("Buddy cannot tell which field would receive the text, so it did not type.")
        if control.pid != target.window.pid and control.window != target.window.handle:
            raise DesktopError("The keyboard focus is in another program, so Buddy did not type.")
        if control.password or private_name(control.name):
            raise DesktopError("The text would go into a field for a password, a code or a card number. Buddy never fills these in.")

    def _wait_for_free_keys(self, ctx: ToolContext) -> None:
        end = time.monotonic() + 2
        while self.native.modifiers_down():
            if time.monotonic() > end or ctx.cancel.is_set():
                raise DesktopError("Someone is holding Shift, Ctrl, Alt or the Windows key.")
            time.sleep(0.05)

    def _send(self, *events: KeyEvent | MouseEvent) -> None:
        self._sent = True
        if not self.native.send(events):
            raise DesktopError("Windows did not accept the input.")

    def _check_place(self, target: Target, x: int, y: int, ctx: ToolContext) -> None:
        """The click must land where the user was told: in the approved window or its menu, on the named control."""
        handle = self.native.window_at(x, y)
        top = self.native.window(handle)
        if not self._belongs(handle, target.window) or (target.over and handle != target.over) or top is None or self.refusal(top, ctx):
            raise DesktopError("Another window covers this position.")
        if "direction" in target.args:
            return
        name = self._name_at((x, y))
        if target.control and not self._is_named(name, target.control, ctx):
            raise DesktopError(self._other_name(name, target.control, ctx) + " Take a new picture.")
        if not target.control and name:
            raise DesktopError(f'"{_tell(ctx, name)}" is at this position now, and the card could not say so. Take a new picture.')

    def _check_look(self, target: Target) -> None:
        """Compare the whole row of the click with the picture that the model chose the point from. A name can stand far from its button."""
        view = target.view
        if view is None:
            raise DesktopError("There is no picture to compare with. Take a new picture.")
        png = self.native.capture_window(self.native.window(target.window.handle), view.size) if view.window is not None \
            else self.native.capture_screen(view.area, view.size)
        y = target.args["y"]
        left, right = target.window.rect[0], target.window.rect[2]
        first, end = (int((edge - view.origin[0]) / view.scale) for edge in (left, right))
        (size, was), (now_size, now) = (screen.png_band(item, first, end, y - CLOSE_BY, y + CLOSE_BY + 1) for item in (view.png, png))
        if size != now_size or not screen.looks_alike(was, now, size):
            raise DesktopError("The place looks different from the picture. Take a new picture.")

    def acting(self, work: Callable[[dict[str, Any], ToolContext, Target], str]) -> Callable[[dict[str, Any], ToolContext], ToolResult]:
        def run(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
            with self._one_at_a_time:
                return act(args, ctx)

        def act(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
            target = self._targets.pop(ctx.call_id, None)
            self._sent = False
            try:
                if target is None or target.args != args:
                    raise DesktopError("Buddy no longer knows which window this was meant for.")
                if ctx.cancel.is_set():
                    raise DesktopError("Cancelled.")
                self._wait_for_free_keys(ctx)
                self._bring_to_front(target, ctx)
                return ToolResult(work(args, ctx, target) + " Use desktop_screenshot to see the result.")
            except (DesktopError, OSError) as error:
                after = "Input was already sent, so it may have taken effect. Take a picture before you try again." if self._sent \
                    else "Nothing was clicked or typed."
                return ToolResult(f"{error} {after}", is_error=True)
        return run

    def click(self, args: dict[str, Any], ctx: ToolContext, target: Target) -> str:
        assert target.point is not None
        down, up = {"left": (screen.LEFT_DOWN, screen.LEFT_UP), "right": (screen.RIGHT_DOWN, screen.RIGHT_UP),
                    "middle": (screen.MIDDLE_DOWN, screen.MIDDLE_UP)}[args.get("button", "left")]
        x, y = target.point
        self._check_place(target, x, y, ctx)
        self._check_look(target)
        self._still_in_front(target, ctx)
        once = [MouseEvent(down), MouseEvent(up)]
        self._send(MouseEvent(screen.MOUSE_MOVE, x, y), *once, *(once if args.get("double") else []))
        return f"Clicked \"{_tell(ctx, target.control)}\"." if target.control else "Clicked."

    def scroll(self, args: dict[str, Any], ctx: ToolContext, target: Target) -> str:
        left, top, right, bottom = self._same_window(target, ctx).rect
        x, y = target.point or ((left + right) // 2, (top + bottom) // 2)
        self._check_place(target, x, y, ctx)
        self._still_in_front(target, ctx)
        step = 120 if args["direction"] == "up" else -120
        self._send(MouseEvent(screen.MOUSE_MOVE, x, y), *[MouseEvent(screen.WHEEL, data=step)] * args.get("amount", 3))
        return "Scrolled."

    def type_text(self, args: dict[str, Any], ctx: ToolContext, target: Target) -> str:
        text = args["text"].replace("\r\n", "\n").replace("\r", "\n")
        done = 0
        # A tab or a line break can move the focus, so what follows it gets its own check.
        for piece in re.findall(r"[\t\n]|[^\t\n]{1,%d}" % TYPE_CHUNK, text):
            try:
                if ctx.cancel.is_set() or time.monotonic() > ctx.deadline:
                    raise DesktopError("Buddy was told to stop.")
                self._still_in_front(target, ctx)
                self._check_focus(target)
                if piece in "\t\n":
                    code = _KEYS["tab"] if piece == "\t" else _KEYS["enter"]
                    self._send(KeyEvent(code), KeyEvent(code, up=True))
                else:
                    data = piece.encode("utf-16-le")
                    units = [int.from_bytes(data[i:i + 2], "little") for i in range(0, len(data), 2)]
                    self._send(*[KeyEvent(unit, up, text=True) for unit in units for up in (False, True)])
            except DesktopError as error:
                raise DesktopError(f"{error} {done} of {len(text)} characters were typed.") from None
            done += len(piece)
            time.sleep(0.02)
        return f"Typed {done} characters."

    def press(self, args: dict[str, Any], ctx: ToolContext, target: Target) -> str:
        held, code = parse_combination(args["key"])
        writes = not set(held) & {0x11, 0x12, 0x5B} and (code in (0x20, 0x08, 0x2E) or 0x30 <= code <= 0x5A)
        pastes = (0x11 in held and code == ord("V")) or (0x10 in held and code == 0x2D)
        for turn in range(args.get("times", 1)):
            if turn and ctx.cancel.is_set():
                raise DesktopError(f"Buddy was told to stop. The key was pressed {turn} times.")
            self._still_in_front(target, ctx)
            if writes or pastes:
                self._check_focus(target)
            self._send(*[KeyEvent(key) for key in held], KeyEvent(code), KeyEvent(code, up=True),
                       *[KeyEvent(key, up=True) for key in reversed(held)])
            time.sleep(0.02)
        return f"Pressed {args['key']}."

    # Looking

    def list_windows(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        front = self.native.foreground()
        lines = []
        for window in self.native.windows()[:80]:
            left, top, right, bottom = window.rect
            place = "minimized" if window.minimized else f"{right - left} by {bottom - top} at {left}, {top}"
            note = ", in front" if window.handle == front else ""
            limits = " [off limits]" if self.refusal(window, ctx) else ""
            lines.append(f"{window.handle}: {_describe(window, lambda text: _tell(ctx, text))}, {place}{note}{limits}")
        screens = ", ".join(f"{n}: {r - l} by {b - t}" for n, (l, t, r, b) in enumerate(self.native.monitors(), 1))
        return ToolResult("Windows, front to back:\n" + "\n".join(lines or ["(none)"]) + f"\nScreens: {screens}")

    def screenshot_refusal(self, args: dict[str, Any], ctx: ToolContext) -> str | None:
        if not ctx.config.api.images:
            return f"The model is not set up to receive pictures. The user can change that (api.images in {ctx.config.path})."
        browser = self._browser_of(ctx)
        if args.get("window") is not None:
            window = self.native.window(args["window"])
            if window is not None and browser is not None and browser.owns_process(window.pid):
                return "This is Buddy's own window. The agent gets no picture of it."
        elif browser is not None:
            hand = browser.hand_window()
            if hand is not None and not hand["closed"]:
                return "The user is working in Buddy's browser window, perhaps to sign in, so Buddy takes no picture of the screen now. A picture of one window works."
        return None

    def screenshot_summary(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if args.get("window") is not None:
            window = self.native.window(args["window"])
            what = f"the window {_describe(window, lambda text: for_card(ctx, text, 200))}" if window else f"window {args['window']}"
        else:
            what = f"screen {args.get('screen', 1)}, with everything that is on it"
        return f"Take a picture of {what} and send it to the model"

    def screenshot(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            refusal = self.screenshot_refusal(args, ctx)
            if refusal:
                raise DesktopError(refusal)
            if self.native.secure_desktop():
                raise DesktopError("The PC is locked or Windows shows a security prompt.")
            window: Window | None = None
            if args.get("window") is not None:
                window = self._window(args["window"])
                if window.minimized:
                    raise DesktopError("The window is minimized, so there is nothing to see.")
                rect = window.rect
            else:
                screens = self.native.monitors()
                if not 1 <= args.get("screen", 1) <= len(screens):
                    raise DesktopError(f"There are {len(screens)} screens.")
                rect = screens[args.get("screen", 1) - 1]
            size, scale = fit(rect)
            rects = {item.handle: item.rect for item in self.native.windows() if not item.minimized}
            png = self.native.capture_window(window, size) if window else self.native.capture_screen(rect, size)
        except (DesktopError, OSError) as error:
            return ToolResult(str(error), is_error=True)
        self._remember(self._views, ctx.task_id, View(rect[:2], scale, size, window, rects, rect, png), 20)
        return ToolResult(f"Picture, {size[0]} by {size[1]}. For desktop_click, x and y are positions in this picture.", images=[png])


def fit(rect: Rect) -> tuple[tuple[int, int], float]:
    """Size of the picture, and how many screen pixels one of its pixels stands for."""
    width, height = rect[2] - rect[0], rect[3] - rect[1]
    if width < 1 or height < 1:
        raise DesktopError("The window has no size, so there is nothing to see.")
    scale = max(1.0, max(width, height) / MAX_SIDE)
    return (max(1, int(width / scale)), max(1, int(height / scale))), scale


def _shown_text(text: str) -> str:
    """The start of exactly what will be typed. The loop makes hidden characters visible."""
    return text if len(text) <= 80 else f"{text[:80]}… ({len(text)} characters)"


def tools(config: Config, native: Any = None) -> list[Tool]:
    """The desktop tools. ``native`` replaces the real desktop in tests."""
    desktop = DesktopTools(config, native)
    control = lambda _args, _ctx: Risk.CONTROL
    window = {"type": "integer", "description": "Number of the window from desktop_windows"}
    x = {"type": "integer", "minimum": 0, "description": "Position in the last picture, from its left side"}
    y = {"type": "integer", "minimum": 0, "description": "Position in the last picture, from its top"}

    def schema(required: list[str], **properties: dict[str, Any]) -> dict[str, Any]:
        return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}

    def acting(name: str, description: str, parameters: dict[str, Any], work: Any, phrase: Any) -> Tool:
        return Tool(name, description, parameters, desktop.acting(work), control, desktop.card(phrase), detail=desktop.detail,
                    forbid=desktop.forbid, always_ask=True)

    def click_phrase(args: dict[str, Any], target: Target) -> str:
        button = args.get("button", "left")
        verb = ("Double-click" if args.get("double") else "Click") + ("" if button == "left" else f" with the {button} button")
        shown = target.control.replace('"', "'")
        return f"{verb} \"{shown}\"" if shown else f"{verb} at {target.point[0]}, {target.point[1]}"

    return [
        Tool("desktop_windows", "List the open windows on the user's desktop with their numbers, titles and programs.",
             schema([]), desktop.list_windows, control, lambda _args, _ctx: "List the titles of all open windows for the model"),
        Tool("desktop_screenshot", "Take a picture of one window or one screen.",
             schema([], window={**window, "description": window["description"] + ", for a picture of only that window"},
                    screen={"type": "integer", "minimum": 1, "description": "Number of the screen, 1 if not given"}),
             desktop.screenshot, control, desktop.screenshot_summary, forbid=desktop.screenshot_refusal),
        acting("desktop_click", "Click in a window, at a position in the last picture.",
               schema(["window", "x", "y"], window=window, x=x, y=y,
                      label={"type": "string", "minLength": 1, "maxLength": 300,
                             "description": "Exact name of the control at this position, needed when another window covers it"},
                      button={"type": "string", "enum": ["left", "right", "middle"], "description": "left if not given"},
                      double={"type": "boolean", "description": "Double-click"}),
               desktop.click, click_phrase),
        acting("desktop_type", "Type text into the field that has the focus in a window. Never for passwords, codes or payment cards.",
               schema(["window", "text"], window=window, text={"type": "string", "minLength": 1, "maxLength": 5000}),
               desktop.type_text, lambda args, _target: f"Type \"{_shown_text(args['text'])}\""),
        acting("desktop_key", "Press a key or a combination such as enter, ctrl+s or alt+f4 in a window.",
               schema(["window", "key"], window=window, key={"type": "string", "minLength": 1, "maxLength": 40},
                      times={"type": "integer", "minimum": 1, "maximum": 20, "description": "How often, 1 if not given"}),
               desktop.press, lambda args, _target: f"Press {args['key']}"
               + (f" {args['times']} times" if args.get("times", 1) > 1 else "")),
        acting("desktop_scroll", "Turn the mouse wheel over a window.",
               schema(["window", "direction"], window=window, direction={"type": "string", "enum": ["up", "down"]},
                      amount={"type": "integer", "minimum": 1, "maximum": 30, "description": "Wheel steps, 3 if not given"}, x=x, y=y),
               desktop.scroll, lambda args, _target: f"Scroll {args['direction']}"),
    ]
