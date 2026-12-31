"""Preparing text from a page: for the model, for the log and for the approval card."""

from __future__ import annotations

import re

from ...types import ToolContext
from .. import _hide, _mark


INVISIBLE = re.compile(r"[\u00ad\u034f\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufe00-\ufe0f\ufeff\ufff9-\ufffb]")


def clean(text: object) -> str:
    """One line of visible text. Nothing in it can start a new line or reorder what stands around it."""
    text = INVISIBLE.sub("", str(text))
    return re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", " ", text)).strip()


def shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def plain(text: object, limit: int = 300) -> str:
    """For text that was redacted before, or that comes from Buddy or the settings."""
    return shorten(clean(text), limit)


_TOKEN_IN_ADDRESS = re.compile(
    r"(?i)([?&#;](?:[\w.\-]*(?:token|secret|signature|password|passwd|session_?id|api_?key|apikey)|sid|sig|jwt|ticket|auth|authorization"
    r"|saml(?:request|response)|phpsessid|jsessionid)=)[^&#;\s]+")
_SIGN_IN_ANSWER = re.compile(r"(?i)([?&#]code=)[^&#\s]+(?=.*[?&#]state=)|(?<=[?&#])(state=[^&#\s]*.*&code=)[^&#\s]+")


def shown_url(url: str) -> str:
    """An address for the model and the log, without the values that sign someone in."""
    url = _TOKEN_IN_ADDRESS.sub(r"\1(hidden)", clean(url))
    url = _SIGN_IN_ANSWER.sub(lambda found: (found[1] or found[2]) + "(hidden)", url)
    return re.sub(r"\beyJ[\w\-]{8,}\.[\w\-]+\.[\w\-]*", "(hidden)", url)


def for_card(ctx: ToolContext, text: object, limit: int = 0) -> str:
    """Page text for the approval card. The user must see what is really there, so only a saved secret is hidden,
    behind the mark that belongs to this one call and that no page can know. A cut says how much is missing."""
    text, mark = _hide(ctx, clean(text)), _mark(ctx)
    if not limit or len(text) <= limit:
        return text
    at = text.find(mark, max(0, limit - len(mark) + 1))
    limit = at + len(mark) if 0 <= at < limit else limit
    return f"{text[:limit]}… ({len(text) - limit} more characters)" if len(text) > limit else text
