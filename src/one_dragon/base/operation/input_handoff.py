"""Serialize an opt-in local input session with application execution."""

from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from threading import Condition, RLock, get_ident


class InputHandoff:
    def __init__(self) -> None:
        self._condition: Condition = Condition()
        self.transition_lock: RLock = RLock()
        self._closing: bool = False
        self._run_owner: int | None = None
        self._inputs: int = 0
        self._workers: int = 0
        self._ending: bool = False
        self._preflight: str = 'new'
        self._fault: str | None = None

    @contextmanager
    def input(self, *, preflight: bool = False) -> Iterator[None]:
        with self._condition:
            if self._closing or self._run_owner is not None or self._inputs:
                raise RuntimeError('Input is unavailable during another operation or shutdown')
            if self._fault is not None:
                raise RuntimeError(f'Input session failed: {self._fault}')
            if preflight:
                if self._preflight != 'new':
                    raise RuntimeError('Input preflight has already been attempted')
                self._preflight = 'pending'
            elif self._preflight != 'ready':
                raise RuntimeError('Input preflight is required')
            self._inputs += 1
        try:
            yield
        except BaseException:
            with self._condition:
                if preflight:
                    self._preflight = 'failed'
                else:
                    self._fault = 'An admitted input failed or was cancelled'
            raise
        else:
            if preflight:
                with self._condition:
                    self._preflight = 'ready'
        finally:
            with self._condition:
                self._inputs -= 1
                self._condition.notify_all()

    @contextmanager
    def application(self) -> Iterator[None]:
        owner = get_ident()
        with self._condition:
            if self._closing or self._run_owner is not None or self._preflight != 'ready' or self._fault:
                raise RuntimeError('Application input is unavailable')
            self._run_owner = owner
            try:
                while self._inputs and not self._closing:
                    self._condition.wait()
                if self._closing:
                    raise RuntimeError('Input session is closing')
                if self._fault is not None:
                    raise RuntimeError(f'Input session failed: {self._fault}')
            except BaseException:
                self._run_owner = None
                self._condition.notify_all()
                raise
        try:
            yield
        finally:
            with self._condition:
                self._ending = True
                while self._workers:
                    self._condition.wait()
                self._run_owner = None
                self._ending = False
                self._condition.notify_all()

    def submit_worker(
        self, executor: ThreadPoolExecutor, function: Callable[[], object], *, allow_closing: bool = False,
        allow_ending: bool = False,
    ) -> Future:
        with self._condition:
            if ((self._closing and not allow_closing) or (self._ending and not allow_ending)
                    or self._run_owner is None):
                raise RuntimeError('Application input is no longer admitted')
            self._workers += 1
        try:
            future = executor.submit(function)
        except BaseException:
            with self._condition:
                self._workers -= 1
                self._condition.notify_all()
            raise

        def finished(_future: Future) -> None:
            with self._condition:
                if _future.cancelled():
                    self._fault = 'A tracked input worker was cancelled'
                elif _future.exception() is not None:
                    self._fault = f'A tracked input worker failed: {_future.exception()}'
                self._workers -= 1
                self._condition.notify_all()

        future.add_done_callback(finished)
        return future

    def fail(self, message: str) -> None:
        with self._condition:
            self._fault = message
            self._condition.notify_all()

    def owns_application(self) -> bool:
        with self._condition:
            return self._run_owner == get_ident() and not self._closing

    def status(self) -> dict[str, object]:
        with self._condition:
            return {
                'preflight': self._preflight,
                'application_active': self._run_owner is not None,
                'input_active': self._inputs != 0,
                'workers': self._workers,
                'closing': self._closing,
                'error': self._fault,
            }

    def begin_close(self) -> None:
        with self._condition:
            self._closing = True
            self._condition.notify_all()

    def close(self, stop: Callable[[], object]) -> None:
        self.begin_close()
        while True:
            stop()
            with self._condition:
                if not self._inputs and self._run_owner is None:
                    return
                self._condition.wait(timeout=0.1)
