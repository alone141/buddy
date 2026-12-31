"""HTML that Buddy made itself, printed as a PDF by a hidden browser."""

from __future__ import annotations

from typing import Any

from .engine import quietly, Session
from .errors import BrowserError

MAX_HTML_CHARS = 10 * 2**20
_FOOTER = ("<div style='width:100%;font:9px sans-serif;text-align:center;color:#555'><span class='pageNumber'></span> / "
           "<span class='totalPages'></span></div>")


async def pdf_of(session: Session, html: str, seconds: float) -> bytes:
    """A4 with page numbers. The page has no script, no network, no cookies and no address, and it is gone afterwards."""
    browser = await session.service.browser()
    context: Any = await browser.new_context(java_script_enabled=False, offline=True, accept_downloads=False, service_workers="block")
    try:
        page = await context.new_page()
        await page.set_content(html, wait_until="load", timeout=seconds * 1000)
        page.set_default_timeout(seconds * 1000)
        return await page.pdf(format="A4", print_background=True, margin=dict.fromkeys(("top", "bottom", "left", "right"), "2cm"),
                              display_header_footer=True, header_template="<span></span>", footer_template=_FOOTER)
    except Exception as error:
        raise BrowserError("The document could not be printed." if "Printing failed" in str(error) or "Timeout" not in str(error)
                           else f"Printing took more than {seconds:.0f} seconds.") from None
    finally:
        await quietly(context.close())
