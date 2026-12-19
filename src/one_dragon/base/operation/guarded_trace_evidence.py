"""Read bounded, identity-pinned managed-run evidence after an armed Start."""
from __future__ import annotations

import hashlib
import json
import math
import os
import stat
import time
from pathlib import Path
from typing import Any


def commit_ack(identity: tuple) -> bytes:
    data = json.dumps(identity, separators=(',', ':')).encode('ascii')
    return b'A' + hashlib.sha256(data).hexdigest().encode('ascii') + b'\n'


def snapshot(path: str | Path) -> tuple[int, int, int]:
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        current = os.stat(path, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('trace must be private and regular')
        if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino):
            raise ValueError('trace changed')
        return (info.st_dev, info.st_ino, info.st_size)
    finally:
        os.close(fd)


def _read_rows(path: str | Path, identity: tuple[int, int, int]) -> list[dict[str, Any]]:
    try:
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(path, flags)
        try:
            info = os.fstat(fd)
            current = os.stat(path, follow_symlinks=False)
            if (info.st_dev, info.st_ino) != identity[:2] or (current.st_dev, current.st_ino) != identity[:2]:
                return []
            if info.st_size < identity[2] or info.st_size - identity[2] > 1048576:
                return []
            os.lseek(fd, identity[2], os.SEEK_SET)
            data = os.read(fd, info.st_size - identity[2])
        finally:
            os.close(fd)
        if not data.endswith(b'\n'):
            return []
        return [json.loads(line) for line in data.splitlines()]
    except (OSError, ValueError):
        return []


def start_identity(path: str | Path, identity: tuple[int, int, int], pid: int,
                   dispatched: float, deadline: float, permit_session: str | None = None) -> tuple | None:
    try:
        rows = _read_rows(path, identity)
        if not rows or rows[0]['event'] != 'start' or sum(row['event'] == 'start' for row in rows) != 1:
            return None
        row = rows[0]
        session_digest = hashlib.sha256(permit_session.encode()).hexdigest() if permit_session else None
        if (row.get('start_permit_session') != session_digest
                or type(row['pid']) is not int or row['pid'] != pid
                or not isinstance(row['run_id'], str) or not row['run_id']
                or type(row['generation']) is not int or row['generation'] <= 0
                or type(row['session_started']) not in (int, float) or not math.isfinite(row['session_started'])
                or type(row['started_ns']) is not int or type(row['monotonic_ns']) is not int
                or type(row['committed_ns']) is not int
                or not int(dispatched * 1e9) <= row['started_ns'] <= row['committed_ns'] <= row['monotonic_ns'] <= int(deadline * 1e9)):
            return None
        return tuple(row[key] for key in ('pid', 'run_id', 'generation', 'session_started', 'started_ns', 'start_permit_session'))
    except (KeyError, TypeError, ValueError):
        return None


def accepted(path: str | Path, identity: tuple[int, int, int], pid: int, started: float,
             trigger: float, grace: float, expected_run: tuple | None = None) -> bool:
    try:
        if time.monotonic() >= trigger + grace:
            return False
        rows = _read_rows(path, identity)
        if len(rows) != 3 or [r['event'] for r in rows] != ['start', 'stop_issued', 'stop_complete']:
            return False
        start, stop, done = rows
        final_path = Path(path).with_name(f'{Path(path).name}.finalized')
        final_snapshot = snapshot(final_path)
        if final_snapshot[2] > 4096:
            return False
        final_rows = _read_rows(final_path, (*final_snapshot[:2], 0))
        if len(final_rows) != 1:
            return False
        finalized = final_rows[0]
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
        try:
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) != identity[:2] or info.st_size > 1048576:
                return False
            trace_bytes = os.read(fd, info.st_size + 1)
        finally:
            os.close(fd)
        if (finalized['event'] != 'stop_finalized' or finalized.get('finalization_version') != 2
                or type(finalized.get('finalization_version')) is not int or finalized['finalization'] != 'complete'
                or type(finalized['trace_device']) is not int or type(finalized['trace_inode']) is not int
                or finalized['trace_device'] != info.st_dev or finalized['trace_inode'] != info.st_ino
                or type(finalized['trace_size']) is not int or finalized['trace_size'] != len(trace_bytes)
                or finalized['trace_sha256'] != hashlib.sha256(trace_bytes).hexdigest()):
            return False
        fields = ('pid', 'run_id', 'generation', 'session_started', 'started_ns', 'start_permit_session')
        if expected_run is not None and tuple(start[k] for k in fields) != expected_run:
            return False
        if any(type(start[k]) is not type(row[k]) or start[k] != row[k]
               for row in (stop, done, finalized) for k in fields):
            return False
        if start['pid'] != pid or not isinstance(start['run_id'], str) or not start['run_id']:
            return False
        if type(start['generation']) is not int or start['generation'] <= 0:
            return False
        if type(start['pid']) is not int or type(stop.get('stop_generation')) is not int or stop['stop_generation'] <= 0:
            return False
        if type(start['session_started']) not in (int, float) or not math.isfinite(start['session_started']):
            return False
        stamps = [start['started_ns'], start['committed_ns'], start['monotonic_ns'], stop['requested_ns'],
                  stop['monotonic_ns'], done['monotonic_ns'], finalized['monotonic_ns']]
        if any(type(stamp) is not int or stamp <= 0 for stamp in stamps):
            return False
        if (not isinstance(stop['stop_id'], str) or not stop['stop_id']
                or any(type(row['stop_generation']) is not int or stop['stop_id'] != row['stop_id']
                       or stop['stop_generation'] != row['stop_generation'] for row in (done, finalized))):
            return False
        begin_ns, trigger_ns, end_ns = int(started * 1e9), int(trigger * 1e9), int((trigger + grace) * 1e9)
        ready_ns, cutoff_ns = finalized['input_ready_ns'], finalized['input_cutoff_ns']
        if (type(ready_ns) is not int or type(cutoff_ns) is not int
                or not start['monotonic_ns'] <= ready_ns < cutoff_ns <= begin_ns + 8_000_000_000
                or ready_ns > stop['requested_ns']):
            return False
        releases = done['releases']
        required, acknowledged = releases['required'], releases['acknowledged']
        if (type(done.get('evidence_version')) is not int or done.get('evidence_version') != 2
                or type(required) is not int or required < 0
                or type(acknowledged) is not int or acknowledged != required
                or releases['complete'] is not True
                or releases['outcome'] != ('acknowledged' if required else 'empty')
                or done['helper_ack'] != releases['outcome']):
            return False
        return (time.monotonic() < trigger + grace
                and begin_ns <= start['started_ns'] <= start['committed_ns'] <= start['monotonic_ns'] <= stop['monotonic_ns']
                and start['started_ns'] <= stop['requested_ns'] <= stop['monotonic_ns'] <= done['monotonic_ns'] <= finalized['monotonic_ns'] <= end_ns
                and stop['requested_ns'] <= trigger_ns + int(grace * 1e9)
                and done['handoff'] == 'absent'
                and done['physical_neutral'] == 'unverified')
    except Exception:
        return False
