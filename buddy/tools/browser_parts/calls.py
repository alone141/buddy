"""How a tool reaches the browser thread, and how it names things."""

from __future__ import annotations

import time
from typing import Any, Callable

from ...types import ToolContext, ToolResult
from .errors import BrowserError
from .engine import BrowserService, Session


def service_of(ctx: ToolContext) -> BrowserService:
    service = ctx.services.get("browser")
    if service is None:
        raise BrowserError("The browser is not running.")
    return service


def on_browser(ctx: ToolContext, fn: Callable[[Session], Any], timeout: float = 60.0) -> Any:
    left = ctx.deadline - time.monotonic()

    def unless_away(session: Session) -> Any:
        if session.away:
            raise BrowserError("The user is working with this page by hand right now. Nothing was done. Ask with ask_user whether the page is free again.")
        return fn(session)

    return service_of(ctx).call(ctx.task_id, unless_away, max(0.1, min(timeout, left)), ctx.cancel)


def room_for(ctx: ToolContext) -> int:
    return max(500, min(12000, ctx.config.limits.tool_output_chars - 2500))


def name_of(info: dict[str, Any], show: Callable[[str, int], str]) -> str:
    """An element in words. ``show`` prepares its text for the reader: the model, or the user on the card."""
    if not info:
        return "the page"
    label = show(info.get("label", ""), 300).replace('"', "'")
    also = show(info["also"], 300).replace('"', "'") if info.get("also") else ""
    return (f'{info["kind"]} "{label}"' if label else f"{info['kind']} without a label") + (f' (labelled "{also}")' if also else "")


def reading_tool(fn: Callable[[dict[str, Any], ToolContext], str | ToolResult]) -> Callable[[dict[str, Any], ToolContext], ToolResult]:
    def run(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            result = fn(args, ctx)
        except BrowserError as error:
            return ToolResult(str(error), is_error=True)
        return result if isinstance(result, ToolResult) else ToolResult(result)
    return run
