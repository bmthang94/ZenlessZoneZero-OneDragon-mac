"""Bounded reader for an opt-in managed input channel."""

from __future__ import annotations

import os
import select
import time
from collections.abc import Callable
from dataclasses import dataclass
from socket import socket


@dataclass(frozen=True)
class WatchResult:
    reason: str
    started: bool
    received: int
    closed_at: float


def watch_channel(channel: socket, *, t0: float, arm_time: float, startup: float = 8,
                  duration: float = 165, ceiling: float = 705, byte_limit: int = 1048576,
                  control_fd: int | None = None, commit_check: Callable[[], bytes | None] | None = None,
                  on_close: Callable[[float, str], None] | None = None) -> WatchResult:
    """Read bounded input until expiry or failure, then close before returning."""
    if (channel.getblocking() or not 0 < startup <= 8 or not 0 < duration <= 165
            or not 0 < ceiling <= 705 or byte_limit <= 0 or arm_time < t0):
        channel.close()
        raise ValueError('Invalid managed watch bounds')
    start_deadline = min(arm_time + startup, t0 + ceiling)
    deadline = start_deadline
    started = False
    admitted = False
    total = 0
    reason = 'observer_lost'
    try:
        while True:
            now = time.monotonic()
            if now >= deadline:
                reason = 'deadline' if started else 'start_timeout'
                break
            sources = [channel] if control_fd is None else [channel, control_fd]
            readable, _, _ = select.select(sources, [], [], deadline - now)
            if time.monotonic() >= deadline:
                reason = 'deadline' if started else 'start_timeout'
                break
            if not readable:
                continue
            if control_fd is not None and control_fd in readable:
                data = os.read(control_fd, 64)
                reason = 'cancelled' if data else 'observer_lost'
                break
            try:
                data = channel.recv(min(4096, byte_limit - total + 1))
            except BlockingIOError:
                continue
            if not data:
                break
            total += len(data)
            if total > byte_limit:
                reason = 'byte_limit'
                break
            if not admitted:
                if data[:1] != b'S':
                    reason = 'invalid_protocol'
                    break
                admitted = True
                data = data[1:]
            if not started and data:
                acknowledgment = commit_check() if commit_check is not None else None
                if data[:1] != b'C' or not acknowledgment:
                    reason = 'invalid_commit'
                    break
                if any(byte != ord('I') for byte in data[1:]):
                    reason = 'invalid_protocol'
                    break
                if time.monotonic() >= start_deadline:
                    reason = 'start_timeout'
                    break
                if channel.send(acknowledgment) != len(acknowledgment):
                    reason = 'channel_error'
                    break
                started = True
                deadline = min(arm_time + duration, t0 + ceiling)
                data = data[1:]
            if any(byte != ord('I') for byte in data):
                reason = 'invalid_protocol'
                break
    except (OSError, ValueError):
        reason = 'channel_error'
    finally:
        closed_at = time.monotonic()
        channel.close()
        if on_close is not None:
            on_close(closed_at, reason)
    return WatchResult(reason, started, total, closed_at)
