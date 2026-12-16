"""Write opt-in managed-run evidence to one private, identity-pinned file."""

from __future__ import annotations

import json
import os
import stat
import time
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from uuid import uuid4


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
        return cls(os.getpid(), uuid4().hex, generation, session_started, time.monotonic_ns(), start_permit_session)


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
