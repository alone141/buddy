"""Saving files from a site."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
from pathlib import Path
from typing import Any

from ... import paths
from ...types import AskAgain, RuleOffer, ToolContext, ToolResult
from .acting import Action, Click, press_mouse, typed_refusal
from .calls import on_browser, service_of
from .errors import BrowserError
from .look import ask_page
from .reading import go_to, open_problem
from .engine import Binding, explain, quietly, Session
from .text import clean, for_card


MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024


def _safe_file_name(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f\u202a-\u202e\u2066-\u2069]', "_", name).strip(" .")[:120] or "download"
    return "_" + name if re.match(r"(con|prn|aux|nul|com\d|lpt\d)(\.|$)", name, re.IGNORECASE) else name


class Download(Action):
    """Saves a file that a link or an address leads to."""

    first_lines = Click.first_lines

    def __init__(self, tool: str, verb: str, offer: str) -> None:
        super().__init__(tool, verb, offer)
        self._saved: dict[str, dict[str, str]] = {}  # by call, until its result is made

    def seconds(self) -> float:
        return 330.0

    def forbid(self, args: dict[str, Any], ctx: ToolContext) -> str | None:
        if not ctx.config.browser.downloads:
            return f"Downloads are turned off. The user can turn them on in Buddy's settings (browser.downloads in {ctx.config.path})."
        if (args.get("element") is None) == (args.get("url") is None):
            return "Give either element or url."
        if args.get("save_as") is not None:
            problem = paths.PathGuard(ctx.config, ctx.workspace).refusal(args["save_as"])
            if problem:
                return problem
        if args.get("url") is not None:
            return service_of(ctx).rules.check_url(args["url"]) or typed_refusal(args["url"], ctx)
        return super().forbid(args, ctx)

    def summary(self, args: dict[str, Any], ctx: ToolContext) -> str:
        target = for_card(ctx, args.get("save_as") or "the task's folder", 300)
        if args.get("url") is not None:
            return f"Download {for_card(ctx, args['url'], 300)} to {target}"
        return super().summary(args, ctx) + f", saved to {target}"

    def detail(self, args: dict[str, Any], ctx: ToolContext) -> str:
        where = f"Save as: {args.get('save_as') or '(the name the site gives)'}\nFolder: {ctx.workspace}\nThe file is saved, not opened."
        if args.get("url") is not None:
            service = service_of(ctx)
            host, session = service.rules.host_of(args["url"]), service.session_of(ctx.task_id)
            signed_in = f"\nBuddy uses your sign-in for {host}." if session is not None and host in session.spaces else ""
            return f"Address: {for_card(ctx, args['url'])}{signed_in}\n{where}"
        return super().detail(args, ctx) + "\n" + where

    def offers(self, args: dict[str, Any], ctx: ToolContext) -> list[RuleOffer]:
        if args.get("url") is None:
            return super().offers(args, ctx)
        host = service_of(ctx).rules.host_of(args["url"])
        return [RuleOffer(self.tool, "host", host, f"{self.offer_text} {host}")] if host else []

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult | AskAgain:
        result = self._run(args, ctx)
        entry = self._saved.pop(ctx.call_id, None)
        if entry is not None and isinstance(result, ToolResult):  # the task's list of files shows it, and it starts no trigger of the same task
            result.data["files"] = [entry]
        return result

    def _run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult | AskAgain:
        if args.get("url") is None:
            return super().run(args, ctx)
        refusal = self.forbid(args, ctx)
        if refusal:
            return ToolResult(refusal, is_error=True)
        try:
            return ToolResult(on_browser(ctx, lambda session: self._from_url(session, args, ctx), self.seconds()))
        except BrowserError as error:
            return ToolResult(str(error), is_error=True)

    async def act(self, session: Session, binding: Binding, args: dict[str, Any], ctx: ToolContext) -> str:
        page = binding.tab.page
        session.expect_download = True
        try:
            async with page.expect_download(timeout=30000) as waiting:
                # The download attribute makes the browser save a file that it would otherwise show, such as a PDF.
                await ask_page(binding.frame, op="save", token=binding.token, id=binding.node)
                await press_mouse(session, binding, args)
            return await self._save(session, await waiting.value, args, ctx)
        except (BrowserError, paths.PathError) as error:
            raise (error if isinstance(error, BrowserError) else BrowserError(str(error))) from None
        except Exception:
            raise BrowserError("No download started.") from None
        finally:
            session.expect_download = False

    async def _from_url(self, session: Session, args: dict[str, Any], ctx: ToolContext) -> str:
        space = session.spaces.get(session.service.rules.host_of(args["url"])) or await session.open_space()
        front, session.problems, session.expect_download = session.active, [], True
        page = await space.context.new_page()
        try:
            try:
                async with page.expect_download(timeout=30000) as waiting:
                    try:
                        response = await go_to(page, args["url"])
                    except Exception as error:
                        if "Download is starting" not in str(error) and "ERR_ABORTED" not in str(error):
                            raise BrowserError(open_problem(session, args["url"], str(error))) from None
                    else:
                        if response is not None and response.headers.get("x-buddy-proxy"):
                            raise BrowserError(open_problem(session, args["url"], ""))
                        if response is not None and response.status >= 400:
                            raise BrowserError(f"The site answered with status {response.status}. Nothing was saved.")
                        await page.evaluate("""() => { const a = document.createElement('a'); a.href = location.href;
                            a.download = ''; document.documentElement.append(a); a.click(); }""")
                return await self._save(session, await waiting.value, args, ctx)
            except (BrowserError, paths.PathError) as error:
                raise BrowserError(str(error)) from None
            except Exception as error:
                raise BrowserError(f"The download failed: {explain(error, session.redact)}") from None
        finally:
            session.expect_download = False
            await quietly(page.close())
            if front in session.tabs:
                session.active = front

    async def _save(self, session: Session, download: Any, args: dict[str, Any], ctx: ToolContext) -> str:
        source = await _within_size(download, session.service.download_folder())
        # Only the name for display and the file's new name are redacted: a site could put a key it knows into it.
        name = args.get("save_as") or _safe_file_name(session.redact(clean(download.suggested_filename)))
        target, mark = await asyncio.get_running_loop().run_in_executor(
            None, _keep_file, paths.PathGuard(ctx.config, ctx.workspace), source, name)
        self._saved[ctx.call_id] = {"path": str(target), "sha256": mark, "change": "created"}
        size = source.stat().st_size
        await quietly(download.delete())
        return f"Saved {target} ({size} bytes) from {session.tell_address(download.url)}. It was not opened."


async def _within_size(download: Any, folder: Path | None) -> Path:
    """Wait for a download, and stop it as soon as it is larger than Buddy keeps."""
    known = _file_sizes(folder)
    finished = asyncio.ensure_future(download.path())
    too_large = False
    try:
        while not (await asyncio.wait({finished}, timeout=0.2))[0]:
            sizes = await asyncio.get_running_loop().run_in_executor(None, _file_sizes, folder)
            too_large = any(size > MAX_DOWNLOAD_BYTES for path, size in sizes.items() if known.get(path, 0) <= MAX_DOWNLOAD_BYTES)
            if too_large:
                break
        else:
            path = Path(finished.result())
            too_large = path.stat().st_size > MAX_DOWNLOAD_BYTES
            if not too_large:
                return path
    finally:
        if not finished.done():
            await quietly(download.cancel())
            finished.cancel()
            await asyncio.gather(finished, return_exceptions=True)
    await quietly(download.delete())
    raise BrowserError(f"The file is larger than {MAX_DOWNLOAD_BYTES // 2**20} MB, so it was not kept.")


def _file_sizes(folder: Path | None) -> dict[str, int]:
    """Sizes of the downloads in progress and done. Chromium writes them into a folder that Playwright makes."""
    sizes: dict[str, int] = {}
    for place in folder.glob("playwright-artifacts-*") if folder is not None else ():
        try:
            for entry in os.scandir(place):
                if entry.is_file():
                    sizes[entry.path] = os.stat(entry.path).st_size  # the directory entry lags behind while a file grows
        except OSError:
            continue
    return sizes


def _keep_file(guard: paths.PathGuard, source: Path, name: str) -> tuple[Path, str]:
    """Copy into the workspace under a free name, marked as coming from the internet zone."""
    stem, dot, suffix = name.rpartition(".")
    if not dot or "\\" in suffix or "/" in suffix:
        stem, dot, suffix = name, "", ""
    data = source.read_bytes()
    for number in range(1, 200):
        candidate = name if number == 1 else f"{stem} ({number}){dot}{suffix}"
        target = guard.resolve(candidate)
        if target.exists():
            continue
        guard.write(target, data, paths.content_state(None))
        try:
            with open(f"{target}:Zone.Identifier", "w", encoding="ascii", errors="replace") as mark:
                mark.write("[ZoneTransfer]\nZoneId=3\n")
        except OSError:
            pass  # only NTFS has it
        return target, hashlib.sha256(data).hexdigest()
    raise BrowserError("There are too many files with this name.")
