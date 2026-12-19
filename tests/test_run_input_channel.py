import socket
from guarded_peer_fixture import acknowledged_fixture

from one_dragon.base.operation.run_input_admission import RunInputAdmission


def test_closed_channel_rejects_input_without_leaking_lease() -> None:
    local, peer = socket.socketpair()
    local.setblocking(False)
    owner = RunInputAdmission()
    token = owner.reserve_launch()
    try:
        assert token is not None and owner.bind_input_channel(token, local)
        assert owner.open_launch(token)
        peer.close()
        assert owner.acquire(token) is None
        cleanup = owner.close(token)
        assert cleanup is not None
        cleanup.finish()
        assert not owner.can_start()
        assert owner.unbind_input_channel(token)
        assert owner.can_start()
    finally:
        local.close(); peer.close()


def test_channel_keeps_preexisting_reservation_until_completion() -> None:
    local, peer = socket.socketpair()
    local.setblocking(False)
    owner = RunInputAdmission()
    token = owner.reserve_launch()
    try:
        assert token is not None and owner.bind_input_channel(token, local)
        assert owner.open_launch(token)
        assert owner.commit_input_channel(token, acknowledged_fixture()) and peer.recv(1) == b'C'
        lease = owner.acquire(token)
        assert lease is not None and peer.recv(1) == b'I'
        cleanup = owner.close(token)
        assert cleanup is not None
        cleanup.finish()
        assert not owner.unbind_input_channel(token)
        lease.release()
        assert owner.unbind_input_channel(token)
        assert owner.can_start()
    finally:
        local.close(); peer.close()


def test_channel_rejects_wrong_token_and_blocking_socket() -> None:
    local, peer = socket.socketpair()
    owner = RunInputAdmission()
    token = owner.reserve_launch()
    try:
        assert token is not None and not owner.bind_input_channel(token, local)
        local.setblocking(False)
        assert owner.bind_input_channel(token, local)
        assert not owner.bind_input_channel(token, local)
        assert owner.abort_launch(token)
        assert owner.can_start()
    finally:
        local.close(); peer.close()


def test_channel_retained_after_failed_cleanup() -> None:
    local, peer = socket.socketpair()
    local.setblocking(False)
    owner = RunInputAdmission()
    token = owner.reserve_launch()
    try:
        assert token is not None and owner.bind_input_channel(token, local)
        assert owner.open_launch(token)
        cleanup = owner.close(token)
        assert cleanup is not None
        cleanup.finish(failed=True)
        assert not owner.unbind_input_channel(token)
        assert not owner.can_start()
    finally:
        local.close(); peer.close()


def test_full_channel_fails_closed_without_sticky_failure() -> None:
    local, peer = socket.socketpair()
    local.setblocking(False)
    owner = RunInputAdmission()
    token = owner.reserve_launch()
    try:
        assert token is not None and owner.bind_input_channel(token, local)
        assert owner.open_launch(token)
        for _ in range(100000):
            lease = owner.acquire(token)
            if lease is None:
                break
            lease.release()
        else:
            raise AssertionError('Channel did not reach backpressure')
        assert not owner.failed(token)
        cleanup = owner.close(token)
        assert cleanup is not None
        cleanup.finish()
        assert owner.unbind_input_channel(token)
    finally:
        local.close(); peer.close()
