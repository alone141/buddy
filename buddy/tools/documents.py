"""Tools that read and write documents of Office programs, and PDF."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import documents
from ..document_writers import check_sheets, formula_like, make_docx, make_html, make_xlsx, parse_markdown
from ..documents import DocumentError
from ..paths import ABSENT, PathError, content_state, entry_state
from ..types import Risk, RuleOffer, Tool, ToolContext, ToolResult
from . import MARKS, always, card_line, hidden_warning, parameters, visible
from .files import _folder_offers, guard_for, kept_line, numbered_part, state_line, write_kept

if TYPE_CHECKING:
    from ..config import Config

PICTURES_FOR_A_TASK = 20
PICTURES = 3  # pages in one call; each costs the model about as much as a page of text
KINDS = {".docx": "text", ".pdf": "text", ".xlsx": "sheets"}


def _reported(run: Callable[[dict[str, Any], ToolContext], ToolResult]) -> Callable[[dict[str, Any], ToolContext], ToolResult]:
    def reported(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            return run(args, ctx)
        except (DocumentError, PathError) as exc:
            return ToolResult(str(exc), is_error=True)
    return reported


# --- Reading -----------------------------------------------------------------


def _forbid_read(args: dict[str, Any], ctx: ToolContext) -> str | None:
    return guard_for(ctx).refusal(args["path"])


def _read(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    guard = guard_for(ctx)
    path = guard.resolve(args["path"])
    if "pictures_from_page" in args:
        return _show(guard, path, args["pictures_from_page"], ctx)
    document = documents.read_document(
        guard, ctx.services["processes"], path, config=ctx.config, cancel=ctx.cancel, task_id=ctx.task_id,
        seconds=min(documents.MAX_SECONDS, ctx.deadline - time.monotonic()))
    lines = document.text.rstrip("\n").split("\n")
    notes = "".join(f"\n[{note}]" for note in document.notes)
    if document.without_text:
        notes += ("\n[Pages that are scans can be looked at: call read_document with pictures_from_page, and the number of the first page. "
                  f"You get up to {PICTURES} at a time.]" if ctx.config.api.images else
                  "\n[You cannot look at the pages as pictures: images are turned off in the settings. The user can change that.]")
    about = f"{path} ({document.kind}, {len(lines):,} lines of text){notes}"
    if not document.text.strip():
        return ToolResult(about if document.notes else f"{about}\nThere is no text in this document.")
    return numbered_part(about, lines, args, ctx)


def _read_summary(args: dict[str, Any], ctx: ToolContext) -> str:
    place, first = card_line(ctx, args["path"], 300), args.get("pictures_from_page")
    if not isinstance(first, int):
        return f"Read the document {place}"
    return f"Look at pages {first} to {first + PICTURES - 1} of {place} as pictures"


def _show(guard: Any, path: Path, first: int, ctx: ToolContext) -> ToolResult:
    """Pages of a scan as pictures for the model."""
    if not ctx.config.api.images:
        raise DocumentError("The model cannot get pictures: images are turned off in the settings. The user can change that.")
    reads = {call.id for call in ctx.store.calls(ctx.task_id) if call.tool == "read_document"}
    left = PICTURES_FOR_A_TASK - sum(len(record.images) for key, record in ctx.store.call_records(ctx.task_id).items() if key in reads)
    if left <= 0:
        raise DocumentError(f"This task has already looked at {PICTURES_FOR_A_TASK} pages as pictures, which is the most for one task.")
    total, pages = documents.read_pictures(
        guard, ctx.services["processes"], path, first, min(PICTURES, left), cancel=ctx.cancel, task_id=ctx.task_id,
        seconds=min(documents.MAX_SECONDS, ctx.deadline - time.monotonic()))
    count = f"PDF, {total:,} {'page' if total == 1 else 'pages'}" if total else "PDF"
    lines, pictures = [f"{path} ({count})"], []
    for page in pages:
        if page.problem:
            lines.append(f"Page {page.page}: no picture, because {page.problem}.")
            continue
        pictures.append(page.data)
        turned = f" The page shows it turned to the right by {page.turn} degrees." if page.turn else ""
        lines.append(f"Page {page.page}: picture {len(pictures)}.{turned}{f' The page: {page.note}.' if page.note else ''}")
    if pages and pages[-1].page < total:
        lines.append(f"[More pages follow. Continue with pictures_from_page={pages[-1].page + 1}.]")
    return ToolResult("\n".join(lines), images=pictures, is_error=not pictures)


# --- Writing -----------------------------------------------------------------


def _plan(args: dict[str, Any], ctx: ToolContext) -> tuple[Path, bytes | None, str]:
    """The place, the present content and the ending. Raises when the document cannot be made like this."""
    guard = guard_for(ctx)
    path = guard.resolve(args["path"])
    ending = path.suffix.lower()
    if ending not in KINDS:
        raise DocumentError("The name must end in .docx, .xlsx or .pdf. For other text files, use write_file.")
    text, sheets = args.get("text"), args.get("sheets")
    if (KINDS[ending] == "text") != (text is not None) or (KINDS[ending] == "sheets") != (sheets is not None):
        raise DocumentError(f"A {ending} file needs {KINDS[ending]}, and nothing else.")
    if text is not None:
        if not text.strip():
            raise DocumentError("The text is empty.")
        parse_markdown(text)
        if ending == ".pdf" and "browser" not in ctx.services:
            raise DocumentError("Buddy makes PDF files with its browser, and that is switched off in the settings. "
                                "Write a .docx file instead.")
    else:
        check_sheets(sheets)
    mark = MARKS.search(text if text is not None else json.dumps(sheets, ensure_ascii=False))
    if mark:
        raise DocumentError(f"The text contains {mark[0]}, which stands for a secret that Buddy hides. Leave that part out.")
    return path, guard.read(path, documents.MAX_FILE_BYTES), ending


def _forbid_write(args: dict[str, Any], ctx: ToolContext) -> str | None:
    try:
        _plan(args, ctx)
    except (DocumentError, PathError) as exc:
        return str(exc)
    return None


def _cell_text(cell: Any) -> str:
    """A text stands in quotes on the card, so that it cannot pass for a formula or a number."""
    if isinstance(cell, dict):
        return f"formula ={visible(cell['formula']).strip().removeprefix('=')}"
    return visible(json.dumps(cell, ensure_ascii=False))


def _warnings(args: dict[str, Any]) -> str:
    count = formula_like(args.get("sheets") or [])
    if not count:
        return ""
    return (f"Note: {count} text {'cell starts' if count == 1 else 'cells start'} with =, +, - or @. In this file "
            f"{'it stays' if count == 1 else 'they stay'} text. Saved as CSV and opened again, {'it' if count == 1 else 'they'} can "
            "become formulas.\n")


def _content(args: dict[str, Any]) -> str:
    if args.get("text") is not None:
        return visible(args["text"])
    parts = []
    for sheet in args["sheets"]:
        parts.append(f"--- Sheet {visible(sheet['name'])}")
        parts += [f"{number}: {' | '.join(_cell_text(cell) for cell in row)}" for number, row in enumerate(sheet["rows"], 1)]
    return "\n".join(parts)


def _detail(args: dict[str, Any], ctx: ToolContext) -> str:
    path, old, ending = _plan(args, ctx)
    place = visible(str(path))
    if old is None:
        head = f"Create a new {ending[1:].upper()} document: {place}"
    else:
        head = f"Replace a document: {place}\nAll of its present content ({len(old):,} bytes) goes."
    return (f"{head}\n{state_line(content_state(old))}\n{kept_line(ctx, old)}{hidden_warning(json.dumps(args, ensure_ascii=False))}{_warnings(args)}\n"
            f"Whole content:\n{_content(args)}")


def _write(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    path, old, ending = _plan(args, ctx)
    if ending == ".docx":
        new = make_docx(args["text"])
    elif ending == ".xlsx":
        new = make_xlsx(args["sheets"])
    else:
        new = _print(make_html(args["text"], path.stem), ctx)
    if new == old:
        return ToolResult(f"{path} already has exactly this content. Nothing was written.")
    entry = write_kept(ctx, path, old, new)
    verb = "Created" if old is None else "Replaced"
    return ToolResult(f"{verb} {path} ({len(new):,} bytes).", data={"files": [entry]})


def _print(page: str, ctx: ToolContext) -> bytes:
    from .browser_parts.errors import BrowserError

    try:
        data = ctx.services["browser"].print_pdf(page, timeout=max(1.0, min(60.0, ctx.deadline - time.monotonic())),
                                                 cancel=ctx.cancel)
    except BrowserError as exc:
        raise DocumentError(f"The PDF could not be made: {exc}") from None
    if not data.startswith(b"%PDF-"):
        raise DocumentError("The browser did not return a PDF. Nothing was written.")
    return data


def _summary(args: dict[str, Any], ctx: ToolContext) -> str:
    path = guard_for(ctx).resolve(args["path"])
    return f"{'Create' if entry_state(path) == ABSENT else 'Replace'} the document {card_line(ctx, str(path), 400)}"


def _offers(args: dict[str, Any], ctx: ToolContext) -> list[RuleOffer]:
    guard = guard_for(ctx)
    return _folder_offers("write_document", "creating and overwriting documents", guard, guard.resolve(args["path"]).parent)


def tools(config: Config) -> list[Tool]:
    path = {"type": "string", "description": "A full path, or a path relative to the workspace."}
    cell = {"anyOf": [{"type": ["string", "number", "boolean", "null"]},
                      {"type": "object", "required": ["formula"], "additionalProperties": False,
                       "properties": {"formula": {"type": "string", "description": "For example SUM(B2:B9)."}}}]}
    sheet = {"type": "object", "required": ["name", "rows"], "additionalProperties": False, "properties": {
        "name": {"type": "string", "minLength": 1, "maxLength": 31},
        "rows": {"type": "array", "items": {"type": "array", "items": cell}}}}
    return [
        Tool("read_document", "Read a PDF, DOCX, XLSX, PPTX, RTF, CSV or EML file as text, with marks for pages, sheets and "
             "slides. Lines come with their number and a tab. Long documents come in parts: use start_line and end_line. "
             "Macros never run, and nothing outside the document is opened. Lines with --- and [hidden: ...] are Buddy's own "
             "marks. Where the document's text looks like one, a backslash stands before it. For a scanned PDF, "
             "pictures_from_page shows pages as pictures instead.",
             parameters(("path",), path=path, start_line={"type": "integer", "minimum": 1},
                        end_line={"type": "integer", "minimum": 1}, pictures_from_page={
                            "type": "integer", "minimum": 1, "description": f"Number of a page. Gives up to {PICTURES} pages from there on."}),
             _reported(_read), always(Risk.READ), _read_summary,
             forbid=_forbid_read),
        Tool("write_document", "Create or replace a DOCX, PDF or XLSX file. For DOCX and PDF give text: Markdown with "
             "headings, paragraphs, lists, tables, code blocks, **bold**, *italic* and `code`. For XLSX give sheets. A text "
             "cell always stays text, also when it starts with =. Give a formula as {\"formula\": \"SUM(B2:B9)\"}. The first row "
             "is bold.",
             parameters(("path",), path=path, text={"type": "string"},
                        sheets={"type": "array", "minItems": 1, "maxItems": 100, "items": sheet}),
             _reported(_write), always(Risk.WRITE), _summary, detail=_detail, offers=_offers, forbid=_forbid_write),
    ]
