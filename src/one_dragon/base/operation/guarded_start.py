"""One-run Start admission with an atomic revoke-versus-commit decision."""
from __future__ import annotations

import json
import os
import stat
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator


class GuardedStartRejected(RuntimeError):
    """The managed Start is no longer authorized."""


class GuardedStartRequest:
    """Keep Stop bound to the request before its runner leaves Idle."""

    def __init__(self, permit: GuardedStartPermit) -> None:
        self.permit = permit
        self.lock = threading.Lock()
        self.cancelled = False
        self.owner_stop: Callable[[], None] | None = None

    def check(self) -> None:
        self.permit.check()
        with self.lock:
            if self.cancelled:
                raise GuardedStartRejected('Start request was stopped')

    def cancel(self) -> Callable[[], None] | None:
        with self.lock:
            if self.cancelled:
                return None
            self.cancelled = True
            return self.owner_stop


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
    def arm(cls, path: Path, pid: int, deadline_ns: int) -> GuardedStartPermit:
        now = time.monotonic_ns()
        if pid <= 0 or not now < deadline_ns <= now + 8_000_000_000:
            raise GuardedStartRejected('Start bounds are invalid')
        with cls._directory(path) as fd:
            if os.listdir(fd):
                raise GuardedStartRejected('Start directory is already used')
            meta = os.fstat(fd)
            session = uuid.uuid4().hex
            file_fd = os.open('pending', os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=fd)
            try:
                data = json.dumps({'pid': pid, 'session': session, 'armed_ns': now, 'deadline_ns': deadline_ns},
                                  separators=(',', ':')).encode('ascii')
                if os.write(file_fd, data) != len(data):
                    raise GuardedStartRejected('Start permit write failed')
                file_meta = os.fstat(file_fd)
            finally:
                os.close(file_fd)
            os.rename('pending', 'permit', src_dir_fd=fd, dst_dir_fd=fd)
            return cls(path, meta.st_dev, meta.st_ino, file_meta.st_ino, pid, session, now, deadline_ns)

    @classmethod
    def claim(cls, path: Path, pid: int) -> GuardedStartPermit:
        with cls._directory(path) as fd:
            meta = os.fstat(fd)
            permit_meta, record = cls._read(fd, 'permit')
            if (record.get('pid') != pid or not isinstance(record.get('session'), str)
                    or type(record.get('armed_ns')) is not int or record['armed_ns'] > time.monotonic_ns()
                    or type(record.get('deadline_ns')) is not int or record['armed_ns'] >= record['deadline_ns']
                    or time.monotonic_ns() >= record['deadline_ns']):
                raise GuardedStartRejected('Start permit is unavailable')
            try:
                os.link('permit', 'claimed', src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
            except FileExistsError as exc:
                raise GuardedStartRejected('Start permit was already claimed') from exc
            result = cls(path, meta.st_dev, meta.st_ino, permit_meta.st_ino,
                         pid, record['session'], record['armed_ns'], record['deadline_ns'])
            result._verify(fd, 'permit', allow_expired=False)
            return result

    def _verify(self, fd: int, name: str, *, allow_expired: bool) -> None:
        directory = os.fstat(fd)
        meta, record = self._read(fd, name)
        if ((directory.st_dev, directory.st_ino) != (self.device, self.directory_inode)
                or meta.st_ino != self.permit_inode or record != {
                    'pid': self.pid, 'session': self.session, 'armed_ns': self.armed_ns, 'deadline_ns': self.deadline_ns}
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
