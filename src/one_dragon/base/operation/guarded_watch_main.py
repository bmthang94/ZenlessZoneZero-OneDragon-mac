"""Run the managed channel watcher for one explicitly spawned GUI."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import select
import socket
import subprocess
import sys
import time
from pathlib import Path

from one_dragon.base.operation.guarded_alarm import deliver_alarm
from one_dragon.base.operation.guarded_start import GuardedStartPermit
from one_dragon.base.operation.guarded_trace_evidence import (
    accepted,
    commit_ack,
    snapshot,
    start_identity,
)
from one_dragon.base.operation.guarded_watch import watch_channel


def _bounded_output(args: list[str], timeout: float) -> str:
    deadline = time.monotonic() + timeout
    process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, close_fds=True)
    data = bytearray()
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
                raise TimeoutError('AX state read expired')
            chunk = os.read(process.stdout.fileno(), min(4096, 65537 - len(data)))
            data.extend(chunk)
            if len(data) > 65536:
                raise ValueError('AX state exceeds the byte bound')
            if not chunk:
                process.wait(timeout=max(.001, deadline - time.monotonic()))
                if process.returncode != 0:
                    raise ValueError('AX state process failed')
                return data.decode('utf-8')
    finally:
        process.stdout.close()
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=.1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def _snapshot(cli: str, pid: int, window: int | None, timeout: float) -> dict:
    args = [cli, 'computer', 'get-app-state', '--app', f'pid:{pid}', '--no-screenshot', '--json']
    if window is not None:
        args.extend(['--window-id', str(window)])
    data = json.loads(_bounded_output(args, timeout))
    view = data['result']['snapshot']
    actual = view['window']['id']
    if (data.get('ok') is not True or type(view['app']['pid']) is not int or view['app']['pid'] != pid
            or type(actual) is not int or actual <= 0 or (window is not None and actual != window)):
        raise ValueError('Managed window identity does not match')
    return view


def _state(cli: str, pid: int, window: int, timeout: float) -> str:
    return _snapshot(cli, pid, window, timeout)['treeText']


def _start_control(contents: str) -> tuple[str, str] | None:
    matches = re.findall(r'^\s*(\d+) button od-guarded-p3-start:([a-f0-9]{32})\s*$', contents, re.M)
    return matches[0] if len(matches) == 1 else None


def run(cli: str, window: int | None, directory: Path, trace: Path, t0: float,
        *, startup: float = 8, duration: float = 165, ceiling: float = 705,
        grace: float = 3, control_fd: int = 0) -> bool:
    pid = int(os.environ['OD_REMIELLE_GUI_PID'])
    fd = int(os.environ['OD_REMIELLE_WATCH_CHANNEL_FD'])
    channel = socket.socket(fileno=fd)
    channel.setblocking(False)
    dispatched = None
    dispatch_process = None
    try:
        if (pid <= 0 or (window is not None and window <= 0) or not 0 < startup <= 8 or not 0 < duration <= 165
                or not 0 < ceiling <= 705 or not 0 < grace <= 3 or time.monotonic() >= t0 + ceiling):
            return False
        trace_identity = snapshot(str(trace))
        # Wait for the explicitly spawned GUI without busy polling.
        while True:
            remaining = t0 + ceiling - time.monotonic()
            if remaining <= 0:
                return False
            if select.select([control_fd], [], [], 0)[0]:
                return False
            try:
                if window is None:
                    window = _snapshot(cli, pid, None, min(1, remaining))['window']['id']
                contents = _state(cli, pid, window, min(1, remaining))
                target = _start_control(contents)
                if target is not None:
                    break
            except (OSError, ValueError, KeyError, subprocess.SubprocessError):
                pass
            ready, _, _ = select.select([control_fd], [], [], min(.2, max(0, t0 + ceiling - time.monotonic())))
            if ready:
                return False
        arm_time = time.monotonic()
        if select.select([control_fd], [], [], 0)[0]:
            return False
        element, marker = target
        permit = GuardedStartPermit.arm(directory, pid, int(min(arm_time + startup, t0 + ceiling)*1e9), marker,
                                        hard_deadline_ns=int(min(arm_time + 180, t0 + ceiling)*1e9))
        # Recheck the same capability immediately before the single dispatch.
        if _start_control(_state(cli, pid, window, min(1, max(.001, t0 + ceiling - time.monotonic())))) != target:
            return False
        if (time.monotonic() >= min(arm_time + startup, t0 + ceiling)
                or select.select([control_fd], [], [], 0)[0]):
            return False
        dispatched = time.monotonic()
        args = [cli, 'computer', 'click', '--app', f'pid:{pid}', '--window-id', str(window),
                '--element-index', element, '--no-screenshot', '--json']
        dispatch_process = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
        def commit_check() -> bytes | None:
            identity = start_identity(str(trace), trace_identity, pid, dispatched,
                                      min(arm_time + startup, t0 + ceiling), permit.session)
            return commit_ack(identity) if identity is not None else None

        def record_close(closed_at: float, reason: str) -> None:
            status_path = os.environ.get('OD_REMIELLE_WATCH_STATUS')
            if status_path:
                path = Path(status_path)
                pending = path.with_suffix('.pending')
                fd = os.open(pending, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                with os.fdopen(fd, 'w', encoding='ascii') as stream:
                    stream.write(json.dumps({'version': 1, 'pid': pid, 'watcher_pid': os.getpid(),
                                             'session_sha256': hashlib.sha256(permit.session.encode()).hexdigest(),
                                             'closed_at': closed_at, 'reason': reason}))
                    stream.flush()
                    os.fsync(stream.fileno())
                pending.replace(path)

        result = watch_channel(channel, t0=t0, arm_time=arm_time, startup=startup,
                               duration=duration, ceiling=ceiling, control_fd=control_fd,
                               commit_check=commit_check, on_close=record_close)
        # The channel is already closed here; no AX response is used as Stop proof.
        if not result.started or result.reason in ('invalid_protocol', 'invalid_commit', 'byte_limit', 'channel_error', 'start_timeout'):
            return False
        until = result.closed_at + grace
        while time.monotonic() < until:
            run_id = start_identity(str(trace), trace_identity, pid, dispatched,
                                    min(arm_time + startup, t0 + ceiling), permit.session)
            if run_id is not None and accepted(str(trace), trace_identity, pid, arm_time,
                                               result.closed_at, grace, run_id):
                return time.monotonic() < until
            time.sleep(min(.05, max(0, until-time.monotonic())))
        return False
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return False
    finally:
        channel.close()
        if dispatch_process is not None:
            try:
                dispatch_process.wait(timeout=.01)
            except subprocess.TimeoutExpired:
                dispatch_process.terminate()
                try:
                    dispatch_process.wait(timeout=.2)
                except subprocess.TimeoutExpired:
                    dispatch_process.kill()
                    dispatch_process.wait()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--cli', required=True)
    parser.add_argument('--window', type=int)
    parser.add_argument('--directory', type=Path, required=True)
    parser.add_argument('--trace', type=Path, required=True)
    parser.add_argument('--t0', type=float, required=True)
    parser.add_argument('--alarm', required=True)
    parser.add_argument('--alarm-receipt', type=Path, required=True)
    args = parser.parse_args()
    try:
        confirmed = run(args.cli, args.window, args.directory, args.trace, args.t0)
    except Exception:
        confirmed = False
    if not confirmed:
        deliver_alarm(args.alarm, args.alarm_receipt)
    return 0 if confirmed else 1


if __name__ == '__main__':
    sys.exit(main())
