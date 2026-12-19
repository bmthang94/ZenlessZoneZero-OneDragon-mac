"""Write opt-in managed-run evidence to one private, identity-pinned file."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from uuid import uuid4

from one_dragon.base.operation.guarded_start import SoftwareStopSettlement


@dataclass(frozen=True)
class ManagedRunIdentity:
    pid: int
    run_id: str
    generation: int
    session_started: float
    started_ns: int
    start_permit_session: str | None = None

    @classmethod
    def create(cls, generation: int, session_started: float, start_permit_session: str | None = None) -> ManagedRunIdentity:
        session_digest = hashlib.sha256(start_permit_session.encode()).hexdigest() if start_permit_session else None
        return cls(os.getpid(), uuid4().hex, generation, session_started, time.monotonic_ns(), session_digest)


@dataclass(frozen=True)
class ManagedRunState:
    identity: ManagedRunIdentity
    token: object
    operator: object
    controller: object
    run_context: object
    scope_owner: object
    trace: ManagedRunTrace
    start_written: Future[bool]
    software_stop: SoftwareStopSettlement | None = None


class ManagedRunTrace:
    def __init__(self, path: Path) -> None:
        flags = os.O_WRONLY | os.O_APPEND | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
        fd = os.open(path, flags)
        try:
            metadata = os.fstat(fd)
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid()
                    or metadata.st_mode & 0o077):
                raise ValueError('Managed trace must be a private regular file')
            current = os.stat(path, follow_symlinks=False)
            if (current.st_dev, current.st_ino) != (metadata.st_dev, metadata.st_ino):
                raise ValueError('Managed trace identity changed')
        except BaseException:
            os.close(fd)
            raise
        self._fd: int = fd
        self._path: Path = path
        self._identity: tuple[int, int] = (metadata.st_dev, metadata.st_ino)
        self._lock: Lock = Lock()

    def write(self, event: str, run: ManagedRunIdentity, **fields: object) -> None:
        record = {
            'event': event, 'pid': run.pid, 'run_id': run.run_id, 'generation': run.generation,
            'session_started': run.session_started, 'started_ns': run.started_ns,
            'monotonic_ns': time.monotonic_ns(), **fields,
        }
        if run.start_permit_session is not None:
            record['start_permit_session'] = run.start_permit_session
        data = (json.dumps(record, ensure_ascii=True, separators=(',', ':')) + '\n').encode('utf-8')
        if len(data) > 4096:
            raise ValueError('Managed trace record is too large')
        with self._lock:
            if self._fd < 0:
                raise ValueError('Managed trace is closed')
            current = os.stat(self._path, follow_symlinks=False)
            metadata = os.fstat(self._fd)
            if ((current.st_dev, current.st_ino) != self._identity
                    or (metadata.st_dev, metadata.st_ino) != self._identity):
                raise ValueError('Managed trace identity changed')
            if os.write(self._fd, data) != len(data):
                raise OSError('Managed trace write was incomplete')

    def close(self) -> None:
        with self._lock:
            fd, self._fd = self._fd, -1
        if fd >= 0:
            os.close(fd)

    def finalize(self, run: ManagedRunIdentity, *, stop_id: str, generation: int,
                 publish: Callable[[Callable[[], None]], None] | None = None,
                 input_commit: tuple[int | None, int | None] = (None, None)) -> None:
        """Publish a closed finalization file only after all required work succeeds."""
        if self._fd >= 0:
            raise RuntimeError('Software trace must close before terminal finalization')
        trace_fd = os.open(self._path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
        try:
            info = os.fstat(trace_fd)
            if ((info.st_dev, info.st_ino) != self._identity or not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size > 1048576):
                raise RuntimeError('Software trace identity changed before finalization')
            data = os.read(trace_fd, 1048577)
            after = os.fstat(trace_fd)
            named = self._path.stat(follow_symlinks=False)
            if (len(data) > 1048576 or len(data) != info.st_size or after.st_size != info.st_size
                    or (named.st_dev, named.st_ino) != self._identity):
                raise RuntimeError('Software trace changed or exceeded its byte bound')
        finally:
            os.close(trace_fd)
        record = {'event': 'stop_finalized', 'finalization_version': 2, 'pid': run.pid, 'run_id': run.run_id,
                  'input_ready_ns': input_commit[0], 'input_cutoff_ns': input_commit[1],
                  'generation': run.generation, 'session_started': run.session_started,
                  'started_ns': run.started_ns, 'start_permit_session': run.start_permit_session,
                  'stop_id': stop_id, 'stop_generation': generation, 'monotonic_ns': time.monotonic_ns(),
                  'trace_device': info.st_dev, 'trace_inode': info.st_ino, 'trace_size': len(data),
                  'trace_sha256': hashlib.sha256(data).hexdigest(), 'finalization': 'complete'}
        pending = self._path.with_name(f'{self._path.name}.finalizing-{uuid4().hex}')
        fd = os.open(pending, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            encoded = json.dumps(record, separators=(',', ':')).encode('ascii') + b'\n'
            if os.write(fd, encoded) != len(encoded):
                raise OSError('Terminal finalization write was incomplete')
            os.fsync(fd)
        finally:
            os.close(fd)
        def seal() -> None:
            pending.replace(self._path.with_name(f'{self._path.name}.finalized'))
        seal() if publish is None else publish(seal)
