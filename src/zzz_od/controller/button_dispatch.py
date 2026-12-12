"""Carry a button's cancellation through synchronous calls without changing their signatures."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from threading import Event
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator


class _Cancelled(Exception):
    """Abort before the caller records an input that was never sent."""


class ButtonDispatch:
    def __init__(self) -> None:
        self.cancelled: Event = Event()

    @contextmanager
    def bind(self, *, cleanup: bool = False) -> Iterator[None]:
        token = _current.set((self, cleanup))
        try:
            yield
        except _Cancelled:
            pass
        finally:
            _current.reset(token)


_current: ContextVar[tuple[ButtonDispatch | None, bool]] = ContextVar(
    'button_dispatch', default=(None, False)
)


def check_dispatch() -> ButtonDispatch | None:
    """Check again at the last input boundary, after any preparation or lock wait."""
    dispatch, cleanup = _current.get()
    if dispatch is not None and not cleanup and dispatch.cancelled.is_set():
        raise _Cancelled
    return dispatch


def check_release(held_by: ButtonDispatch | None) -> None:
    """Only the press that acquired this touch can clean it up on cancellation."""
    dispatch, cleanup = _current.get()
    if cleanup and dispatch is not held_by:
        raise _Cancelled
