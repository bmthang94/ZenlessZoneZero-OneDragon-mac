"""Carry a button's cancellation through synchronous calls without changing their signatures."""

from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar
from itertools import count
from threading import Event
from typing import TYPE_CHECKING

from one_dragon.base.controller.macos_vhid import observe_mouse_input
from one_dragon.base.operation.run_input_admission import bind_run_action
from one_dragon.utils.log_utils import log

if TYPE_CHECKING:
    from collections.abc import Iterator

    from one_dragon.base.controller.macos_vhid import MacVirtualHIDMouse
    from one_dragon.base.operation.run_input_admission import RunInputHold


class _Cancelled(Exception):
    """Abort before the caller records an input that was never sent."""


_input_ids = count(1)


def playcover_trace_enabled() -> bool:
    return os.environ.get('OD_PLAYCOVER_TRACE') == '1'


def trace_playcover(event: str, **fields: object) -> None:
    details = ' '.join(f'{name}={value!r}' for name, value in fields.items())
    log.info('PlayCover trace %s %s', event, details)


class ButtonDispatch:
    def __init__(self, cancelled: Event | None = None) -> None:
        self.cancelled: Event = cancelled if cancelled is not None else Event()
        self.release_error: Exception | None = None
        self.trace_id: int | None = None
        self.managed_hold: tuple[str, MacVirtualHIDMouse, RunInputHold] | None = None
        self.managed_pending: tuple[str, MacVirtualHIDMouse, str] | None = None

    def trace_request(self, action: str, hold_seconds: float | None, mode: str) -> None:
        self.trace_id = next(_input_ids)
        trace_playcover(
            'input_request', input_id=self.trace_id, action=action,
            mode=mode, hold_seconds=hold_seconds,
        )

    @contextmanager
    def bind(self, *, cleanup: bool = False) -> Iterator[None]:
        # The child owns the touch, but its enclosing guard can also cancel it.
        parents, _ = _current.get()
        token = _current.set(((*parents, self), cleanup))
        try:
            with bind_run_action(self), observe_mouse_input(check_dispatch):
                yield
        except _Cancelled:
            if self.trace_id is not None and not cleanup:
                trace_playcover('input_cancelled', input_id=self.trace_id, phase='dispatch')
        except Exception as exc:
            if self.trace_id is not None and not cleanup:
                trace_playcover('input_error', input_id=self.trace_id, error=type(exc).__name__)
            raise
        finally:
            _current.reset(token)


_current: ContextVar[tuple[tuple[ButtonDispatch, ...], bool]] = ContextVar(
    'button_dispatch', default=((), False)
)


def current_input_trace_id() -> int | None:
    stack, _ = _current.get()
    return stack[-1].trace_id if stack else None


def is_cleanup_dispatch() -> bool:
    stack, cleanup = _current.get()
    return bool(stack) and cleanup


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
