"""One rule for a log that cannot be written: no new action without a log line, and no harm to finished work."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .audit import AuditLog
    from .store import Store


class LogFailure(OSError):
    """The audit log could not be written, so what should have followed was not done."""


class Record:
    """The audit log, plus the knowledge of whether it works.

    ``write`` comes before a side effect and raises, so that nothing unlogged happens. ``note`` comes after
    the work is done and saved. It never raises, but the page shows the problem.
    """

    def __init__(self, audit: "AuditLog", store: "Store") -> None:
        self._audit = audit
        self._store = store
        self.problem: str | None = None

    @classmethod
    def of(cls, audit: Any, store: "Store") -> "Record":
        return audit if isinstance(audit, cls) else cls(audit, store)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._audit, name)

    def write(self, kind: str, task_id: str | None, **fields: Any) -> None:
        try:
            self._audit.write(kind, task_id, **fields)
        except Exception as error:
            self._remember(f"{type(error).__name__}: {error}")
            raise LogFailure(f"Buddy could not write its audit log, so it did not go on. {error}") from error
        self.problem = None

    @contextmanager
    def together(self) -> Iterator["Callable[..., None]"]:
        """For a change whose log line belongs into its transaction: gives a ``write`` that never touches the store.

        If that fails, the transaction inside is undone by the exception, and only then is the problem noted.
        """
        failed: list[Exception] = []

        def write(kind: str, task_id: str | None, **fields: Any) -> None:
            try:
                self._audit.write(kind, task_id, **fields)
            except Exception as error:
                failed.append(error)
                raise LogFailure(f"Buddy could not write its audit log, so it did not go on. {error}") from error
            self.problem = None

        try:
            yield write
        finally:
            if failed:
                self._remember(f"{type(failed[0]).__name__}: {failed[0]}")

    def note(self, kind: str, task_id: str | None, **fields: Any) -> bool:
        try:
            self.write(kind, task_id, **fields)
        except LogFailure:
            return False
        return True

    def _remember(self, problem: str) -> None:
        new, self.problem = problem != self.problem, problem
        if new:
            try:
                self._store.add_event(None, "system", {"action": "log_failed", "error": problem})
            except Exception:
                pass  # the same full disk, most likely; the page still gets it from Runner.status
