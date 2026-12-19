import socket
from guarded_peer_fixture import acknowledged_fixture
import threading

from one_dragon.base.operation.run_input_admission import RunInputAdmission
from one_dragon.base.operation.run_input_monitor import RunInputMonitor


def test_eof_closes_exact_owner_before_cleanup_without_waiting_for_worker() -> None:
    local, peer = socket.socketpair(); local.setblocking(False)
    owner = RunInputAdmission(); token = owner.reserve_launch()
    assert token is not None and owner.bind_input_channel(token, local) and owner.open_launch(token)
    assert owner.commit_input_channel(token, acknowledged_fixture()) and peer.recv(1) == b'C'
    lease = owner.acquire(token); assert lease is not None and peer.recv(1) == b'I'
    started = threading.Event(); release = threading.Event(); calls = []
    def cleanup():
        ticket = owner.close(token)
        calls.append(ticket); started.set(); assert release.wait(3); ticket.finish()
    monitor = RunInputMonitor(local, cleanup)
    try:
        monitor.start(); assert monitor.ready.result(timeout=2)
        peer.close(); assert started.wait(2)
        assert owner.acquire(token) is None and not monitor.done.done()
        release.set(); assert monitor.done.result(timeout=2)
        assert not owner.unbind_input_channel(token)
        lease.release(); assert owner.unbind_input_channel(token)
        assert len(calls) == 1
    finally:
        release.set(); local.close(); peer.close()


def test_eof_before_open_aborts_pending_owner() -> None:
    local, peer = socket.socketpair(); local.setblocking(False)
    owner = RunInputAdmission(); token = owner.reserve_launch()
    assert token is not None and owner.bind_input_channel(token, local)
    calls = []
    def abort():
        calls.append(owner.abort_launch(token))
    monitor = RunInputMonitor(local, abort)
    try:
        monitor.start(); assert monitor.ready.result(timeout=2)
        peer.close(); assert monitor.done.result(timeout=2)
        assert calls == [True] and not owner.open_launch(token) and owner.can_start()
    finally:
        local.close(); peer.close()


def test_monitor_is_independent_of_saturated_battle_executor() -> None:
    from zzz_od.auto_battle.auto_battle_context import _battle_state_check_executor

    local, peer = socket.socketpair(); local.setblocking(False)
    barrier = threading.Barrier(17); release = threading.Event(); closed = threading.Event()
    def hung() -> None:
        barrier.wait(timeout=3); release.wait(timeout=3)
    workers = [_battle_state_check_executor.submit(hung) for _ in range(16)]
    monitor = RunInputMonitor(local, closed.set)
    try:
        barrier.wait(timeout=3)
        monitor.start(); assert monitor.ready.result(timeout=2)
        peer.close(); assert closed.wait(2) and monitor.done.result(timeout=2)
        assert not any(worker.done() for worker in workers)
    finally:
        release.set()
        for worker in workers:
            worker.result(timeout=3)
        local.close(); peer.close()


def test_monitor_failure_still_invokes_close_callback() -> None:
    local, peer = socket.socketpair(); local.setblocking(False)
    calls = []
    monitor = RunInputMonitor(local, lambda: calls.append('close'))
    try:
        monitor.start(); assert monitor.ready.result(timeout=2)
        peer.send(b'unexpected')
        try:
            monitor.done.result(timeout=2)
        except RuntimeError:
            pass
        else:
            raise AssertionError('Unexpected channel data was not rejected')
        assert calls == ['close']
    finally:
        local.close(); peer.close()


def test_monitor_start_failure_invokes_fail_closed_callback(monkeypatch) -> None:
    local, peer = socket.socketpair(); local.setblocking(False)
    calls = []
    monitor = RunInputMonitor(local, lambda: calls.append('close'))
    def fail(): raise RuntimeError('thread start failed')
    monkeypatch.setattr(monitor._thread, 'start', fail)
    try:
        try:
            monitor.start()
        except RuntimeError:
            pass
        else:
            raise AssertionError('Monitor startup unexpectedly succeeded')
        assert calls == ['close'] and monitor.ready.done() and monitor.done.done()
    finally:
        local.close(); peer.close()


pytest_plugins = ('test_combo_observations',)


def test_eof_calls_existing_managed_stop_for_exact_operator(session) -> None:
    from test_run_input_managed_launch import prepare

    controller, writes, op = prepare(session)
    battle = session.battle
    battle.resume_auto_battle()
    token = op._input_token
    assert op.is_running and token is not None
    local, peer = socket.socketpair(); local.setblocking(False)
    monitor = RunInputMonitor(local, lambda: battle._stop_managed_operator(op, token))
    try:
        monitor.start(); assert monitor.ready.result(timeout=2)
        peer.close(); assert monitor.done.result(timeout=2)
        battle._managed_cleanup_future.result(timeout=3)
        assert not op.is_running and not battle.input_admission.is_open(token)
        assert not writes
    finally:
        local.close(); peer.close()
