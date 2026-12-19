import socket
import time

import pytest

from one_dragon.base.operation.guarded_watch import watch_channel


def run_watch(client, **kwargs):
    now = time.monotonic()
    return watch_channel(client, t0=now, arm_time=now, **kwargs)


def test_watch_rejects_input_before_start_and_closes():
    local, peer = socket.socketpair(); local.setblocking(False)
    try:
        peer.sendall(b'I')
        result = run_watch(local, startup=.1, duration=.1, ceiling=1)
        assert result.reason == 'invalid_protocol' and not result.started
        assert peer.recv(1) == b''
    finally: local.close(); peer.close()


def test_watch_start_then_deadline_closes_peer():
    local, peer = socket.socketpair(); local.setblocking(False)
    try:
        peer.sendall(b'SCII')
        result = run_watch(local, startup=.1, duration=.05, ceiling=1, commit_check=lambda: b'A')
        assert result.reason == 'deadline' and result.started and result.received == 4
        assert peer.recv(1) == b'A'
        assert peer.recv(1) == b''
    finally: local.close(); peer.close()


def test_watch_byte_limit_fails_closed():
    local, peer = socket.socketpair(); local.setblocking(False)
    try:
        peer.sendall(b'S' + b'I'*20)
        result = run_watch(local, startup=.1, duration=.2, ceiling=1, byte_limit=8)
        assert result.reason == 'byte_limit' and peer.recv(1) == b''
    finally: local.close(); peer.close()


def test_watch_rejects_bounds_over_limit():
    local, peer = socket.socketpair(); local.setblocking(False)
    try:
        with pytest.raises(ValueError): run_watch(local, duration=166)
        assert peer.recv(1) == b''
    finally: local.close(); peer.close()


def test_control_cancel_closes_channel_before_return():
    import os
    local, peer = socket.socketpair(); local.setblocking(False)
    read_fd, write_fd = os.pipe()
    try:
        peer.sendall(b'S'); os.write(write_fd, b'stop')
        now = time.monotonic()
        result = watch_channel(local, t0=now, arm_time=now, startup=1, duration=1, ceiling=2, control_fd=read_fd)
        assert result.reason == 'cancelled' and peer.recv(1) == b''
    finally:
        os.close(read_fd); os.close(write_fd); local.close(); peer.close()


def test_observer_loss_closes_channel():
    import os
    local, peer = socket.socketpair(); local.setblocking(False)
    read_fd, write_fd = os.pipe(); os.close(write_fd)
    try:
        now = time.monotonic()
        result = watch_channel(local, t0=now, arm_time=now, startup=1, duration=1, ceiling=2, control_fd=read_fd)
        assert result.reason == 'observer_lost' and peer.recv(1) == b''
    finally:
        os.close(read_fd); local.close(); peer.close()
