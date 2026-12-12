"""Carry a button's cancellation through synchronous calls without changing their signatures."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from threading import Event
from typing import TYPE_CHECKING

from one_dragon.base.controller.macos_vhid import observe_mouse_input

if TYPE_CHECKING:
    from collections.abc import Iterator


class _Cancelled(Exception):
    """Abort before the caller records an input that was never sent."""


class ButtonDispatch:
    def __init__(self, cancelled: Event | None = None) -> None:
        self.cancelled: Event = cancelled if cancelled is not None else Event()
        self.release_error: Exception | None = None

    @contextmanager
    def bind(self, *, cleanup: bool = False) -> Iterator[None]:
        # The child owns the touch, but its enclosing guard can also cancel it.
        parents, _ = _current.get()
        token = _current.set(((*parents, self), cleanup))
        try:
            with observe_mouse_input(check_dispatch):
                yield
        except _Cancelled:
            pass
        finally:
            _current.reset(token)


_current: ContextVar[tuple[tuple[ButtonDispatch, ...], bool]] = ContextVar(
    'button_dispatch', default=((), False)
)


def check_dispatch() -> ButtonDispatch | None:
    """Check again at the last input boundary, after any preparation or lock wait."""
    stack, cleanup = _current.get()
    if not cleanup and any(dispatch.cancelled.is_set() for dispatch in stack):
        raise _Cancelled
    return stack[-1] if stack else None


def check_release(held_by: ButtonDispatch | None) -> None:
    """Only the press that acquired this touch can clean it up on cancellation."""
    stack, cleanup = _current.get()
    if cleanup and stack[-1] is not held_by:
        # A timed or split release can fail before its worker publishes the
        # exception. Preemption must see that failure under the same touch lock.
        if stack[-1].release_error is not None:
            raise stack[-1].release_error
        raise _Cancelled
