"""Observe one managed input channel without depending on battle workers."""

from __future__ import annotations

import select
import socket as socket_module
import time
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import suppress
from socket import socket
from threading import Thread


class RunInputMonitor:
    """Run the captured owner's Stop transition when its channel closes."""

    def __init__(self, channel: socket, on_close: Callable[[], None]) -> None:
        self.channel = channel
        self.on_close = on_close
        self.ready: Future[bool] = Future()
        self.done: Future[bool] = Future()
        self.commit_ack: Future[bool] = Future()
        self._expected_ack: tuple[bytes, int] | None = None
        self._wake_read, self._wake_write = socket_module.socketpair()
        self._thread = Thread(target=self._run, name='managed-input-monitor', daemon=True)

    def start(self) -> None:
        if self._thread.ident is not None:
            raise RuntimeError('Managed input monitor has already started')
        try:
            self._thread.start()
        except BaseException as exc:
            with suppress(BaseException):
                self.on_close()
            self.ready.set_exception(exc)
            self.done.set_exception(exc)
            self._wake_read.close()
            self._wake_write.close()
            raise

    def stop(self) -> None:
        with suppress(OSError):
            self._wake_write.send(b'X')

    def expect_commit_ack(self, acknowledgment: bytes, cutoff_ns: int) -> None:
        if self._expected_ack is not None or not acknowledgment or len(acknowledgment) > 128:
            raise RuntimeError('Commit acknowledgment is already bound or invalid')
        self._expected_ack = acknowledgment, cutoff_ns

    def _run(self) -> None:
        failure: BaseException | None = None
        requested = False
        received = bytearray()
        try:
            self.ready.set_result(True)
            while True:
                readable, _, _ = select.select([self.channel, self._wake_read], [], [])
                if self._wake_read in readable:
                    requested = True
                    break
                try:
                    data = self.channel.recv(129)
                except BlockingIOError:
                    continue
                if data:
                    expected = self._expected_ack
                    if expected is None or self.commit_ack.done():
                        raise RuntimeError('Unexpected managed input channel data')
                    received.extend(data)
                    if not expected[0].startswith(received) or time.monotonic_ns() >= expected[1]:
                        raise RuntimeError('Commit acknowledgment identity or deadline failed')
                    if len(received) == len(expected[0]):
                        self.commit_ack.set_result(True)
                    continue
                break
        except BaseException as exc:
            failure = exc
        if not self.commit_ack.done():
            self.commit_ack.set_result(False)
        try:
            if not requested:
                self.on_close()
        except BaseException as exc:
            if failure is None:
                failure = exc
        self._wake_read.close()
        self._wake_write.close()
        if failure is None:
            self.done.set_result(True)
        else:
            self.done.set_exception(failure)
