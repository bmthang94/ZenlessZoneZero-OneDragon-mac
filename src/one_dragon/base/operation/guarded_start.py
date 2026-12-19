"""One-run Start admission with an atomic revoke-versus-commit decision."""
from __future__ import annotations

import json
import os
import select
import socket
import stat
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


class GuardedStartRejected(RuntimeError):
    """The managed Start is no longer authorized."""


class SoftwareStopSettlement:
    """Retain one application's required enqueue result through native retirement."""

    def __init__(self) -> None:
        self._lock: threading.Lock = threading.Lock()
        self._controller: object | None = None
        self._outcome: Future[bool] = Future()
        self._settled: bool = False

    def require(self, controller: object) -> None:
        with self._lock:
            if self._controller is not None:
                raise GuardedStartRejected('Software settlement already belongs to an application')
            self._controller = controller

    def settle(self, success: bool) -> None:
        with self._lock:
            if self._controller is None or self._settled:
                return
            self._settled = True
        self._outcome.set_result(success)

    def verify(self, controller: object, deadline: float) -> None:
        with self._lock:
            owner = self._controller
        # A native-only scope that never admitted an application has no software START/STOP.
        if owner is None:
            return
        if owner is not controller:
            raise GuardedStartRejected('Software settlement belongs to another controller')
        self._outcome.result(timeout=max(0, deadline - time.monotonic()))
        self.verify_settled(controller, deadline)

    def verify_settled(self, controller: object, deadline: float) -> None:
        """Check the immutable outcome without waiting at the final rename decision."""
        with self._lock:
            owner = self._controller
        if owner is None:
            return
        if (owner is not controller or not self._outcome.done() or not self._outcome.result()
                or time.monotonic() >= deadline):
            raise GuardedStartRejected('Required software Stop is not confirmed within proof grace')


class GuardedStartRequest:
    """Keep Stop bound to the request before its runner leaves Idle."""

    def __init__(self, permit: GuardedStartPermit) -> None:
        self.permit = permit
        self.lock = threading.RLock()
        self.cancelled = False
        self.stopped: threading.Event = threading.Event()
        self._cancel_lock: threading.Lock = threading.Lock()
        self.owner_stop: Callable[[], None] | None = None
        self.target_check: Callable[[], None] | None = None
        self.software_stop: SoftwareStopSettlement = SoftwareStopSettlement()

    def check(self) -> None:
        self.permit.check()
        self.check_live()

    def check_live(self) -> None:
        """Check the exact channel and Stop latch without waiting for a monitor."""
        with self.lock:
            if self.stopped.is_set() or (self.permit.directory / 'cancelled').exists():
                raise GuardedStartRejected('Start request was stopped')
            channel = getattr(self, 'channel', None)
            if channel is None or channel.fileno() < 0:
                raise GuardedStartRejected('Start channel is unavailable')
            if select.select([channel], [], [], 0)[0]:
                try:
                    data = channel.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
                except BlockingIOError:
                    data = None
                if data is not None:
                    raise GuardedStartRejected('Start channel closed or received unexpected data')
            if self.target_check is not None:
                self.target_check()

    def check_initialization_submission(self) -> None:
        """Authorize a pending Start's next external submission after preparation."""
        self.check()
        with self.lock:
            channel = getattr(self, 'channel', None)
            if channel is None or channel.fileno() < 0:
                raise GuardedStartRejected('Start channel is unavailable')
            if select.select([channel], [], [], 0)[0]:
                try:
                    data = channel.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
                except BlockingIOError:
                    data = None
                if data is not None:
                    raise GuardedStartRejected('Start channel lost before initialization submission')
            if ((self.permit.directory / 'cancelled').exists() or self.stopped.is_set()
                    or time.monotonic_ns() >= self.permit.deadline_ns):
                raise GuardedStartRejected('Pending Start submission exceeded its capability')

    def check_final_start(self) -> None:
        self.check_live()
        with self.permit._directory(self.permit.directory) as fd:
            self.permit._verify(fd, 'committed', allow_expired=False)
        self.check_live()
        if self.stopped.is_set() or time.monotonic_ns() >= self.permit.deadline_ns:
            raise GuardedStartRejected('Final Start decision exceeded its input capability')

    def cancel(self) -> Callable[[], None] | None:
        self.stopped.set()
        if not self._cancel_lock.acquire(blocking=False):
            return None
        try:
            if self.cancelled:
                return None
            self.cancelled = True
            return self.owner_stop
        finally:
            self._cancel_lock.release()


@dataclass(frozen=True)
class GuardedStartPermit:
    directory: Path
    device: int
    directory_inode: int
    permit_inode: int
    pid: int
    session: str
    armed_ns: int
    deadline_ns: int
    target: str | None = None
    hard_deadline_ns: int | None = None

    @staticmethod
    @contextmanager
    def _directory(path: Path) -> Iterator[int]:
        flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(path, flags)
        try:
            meta = os.fstat(fd)
            named = os.stat(path, follow_symlinks=False)
            if (not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077
                    or (meta.st_dev, meta.st_ino) != (named.st_dev, named.st_ino)):
                raise GuardedStartRejected('Start directory is not private or changed')
            yield fd
        finally:
            os.close(fd)

    @staticmethod
    def _read(fd: int, name: str) -> tuple[os.stat_result, dict]:
        file_fd = os.open(name, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0), dir_fd=fd)
        try:
            meta = os.fstat(file_fd)
            if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077:
                raise GuardedStartRejected('Start permit is not private')
            data = os.read(file_fd, 4097)
            if len(data) > 4096:
                raise GuardedStartRejected('Start permit is too large')
            record = json.loads(data)
            if not isinstance(record, dict):
                raise GuardedStartRejected('Start permit is invalid')
            return meta, record
        except (ValueError, UnicodeError) as exc:
            raise GuardedStartRejected('Start permit is invalid') from exc
        finally:
            os.close(file_fd)

    @classmethod
    def arm(cls, path: Path, pid: int, deadline_ns: int, target: str | None = None,
            *, hard_deadline_ns: int | None = None) -> GuardedStartPermit:
        now = time.monotonic_ns()
        hard_deadline_ns = now + 180_000_000_000 if hard_deadline_ns is None else hard_deadline_ns
        if pid <= 0 or not now < deadline_ns <= now + 8_000_000_000:
            raise GuardedStartRejected('Start bounds are invalid')
        if not deadline_ns <= hard_deadline_ns <= now + 180_000_000_000:
            raise GuardedStartRejected('Hard input bound is invalid')
        with cls._directory(path) as fd:
            if os.listdir(fd):
                raise GuardedStartRejected('Start directory is already used')
            meta = os.fstat(fd)
            session = uuid.uuid4().hex
            file_fd = os.open('pending', os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=fd)
            try:
                record = {'pid': pid, 'session': session, 'armed_ns': now, 'deadline_ns': deadline_ns}
                record['hard_deadline_ns'] = hard_deadline_ns
                if target is not None:
                    record['target'] = target
                data = json.dumps(record,
                                  separators=(',', ':')).encode('ascii')
                if os.write(file_fd, data) != len(data):
                    raise GuardedStartRejected('Start permit write failed')
                file_meta = os.fstat(file_fd)
                os.fsync(file_fd)
            finally:
                os.close(file_fd)
            os.link('pending', 'arm', src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
            os.rename('pending', 'permit', src_dir_fd=fd, dst_dir_fd=fd)
            os.fsync(fd)
            return cls(path, meta.st_dev, meta.st_ino, file_meta.st_ino, pid, session, now, deadline_ns, target, hard_deadline_ns)

    @classmethod
    def claim(cls, path: Path, pid: int) -> GuardedStartPermit:
        with cls._directory(path) as fd:
            meta = os.fstat(fd)
            permit_meta, record = cls._read(fd, 'permit')
            if (record.get('pid') != pid or not isinstance(record.get('session'), str)
                    or type(record.get('armed_ns')) is not int or record['armed_ns'] > time.monotonic_ns()
                    or type(record.get('deadline_ns')) is not int or record['armed_ns'] >= record['deadline_ns']
                    or type(record.get('hard_deadline_ns')) is not int
                    or not record['deadline_ns'] <= record['hard_deadline_ns'] <= record['armed_ns'] + 180_000_000_000
                    or time.monotonic_ns() >= record['deadline_ns']):
                raise GuardedStartRejected('Start permit is unavailable')
            try:
                os.link('permit', 'claimed', src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
            except FileExistsError as exc:
                raise GuardedStartRejected('Start permit was already claimed') from exc
            result = cls(path, meta.st_dev, meta.st_ino, permit_meta.st_ino,
                         pid, record['session'], record['armed_ns'], record['deadline_ns'], record.get('target'),
                         record.get('hard_deadline_ns'))
            result._verify(fd, 'permit', allow_expired=False)
            return result

    def _verify(self, fd: int, name: str, *, allow_expired: bool) -> None:
        directory = os.fstat(fd)
        meta, record = self._read(fd, name)
        expected = {'pid': self.pid, 'session': self.session, 'armed_ns': self.armed_ns,
                    'deadline_ns': self.deadline_ns}
        if self.target is not None:
            expected['target'] = self.target
        if self.hard_deadline_ns is not None:
            expected['hard_deadline_ns'] = self.hard_deadline_ns
        if ((directory.st_dev, directory.st_ino) != (self.device, self.directory_inode)
                or meta.st_ino != self.permit_inode or record != expected
                or (not allow_expired and time.monotonic_ns() >= self.deadline_ns)):
            raise GuardedStartRejected('Start permit identity or deadline changed')

    def check(self) -> None:
        with self._directory(self.directory) as fd:
            for name in ('permit', 'initializing'):
                try:
                    self._verify(fd, name, allow_expired=False)
                    return
                except FileNotFoundError:
                    continue
            raise GuardedStartRejected('Start permit was revoked')

    def begin_initialization(self) -> None:
        """Reserve initialization before its first side effect; revocation stays independent."""
        with self._directory(self.directory) as fd:
            try:
                self._verify(fd, 'permit', allow_expired=False)
                os.rename('permit', 'initializing', src_dir_fd=fd, dst_dir_fd=fd)
                self._verify(fd, 'initializing', allow_expired=False)
            except FileNotFoundError as exc:
                raise GuardedStartRejected('Start permit was revoked') from exc

    def commit(self) -> None:
        with self._directory(self.directory) as fd:
            for name in ('permit', 'initializing'):
                try:
                    self._verify(fd, name, allow_expired=False)
                    os.rename(name, 'committed', src_dir_fd=fd, dst_dir_fd=fd)
                    self._verify(fd, 'committed', allow_expired=False)
                    return
                except FileNotFoundError:
                    continue
            raise GuardedStartRejected('Start permit was revoked')

    def revoke(self) -> str:
        with self._directory(self.directory) as fd:
            for name in ('permit', 'initializing'):
                try:
                    self._verify(fd, name, allow_expired=True)
                    os.rename(name, 'revoked', src_dir_fd=fd, dst_dir_fd=fd)
                    return 'revoked'
                except FileNotFoundError:
                    continue
            for name in ('committed', 'revoked'):
                try:
                    self._verify(fd, name, allow_expired=True)
                    return name
                except FileNotFoundError:
                    continue
            raise GuardedStartRejected('Start permit decision is unavailable')
