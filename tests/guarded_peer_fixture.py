"""Supply the exact commit acknowledgment for isolated managed-runtime fixtures."""

from __future__ import annotations

import json
import socket
import time
from concurrent.futures import Future
from pathlib import Path
from threading import Thread

from one_dragon.base.operation.guarded_start import GuardedStartRequest
from one_dragon.base.operation.guarded_trace_evidence import commit_ack


def acknowledged_fixture() -> Future[bool]:
    acknowledgment: Future[bool] = Future()
    acknowledgment.set_result(True)
    return acknowledgment


def acknowledge_fixture_peer(request: GuardedStartRequest, trace: Path, peer: socket.socket | None = None) -> None:
    peer = getattr(request, 'test_peer', None) if peer is None else peer
    if peer is None:
        return

    def acknowledge() -> None:
        while time.monotonic_ns() < request.permit.deadline_ns:
            try:
                data = peer.recv(128, socket.MSG_PEEK | socket.MSG_DONTWAIT)
                if not data:
                    return
                if b'C' in data:
                    row = json.loads(trace.read_text().splitlines()[0])
                    identity = tuple(row[key] for key in (
                        'pid', 'run_id', 'generation', 'session_started', 'started_ns', 'start_permit_session'))
                    peer.sendall(commit_ack(identity))
                    return
            except BlockingIOError:
                pass
            except (OSError, ValueError, IndexError):
                return
            time.sleep(.002)

    Thread(target=acknowledge, daemon=True, name='fake-guarded-commit-peer').start()
