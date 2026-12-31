"""The errors that the browser tools raise. Their messages are for the model."""

from __future__ import annotations


class BrowserError(Exception):
    """Something the model can act on. The message is shown to it."""


class Sent(BrowserError):
    """A problem after the action was sent. The message already says so."""
