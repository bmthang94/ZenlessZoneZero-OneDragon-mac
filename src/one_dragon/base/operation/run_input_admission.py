"""Account for input admitted by one run without waiting for its workers."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from threading import Lock
from typing import Any
from weakref import WeakKeyDictionary


@dataclass(frozen=True, eq=False)
class RunInputToken:
    generation: int


class RunInputConfiguration:
    def __init__(self, owner: RunInputAdmission) -> None:
        self._owner: RunInputAdmission = owner

    def release(self) -> None:
        self._owner._release_configuration(self)


class RunInputCleanup:
    def __init__(self, owner: RunInputAdmission, token: RunInputToken) -> None:
        self._owner: RunInputAdmission = owner
        self._token: RunInputToken = token

    def finish(self, *, failed: bool = False) -> None:
        self._owner._finish_cleanup(self, failed=failed)

    def reserve_release(self, device: object, resource: str) -> RunInputRelease | None:
        return self._owner._reserve_cleanup_release(self, device, resource)


class RunInputHold:
    def __init__(self, owner: RunInputAdmission, token: RunInputToken,
                 device: object, resource: str, action: object | None) -> None:
        self._owner: RunInputAdmission = owner
        self._token: RunInputToken = token
        self._device: object = device
        self._resource: str = resource
        self._action: object | None = action
        self._state: str = 'pressing'


class RunInputRelease:
    def __init__(self, owner: RunInputAdmission, hold: RunInputHold) -> None:
        self._owner: RunInputAdmission = owner
        self._hold: RunInputHold = hold
        self._finished: bool = False

    def finish(self, *, confirmed: bool, outcome: str = 'unknown') -> None:
        self._owner._finish_release(self, confirmed=confirmed, outcome=outcome)


class RunInputLease:
    def __init__(self, owner: RunInputAdmission, token: RunInputToken, *, lifetime: bool = False) -> None:
        self._owner: RunInputAdmission = owner
        self._token: RunInputToken = token
        self._bound: bool = False
        self._released: bool = False
        self._lifetime: bool = lifetime
        self._false_is_failure: bool = True

    def until_done(self, future: Future[Any], *, false_is_failure: bool = True) -> None:
        with self._owner._lock:
            if self._released or self._bound:
                raise RuntimeError('Input lease is already bound or released')
            self._bound = True
            self._false_is_failure = false_is_failure
        future.add_done_callback(self._finished)

    def _finished(self, future: Future[Any]) -> None:
        failed = future.cancelled()
        if not failed:
            try:
                result = future.result()
                failed = self._false_is_failure and result is False
            except BaseException:
                failed = True
        self._owner._release(self, failed=failed, terminal=True)

    def release(self, *, failed: bool = False) -> None:
        self._owner._release(self, failed=failed, terminal=False)


class RunInputAdmission:
    """Close admission atomically and retain leases until their real completion.

    A lease reserves work; it does not timestamp a physical device write. Work
    admitted before close can still write later and must finish before restart.
    """

    def __init__(self) -> None:
        self._lock: Lock = Lock()
        self._generation: int = 0
        self._current: RunInputToken | None = None
        self._reserved: RunInputToken | None = None
        self._retiring: RunInputToken | None = None
        self._publishing: tuple[object, RunInputToken] | None = None
        self._configuration: RunInputConfiguration | None = None
        self._closed: bool = False
        self._paused: bool = False
        self._cleanup_done: bool = False
        self._cleanup_owner: RunInputCleanup | None = None
        self._pending: int = 0
        self._lifetime_pending: int = 0
        self._device_uncertain: bool = False
        self._devices: dict[int, object] = {}
        self._holds: dict[tuple[int, str], RunInputHold] = {}
        self._failures: WeakKeyDictionary[RunInputToken, bool] = WeakKeyDictionary()
        self._native_outcomes: WeakKeyDictionary[RunInputToken, set[str]] = WeakKeyDictionary()
        self._idle_waiters: list[tuple[RunInputToken, Future[bool], Callable[[Callable[[], None]], None], bool]] = []

    def can_start(self) -> bool:
        with self._lock:
            return not self._device_uncertain and self._configuration is None and self._reserved is None and self._retiring is None and self._publishing is None and (
                self._current is None or (self._closed and self._cleanup_done and not self._pending and not self._holds and not self._devices)
            )

    def reserve_configuration(self) -> RunInputConfiguration | None:
        with self._lock:
            if self._device_uncertain or self._configuration is not None or self._reserved is not None or self._retiring is not None or self._publishing is not None or (self._current is not None and (
                not self._closed or not self._cleanup_done or self._pending or self._holds or self._devices
            )):
                return None
            self._configuration = RunInputConfiguration(self)
            return self._configuration

    def _release_configuration(self, configuration: RunInputConfiguration) -> None:
        with self._lock:
            if self._configuration is configuration:
                self._configuration = None

    def start(self) -> RunInputToken | None:
        with self._lock:
            if self._device_uncertain or self._configuration is not None or self._reserved is not None or self._retiring is not None or self._publishing is not None or (self._current is not None and (
                not self._closed or not self._cleanup_done or self._pending or self._holds or self._devices
            )):
                return None
            self._generation += 1
            self._current = RunInputToken(self._generation)
            self._closed = False
            self._paused = False
            self._cleanup_done = False
            self._cleanup_owner = None
            self._devices.clear()
            self._failures[self._current] = False
            self._native_outcomes[self._current] = set()
            return self._current

    def reserve_launch(self) -> RunInputToken | None:
        with self._lock:
            if self._device_uncertain or self._configuration is not None or self._reserved is not None or self._retiring is not None or self._publishing is not None or (self._current is not None and (
                not self._closed or not self._cleanup_done or self._pending or self._holds or self._devices
            )):
                return None
            self._generation += 1
            self._reserved = RunInputToken(self._generation)
            return self._reserved

    def open_launch(self, token: RunInputToken) -> bool:
        with self._lock:
            if self._reserved is not token:
                return False
            self._reserved = None
            self._current = token
            self._closed = False
            self._paused = False
            self._cleanup_done = False
            self._cleanup_owner = None
            self._failures[token] = False
            self._native_outcomes[token] = set()
            return True

    def abort_launch(self, token: RunInputToken) -> bool:
        with self._lock:
            if self._reserved is not token or self._devices:
                return False
            self._reserved = None
            return True

    def acquire(self, token: RunInputToken) -> RunInputLease | None:
        with self._lock:
            if token is not self._current or self._closed or self._paused:
                return None
            self._pending += 1
            return RunInputLease(self, token)

    def acquire_lifetime(self, token: RunInputToken) -> RunInputLease | None:
        with self._lock:
            if token is not self._current or self._closed:
                return None
            self._pending += 1
            self._lifetime_pending += 1
            return RunInputLease(self, token, lifetime=True)

    def is_open(self, token: RunInputToken) -> bool:
        with self._lock:
            return self._current is token and not self._closed

    def pause(self, token: RunInputToken) -> bool:
        with self._lock:
            if token is not self._current or self._closed:
                return False
            self._paused = True
            return True

    def resume(self, token: RunInputToken) -> bool:
        with self._lock:
            if token is not self._current or self._closed:
                return False
            self._paused = False
            return True

    def is_paused(self, token: RunInputToken) -> bool:
        with self._lock:
            return token is self._current and not self._closed and self._paused

    def retain_cleanup(self, token: RunInputToken) -> RunInputLease | None:
        """Keep the current run reserved until its owning context cleanup returns."""
        with self._lock:
            if token is not self._current:
                return None
            self._pending += 1
            return RunInputLease(self, token)

    def close(self, token: RunInputToken, *, reserve_retirement: bool = False) -> RunInputCleanup | None:
        with self._lock:
            if token is not self._current or self._closed:
                return None
            self._closed = True
            if reserve_retirement:
                self._retiring = token
            self._cleanup_owner = RunInputCleanup(self, token)
            cleanup = self._cleanup_owner
            ready = self._take_idle_waiters_locked()
        self._finish_idle_waiters(ready)
        return cleanup

    def wait_preemption_idle(
        self, token: RunInputToken, schedule: Callable[[Callable[[], None]], None],
    ) -> Future[bool]:
        future: Future[bool] = Future()
        with self._lock:
            self._idle_waiters.append((token, future, schedule, False))
            ready = self._take_idle_waiters_locked()
        self._finish_idle_waiters(ready)
        return future

    def wait_closed_idle(
        self, token: RunInputToken, schedule: Callable[[Callable[[], None]], None],
    ) -> Future[bool]:
        future: Future[bool] = Future()
        with self._lock:
            self._idle_waiters.append((token, future, schedule, True))
            ready = self._take_idle_waiters_locked()
        self._finish_idle_waiters(ready)
        return future

    def _take_idle_waiters_locked(self) -> list[tuple[Future[bool], bool, Callable[[Callable[[], None]], None]]]:
        ready: list[tuple[Future[bool], bool, Callable[[Callable[[], None]], None]]] = []
        pending: list[tuple[RunInputToken, Future[bool], Callable[[Callable[[], None]], None], bool]] = []
        for token, future, schedule, closed_idle in self._idle_waiters:
            if token is not self._current:
                ready.append((future, False, schedule))
            elif closed_idle and self._closed and self._cleanup_done and not self._pending and not self._holds:
                ready.append((future, not self._device_uncertain and not self._failures.get(token, True), schedule))
            elif not closed_idle and self._closed:
                ready.append((future, False, schedule))
            elif not closed_idle and self._pending == self._lifetime_pending and not self._holds:
                ready.append((future, True, schedule))
            else:
                pending.append((token, future, schedule, closed_idle))
        self._idle_waiters = pending
        return ready

    def _finish_idle_waiters(
        self, ready: list[tuple[Future[bool], bool, Callable[[Callable[[], None]], None]]],
    ) -> None:
        for future, result, schedule in ready:
            def finish(future: Future[bool] = future, result: bool = result) -> None:
                if not future.done():
                    future.set_result(result)

            try:
                schedule(finish)
            except Exception:
                with self._lock:
                    if self._current is not None:
                        self._failures[self._current] = True

    def _finish_cleanup(self, cleanup: RunInputCleanup, *, failed: bool) -> None:
        with self._lock:
            if cleanup is not self._cleanup_owner or self._cleanup_done:
                return
            self._cleanup_done = True
            token = cleanup._token
            self._failures[token] = self._failures.get(token, False) or failed
            ready = self._take_idle_waiters_locked()
        self._finish_idle_waiters(ready)

    def enroll_device(self, token: RunInputToken, device: object) -> bool:
        with self._lock:
            if token is not self._reserved and (token is not self._current or self._closed):
                return False
            self._devices[id(device)] = device
            return True

    def cancel_device(self, token: RunInputToken, device: object) -> bool:
        with self._lock:
            if self._reserved is not token or self._devices.get(id(device)) is not device:
                return False
            self._devices.pop(id(device))
            return True

    def retire_device(self, token: RunInputToken, device: object) -> bool:
        with self._lock:
            if (token is not self._current or not self._closed or not self._cleanup_done
                    or self._pending or self._holds or self._device_uncertain
                    or self._failures.get(token, True) or self._devices.get(id(device)) is not device):
                return False
            self._devices.pop(id(device))
            return True

    def can_retire_device(self, token: RunInputToken, device: object) -> bool:
        with self._lock:
            return (token is self._current and self._closed and self._cleanup_done
                    and not self._pending and not self._holds and not self._device_uncertain
                    and not self._failures.get(token, True) and self._devices.get(id(device)) is device)

    def can_retire_registration(self, token: RunInputToken) -> bool:
        with self._lock:
            return (token is self._current and self._closed and self._cleanup_done
                    and not self._pending and not self._holds and not self._devices
                    and not self._device_uncertain and not self._failures.get(token, True))

    def can_retire_run(self, token: RunInputToken) -> bool:
        with self._lock:
            return (token is self._current and self._closed and self._cleanup_done
                    and not self._pending and not self._holds
                    and not self._device_uncertain and not self._failures.get(token, True))

    def begin_retirement(self, token: RunInputToken) -> bool:
        with self._lock:
            if (self._retiring not in (None, token) or token is not self._current or not self._closed
                    or not self._cleanup_done or self._pending or self._holds or self._device_uncertain
                    or self._failures.get(token, True)):
                return False
            self._retiring = token
            return True

    def prepare_publication(self, token: RunInputToken) -> object | None:
        with self._lock:
            if self._retiring is not token or self._publishing is not None:
                return None
            capability = object()
            self._publishing = (capability, token)
            return capability

    def publication_valid(self, capability: object, token: RunInputToken) -> bool:
        with self._lock:
            return (self._publishing is not None and self._publishing[0] is capability
                    and self._publishing[1] is token and self._current is token and self._closed
                    and self._cleanup_done and not self._pending and not self._holds and not self._devices
                    and not self._device_uncertain and not self._failures.get(token, True))

    def end_retirement(self, token: RunInputToken) -> bool:
        with self._lock:
            if self._retiring is not token:
                return False
            self._retiring = None
            return True

    def end_publication(self, capability: object) -> bool:
        with self._lock:
            if self._publishing is None or self._publishing[0] is not capability:
                return False
            self._publishing = None
            return True

    def begin_hold(self, lease: RunInputLease, device: object, resource: str) -> RunInputHold | None:
        with self._lock:
            key = (id(device), resource)
            if (lease._owner is not self or lease._released or lease._token is not self._current or self._closed
                    or self._devices.get(id(device)) is not device or key in self._holds):
                return None
            hold = RunInputHold(self, lease._token, device, resource, _run_action.get())
            self._holds[key] = hold
            return hold

    def owns_hold(self, hold: RunInputHold) -> bool:
        with self._lock:
            return self._holds.get((id(hold._device), hold._resource)) is hold

    def hold_claimed_or_ended(self, hold: RunInputHold) -> bool:
        with self._lock:
            return (self._holds.get((id(hold._device), hold._resource)) is not hold
                    or hold._state == 'releasing')

    def finish_hold(self, hold: RunInputHold, *, confirmed: bool) -> None:
        with self._lock:
            key = (id(hold._device), hold._resource)
            if self._holds.get(key) is not hold or hold._state != 'pressing':
                return
            hold._state = 'held' if confirmed else 'unknown_press'
            if not confirmed:
                self._device_uncertain = True
                self._failures[hold._token] = True

    def reject_hold(self, hold: RunInputHold) -> None:
        with self._lock:
            key = (id(hold._device), hold._resource)
            if self._holds.get(key) is hold and hold._state == 'pressing':
                hold._state = 'rejected'
                self._holds.pop(key)
            ready = self._take_idle_waiters_locked()
        self._finish_idle_waiters(ready)

    def _reserve_cleanup_release(
        self, cleanup: RunInputCleanup, device: object, resource: str,
    ) -> RunInputRelease | None:
        with self._lock:
            key = (id(device), resource)
            hold = self._holds.get(key)
            if (cleanup is not self._cleanup_owner or self._cleanup_done or hold is None
                    or self._devices.get(id(device)) is not device or hold._state not in ('held', 'unknown_press')):
                return None
            return self._reserve_hold_locked(hold)

    def _cleanup_resource_is_unheld(self, cleanup: RunInputCleanup, device: object, resource: str) -> bool:
        with self._lock:
            return (cleanup is self._cleanup_owner and not self._cleanup_done
                    and self._devices.get(id(device)) is device and (id(device), resource) not in self._holds)

    def _cleanup_has_no_device(self, cleanup: RunInputCleanup) -> bool:
        with self._lock:
            return (cleanup is self._cleanup_owner and not self._cleanup_done
                    and not self._devices and not self._holds and not self._device_uncertain)

    def _reserve_hold_release(self, hold: RunInputHold, device: object, resource: str) -> RunInputRelease | None:
        with self._lock:
            key = (id(device), resource)
            if (hold._owner is not self or hold._token is not self._current
                    or hold._device is not device or hold._resource != resource
                    or self._holds.get(key) is not hold or hold._state not in ('held', 'unknown_press')):
                return None
            return self._reserve_hold_locked(hold)

    def _reserve_hold_locked(self, hold: RunInputHold) -> RunInputRelease:
        hold._state = 'releasing'
        self._pending += 1
        return RunInputRelease(self, hold)

    def _finish_release(self, release: RunInputRelease, *, confirmed: bool, outcome: str) -> None:
        with self._lock:
            if release._finished:
                return
            release._finished = True
            self._pending -= 1
            hold = release._hold
            key = (id(hold._device), hold._resource)
            if self._holds.get(key) is not hold:
                return
            if confirmed:
                hold._state = 'released'
                self._holds.pop(key)
            else:
                hold._state = 'unknown_release'
                self._device_uncertain = True
                if self._current is not None:
                    self._failures[self._current] = True
                    self._native_outcomes[self._current].add(outcome)
            ready = self._take_idle_waiters_locked()
        self._finish_idle_waiters(ready)

    def record_device_uncertain(self, token: RunInputToken, *, outcome: str = 'unknown') -> None:
        with self._lock:
            if token is self._current:
                self._device_uncertain = True
                self._failures[token] = True
                self._native_outcomes[token].add(outcome)

    def native_outcomes(self, token: RunInputToken) -> frozenset[str]:
        with self._lock:
            return frozenset(self._native_outcomes.get(token, set()))

    def record_failure(self, token: RunInputToken) -> None:
        with self._lock:
            if token in self._failures:
                self._failures[token] = True

    def quarantine(self, token: RunInputToken) -> None:
        with self._lock:
            if token is self._current:
                self._device_uncertain = True
                self._failures[token] = True

    def failed(self, token: RunInputToken) -> bool:
        with self._lock:
            return self._failures.get(token, False)

    def _release(self, lease: RunInputLease, *, failed: bool, terminal: bool) -> None:
        with self._lock:
            if lease._released:
                return
            if lease._token is self._current and failed:
                self._failures[lease._token] = True
            if lease._bound and not terminal:
                return
            lease._released = True
            if lease._token is self._current:
                self._pending -= 1
                if lease._lifetime:
                    self._lifetime_pending -= 1
            ready = self._take_idle_waiters_locked()
        self._finish_idle_waiters(ready)


class RunInputRejected(Exception):
    """The requested input does not have the required owner."""


class RunInputRevoked(RunInputRejected):
    """The captured run was stopped or superseded before reservation."""


class RunInputNativeRejected(RuntimeError):
    """The helper explicitly rejected a command."""


_run_input: ContextVar[tuple[RunInputAdmission, RunInputToken] | None] = ContextVar(
    'run_input', default=None,
)


@contextmanager
def bind_run_input(owner: RunInputAdmission, token: RunInputToken) -> Iterator[None]:
    binding = _run_input.set((owner, token))
    try:
        yield
    finally:
        _run_input.reset(binding)


_run_cleanup: ContextVar[RunInputCleanup | None] = ContextVar('run_input_cleanup', default=None)
_run_hold: ContextVar[RunInputHold | None] = ContextVar('run_input_hold', default=None)
_cleanup_noop_device: ContextVar[object | None] = ContextVar('cleanup_noop_device', default=None)
_run_action: ContextVar[object | None] = ContextVar('run_input_action', default=None)


@contextmanager
def bind_run_cleanup(cleanup: RunInputCleanup) -> Iterator[None]:
    binding = _run_cleanup.set(cleanup)
    try:
        yield
    finally:
        _run_cleanup.reset(binding)


@contextmanager
def bind_run_hold(hold: RunInputHold) -> Iterator[None]:
    binding = _run_hold.set(hold)
    try:
        yield
    finally:
        _run_hold.reset(binding)


@contextmanager
def bind_run_action(action: object) -> Iterator[None]:
    binding = _run_action.set(action)
    try:
        yield
    finally:
        _run_action.reset(binding)


@contextmanager
def bind_cleanup_noop_device(device: object) -> Iterator[None]:
    binding = _cleanup_noop_device.set(device)
    try:
        yield
    finally:
        _cleanup_noop_device.reset(binding)


def cleanup_has_no_device(owner: RunInputAdmission, token: RunInputToken, controller: object) -> bool:
    cleanup = _run_cleanup.get()
    return (cleanup is not None and cleanup._owner is owner and cleanup._token is token
            and _cleanup_noop_device.get() is controller and owner._cleanup_has_no_device(cleanup))


def is_run_cleanup(owner: RunInputAdmission, token: RunInputToken) -> bool:
    cleanup = _run_cleanup.get()
    return cleanup is not None and cleanup._owner is owner and cleanup._token is token


def require_run_input(owner: RunInputAdmission, token: RunInputToken) -> None:
    if _run_input.get() != (owner, token):
        raise RunInputRejected('The active device requires its captured run')


def reject_unmanaged_run_release() -> None:
    binding = _run_input.get()
    if ((binding is not None and not binding[0].is_open(binding[1]))
            or _run_cleanup.get() is not None or _run_hold.get() is not None):
        raise RunInputRevoked('A managed release cannot target an unenrolled device')


@contextmanager
def reserve_managed_release(owner: RunInputAdmission, token: RunInputToken,
                            device: object, resource: str) -> Iterator[bool]:
    cleanup = _run_cleanup.get()
    hold = _run_hold.get()
    if cleanup is not None and cleanup._owner is owner and cleanup._token is token:
        release = cleanup.reserve_release(device, resource)
    elif hold is not None:
        release = owner._reserve_hold_release(hold, device, resource)
    else:
        release = None
    if release is None:
        if (cleanup is not None and _cleanup_noop_device.get() is device
                and cleanup._owner is owner and cleanup._token is token
                and owner._cleanup_resource_is_unheld(cleanup, device, resource)):
            yield False
            return
        if (hold is not None and hold._owner is owner and hold._device is device
                and hold._resource == resource and owner.hold_claimed_or_ended(hold)):
            raise RunInputRevoked('The input hold has already ended')
        raise RunInputRejected('The device release is not owned or was already attempted')
    try:
        yield True
    except RunInputNativeRejected:
        release.finish(confirmed=False, outcome='failed')
        raise
    except BaseException:
        release.finish(confirmed=False, outcome='unknown')
        raise
    else:
        release.finish(confirmed=True)


def mark_bound_device_uncertain() -> None:
    binding = _run_input.get()
    if binding is not None:
        owner, token = binding
        owner.record_device_uncertain(token)


@contextmanager
def reserve_run_input(*, device_uncertain_on_error: bool = False) -> Iterator[RunInputLease | None]:
    """Reserve a bound run without changing calls outside a battle binding."""
    binding = _run_input.get()
    if binding is None:
        yield None
        return
    owner, token = binding
    lease = owner.acquire(token)
    if lease is None:
        raise RunInputRevoked('Input run is closed or superseded')
    try:
        yield lease
    except RunInputRejected:
        lease.release()
        raise
    except RunInputNativeRejected:
        if device_uncertain_on_error:
            owner.record_device_uncertain(token, outcome='failed')
        lease.release(failed=True)
        raise
    except BaseException:
        if device_uncertain_on_error:
            owner.record_device_uncertain(token, outcome='unknown')
        lease.release(failed=True)
        raise
    else:
        lease.release()
