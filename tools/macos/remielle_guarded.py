"""Explicit opt-in parent for the managed GUI and watchdog."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import select
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
from one_dragon.base.operation.guarded_alarm import deliver_alarm  # noqa: E402
from one_dragon.base.operation.guarded_process import (  # noqa: E402
    spawn_guarded_processes,
)
from one_dragon.base.operation.guarded_start import (  # noqa: E402
    GuardedStartPermit,
    GuardedStartRejected,
)
from one_dragon.base.operation.guarded_trace_evidence import (  # noqa: E402
    accepted,
    snapshot,
    start_identity,
)


def _permit_record(directory: Path, pid: int, t0: float) -> dict | None:
    try:
        with GuardedStartPermit._directory(directory) as fd:
            _, record = GuardedStartPermit._read(fd, 'arm')
        if (type(record['pid']) is not int or record['pid'] != pid
                or type(record['armed_ns']) is not int or type(record['deadline_ns']) is not int
                or not int(t0 * 1e9) <= record['armed_ns'] < record['deadline_ns']
                or record['deadline_ns'] - record['armed_ns'] > 8_000_000_000
                or type(record.get('hard_deadline_ns')) is not int
                or not record['deadline_ns'] <= record['hard_deadline_ns'] <= record['armed_ns'] + 180_000_000_000
                or not isinstance(record['session'], str) or not record['session']):
            return None
        return record
    except (OSError, ValueError, KeyError, TypeError, GuardedStartRejected):
        return None


def _confirmed_after_exit(trace: Path, identity: tuple, directory: Path, pid: int,
                          t0: float, closed_at: float) -> bool:
    """Use the same identity and grace checks when the watcher cannot report."""
    permit = _permit_record(directory, pid, t0)
    if permit is None:
        return False
    arm_time = permit['armed_ns'] / 1e9
    while True:
        if time.monotonic() >= closed_at + 3:
            return False
        run_id = start_identity(trace, identity, pid, arm_time, permit['deadline_ns'] / 1e9,
                                permit['session'])
        if run_id is not None and accepted(trace, identity, pid, arm_time, closed_at, 3, run_id):
            return time.monotonic() < closed_at + 3
        if time.monotonic() >= closed_at + 3:
            return False
        time.sleep(min(.05, max(0, closed_at + 3 - time.monotonic())))



def _close_status(path: Path, *, pid: int, watcher_pid: int, session: str,
                  t0: float) -> float | None:
    """Require the owned watcher's complete protocol provenance for recovery."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0))
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size > 4096):
                return None
            data = os.read(fd, 4097)
            if len(data) != info.st_size or len(data) > 4096:
                return None
        finally:
            os.close(fd)
        state = json.loads(data)
        recorded = state['closed_at']
        if (type(state['version']) is not int or state['version'] != 1
                or type(state['pid']) is not int or state['pid'] != pid
                or type(state['watcher_pid']) is not int or state['watcher_pid'] != watcher_pid
                or not isinstance(state['session_sha256'], str)
                or state['session_sha256'] != hashlib.sha256(session.encode()).hexdigest()
                or state['reason'] not in ('cancelled', 'observer_lost', 'deadline')
                or type(recorded) not in (int, float) or not math.isfinite(recorded)
                or not t0 <= recorded <= time.monotonic()):
            return None
        return recorded
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _stop_watcher(watcher: subprocess.Popen, *, force: bool = False) -> None:
    """Terminate only the directly owned watcher, independently of its reader."""
    with suppress(ProcessLookupError):
        watcher.kill() if force else watcher.terminate()
    try:
        watcher.wait(timeout=.1)
    except subprocess.TimeoutExpired:
        with suppress(ProcessLookupError):
            watcher.kill()
        watcher.wait()


def _cancel_watcher(directory: Path, watcher: subprocess.Popen) -> None:
    try:
        (directory / 'cancelled').touch(mode=0o600, exist_ok=True)
    except OSError:
        _stop_watcher(watcher, force=True)
    else:
        _stop_watcher(watcher)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--window', type=int)
    parser.add_argument('--cli', required=True)
    parser.add_argument('--alarm', required=True)
    args = parser.parse_args()
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix='remielle-guard-') as private:
        folder = Path(private)
        permit = folder / 'permit'
        permit.mkdir(mode=0o700)
        trace = folder / 'trace'
        trace.touch(mode=0o600)
        receipt = folder / 'alarm-delivered'
        watch_status = folder / 'watch-status'
        trace_identity = snapshot(trace)
        env = dict(os.environ, OD_REMIELLE_GUARDED_RUN='1', OD_REMIELLE_START_DIRECTORY=str(permit),
                   OD_REMIELLE_GUARD_TRACE=str(trace), OD_REMIELLE_WATCH_STATUS=str(watch_status),
                   PYTHONPATH=str(ROOT / 'src'))
        gui = [sys.executable, str(ROOT / 'src/zzz_od/gui/app.py')]
        watch = [sys.executable, '-m', 'one_dragon.base.operation.guarded_watch_main', '--cli', args.cli,
                 '--directory', str(permit), '--trace', str(trace), '--t0', str(t0),
                 '--alarm', args.alarm, '--alarm-receipt', str(receipt)]
        if args.window is not None:
            watch.extend(['--window', str(args.window)])
        processes = spawn_guarded_processes(gui, watch, env)
        try:
            observer_open = True
            cancelled_at = None
            hard_deadline = t0 + 705
            while processes.watcher.poll() is None and time.monotonic() < hard_deadline:
                record = _permit_record(permit, processes.gui.pid, t0)
                if record is not None:
                    hard_deadline = min(hard_deadline, record['hard_deadline_ns'] / 1e9)
                if observer_open:
                    readable, _, _ = select.select([sys.stdin], [], [], .1)
                    if readable:
                        os.read(sys.stdin.fileno(), 64)
                        cancelled_at = time.monotonic()
                        if processes.watcher.stdin is not None:
                            processes.watcher.stdin.close()
                        observer_open = False
                        _cancel_watcher(permit, processes.watcher)
                        break
                else:
                    with suppress(subprocess.TimeoutExpired):
                        processes.watcher.wait(timeout=.1)
            if processes.watcher.poll() is None:
                _cancel_watcher(permit, processes.watcher)
                status = 1
            else:
                status = processes.watcher.returncode
            if status:
                record = _permit_record(permit, processes.gui.pid, t0)
                closed_at = cancelled_at if cancelled_at is not None else (record['armed_ns'] / 1e9 if record is not None else t0)
                observed_close = (_close_status(watch_status, pid=processes.gui.pid,
                                                watcher_pid=processes.watcher.pid,
                                                session=record['session'], t0=t0)
                                  if record is not None else None)
                if observed_close is not None:
                    closed_at = min(cancelled_at, observed_close) if cancelled_at is not None else observed_close
                if (observed_close is not None
                        and _confirmed_after_exit(trace, trace_identity, permit, processes.gui.pid, t0, closed_at)):
                    status = 0
                else:
                    deliver_alarm(args.alarm, receipt)
            alarm_status = ('not_required' if status == 0 else 'delivered' if receipt.is_file()
                            else 'exhausted' if receipt.with_name(f'{receipt.name}.failed').is_file() else 'unconfirmed')
            print(json.dumps({'guarded_outcome': 'confirmed' if status == 0 else 'unconfirmed',
                              'alarm_delivery': alarm_status}), flush=True)
            processes.gui.wait()
            return status
        finally:
            if processes.watcher.stdin is not None:
                processes.watcher.stdin.close()


if __name__ == '__main__':
    sys.exit(main())
