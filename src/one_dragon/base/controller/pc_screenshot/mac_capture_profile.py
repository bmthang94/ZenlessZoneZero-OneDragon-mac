"""Opt-in elapsed times for one synchronous macOS screenshot request."""

import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter_ns

_Profile = dict[str, list[float]]
_current: ContextVar[tuple[int, _Profile] | None] = ContextVar('mac_capture_profile', default=None)


@contextmanager
def frame() -> Iterator[None]:
    if sys.platform != 'darwin' or os.environ.get('OD_PLAYCOVER_TRACE') != '1':
        yield
        return

    token = _current.set((perf_counter_ns(), {}))
    try:
        yield
    finally:
        _current.reset(token)


@contextmanager
def measure(stage: str) -> Iterator[None]:
    """Keep repeated calls in request order, without retaining API results."""
    profile = _current.get()
    if profile is None:
        yield
        return

    start = perf_counter_ns()
    yield
    elapsed = perf_counter_ns() - start
    profile[1].setdefault(stage, []).append(round(elapsed / 1_000_000, 3))


def before_native() -> None:
    profile = _current.get()
    if profile is not None:
        profile[1]['pre_capture'] = [round((perf_counter_ns() - profile[0]) / 1_000_000, 3)]


def attach(details: dict[str, object]) -> None:
    profile = _current.get()
    if profile is not None:
        # The controller may resize this frame before the consumer takes its trace.
        details['capture_profile_ms'] = profile[1]
