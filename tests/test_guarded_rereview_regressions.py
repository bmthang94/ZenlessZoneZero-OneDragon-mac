"""Synchronize the remaining supervisory and terminal decision boundaries."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from concurrent.futures import Future
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from typing import Any

import pytest
from guarded_peer_fixture import acknowledged_fixture
from test_combo_observations import Session
from test_guarded_review_regressions import entry_module, managed
from test_guarded_start import permit
from test_run_input_boundary import mouse_with_fake_pipe
from test_run_input_managed_launch import prepare

from one_dragon.base.operation import (
    guarded_trace_evidence,
    run_input_admission,
    run_input_monitor,
)
from one_dragon.base.operation.guarded_start import (
    GuardedStartPermit,
    GuardedStartRejected,
    GuardedStartRequest,
)
from one_dragon.base.operation.guarded_trace_evidence import accepted, snapshot
from one_dragon.base.operation.run_input_admission import (
    RunInputAdmission,
    RunInputRejected,
    bind_run_cleanup,
    bind_run_input,
)
from one_dragon.base.operation.run_input_monitor import RunInputMonitor
from zzz_od.auto_battle.managed_run_trace import ManagedRunIdentity, ManagedRunTrace

pytest_plugins = ('test_combo_observations',)


def test_binding_request_latch_preserves_an_existing_token_fence() -> None:
    local, peer = socket.socketpair()
    local.setblocking(False)
    owner = RunInputAdmission()
    token = owner.reserve_launch()
    owner.fence(token)
    latch = Event()
    try:
        assert owner.bind_input_channel(token, local, stop_latch=latch)
        assert latch.is_set() and not owner.open_launch(token)
        assert owner.abort_launch(token)
    finally:
        local.close()
        peer.close()


@pytest.mark.parametrize('loss', ['hard', 'stop'])
def test_hard_gate_checks_time_after_capability_metadata_io(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, loss: str) -> None:
    now = [100_000_000_000]
    monkeypatch.setattr(run_input_admission, 'time', SimpleNamespace(monotonic_ns=lambda: now[0]))
    local, peer = socket.socketpair()
    local.setblocking(False)
    owner = RunInputAdmission()
    token = owner.reserve_launch()
    cancel = tmp_path / 'cancelled'
    assert owner.bind_input_channel(token, local, cancel_path=cancel, hard_deadline_ns=280_000_000_000)
    assert owner.open_launch(token) and owner.commit_input_channel(token, acknowledged_fixture())
    exists = Path.exists
    def delayed_exists(self: Path) -> bool:
        if self == cancel:
            if loss == 'hard':
                now[0] = 281_000_000_000
            else:
                owner.fence(token)
            return False
        return exists(self)
    monkeypatch.setattr(Path, 'exists', delayed_exists)
    try:
        assert owner.acquire(token) is None
        with pytest.raises(RunInputRejected):
            owner.guard_native_write(token)
    finally:
        local.close()
        peer.close()


@pytest.mark.parametrize('observer', ['cancel', 'eof'])
@pytest.mark.parametrize('started', [False, True])
@pytest.mark.parametrize('capability_failure', [False, True])
def test_parent_independently_cancels_a_stalled_watcher_with_real_channel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                        observer: str, started: bool, capability_failure: bool) -> None:
    entry = entry_module()
    local, peer = socket.socketpair()
    local.setblocking(False)
    owner = RunInputAdmission()
    token = owner.reserve_launch()
    mouse, writes = mouse_with_fake_pipe()
    control_read, control_write = os.pipe()
    if observer == 'cancel':
        os.write(control_write, b'cancel')
    os.close(control_write)
    incoming = os.fdopen(control_read, 'rb', buffering=0)
    monkeypatch.setattr(entry.sys, 'stdin', incoming)
    monkeypatch.setattr(sys, 'argv', ['entry', '--cli', 'fake', '--alarm', 'fake'])
    calls = []
    state: dict[str, Any] = {}
    touch = Path.touch
    def publish(self: Path, *args: Any, **kwargs: Any) -> None:
        if capability_failure and self.name == 'cancelled':
            raise OSError('fake cancellation publication failure')
        touch(self, *args, **kwargs)
    monkeypatch.setattr(Path, 'touch', publish)

    class Watcher:
        pid: int = os.getpid()
        stdin: Any = None
        returncode: int | None = None
        def poll(self) -> int | None:
            return self.returncode
        def terminate(self) -> None:
            calls.append(('terminate', time.monotonic()))
            assert (state['directory'] / 'cancelled').exists()
            assert owner.acquire(token) is None
            with pytest.raises(GuardedStartRejected):
                state['request'].check_live()
        def wait(self, **kwargs: Any) -> int:
            if self.returncode is None:
                raise subprocess.TimeoutExpired('fake stalled watcher', kwargs.get('timeout', 0))
            return self.returncode
        def kill(self) -> None:
            calls.append(('kill', time.monotonic()))
            peer.close()
            assert owner.acquire(token) is None
            self.returncode = -9

    def close_owner() -> None:
        if not started:
            assert owner.abort_launch(token)
            return
        cleanup = owner.close(token)
        with bind_run_cleanup(cleanup):
            mouse.release()
        cleanup.finish()

    monitor = RunInputMonitor(local, close_owner)

    def spawn(gui: Any, watch: Any, env: dict[str, str]) -> Any:
        directory = Path(env['OD_REMIELLE_START_DIRECTORY'])
        state['directory'] = directory
        arm = GuardedStartPermit.arm(directory, os.getpid(), time.monotonic_ns() + 7_000_000_000, 'a' * 32)
        state['request'] = GuardedStartRequest(GuardedStartPermit.claim(directory, os.getpid()))
        state['request'].channel = local
        assert owner.bind_input_channel(token, local, startup_deadline_ns=arm.deadline_ns,
                                        hard_deadline_ns=arm.hard_deadline_ns, cancel_path=directory / 'cancelled')
        if started:
            assert owner.open_launch(token)
            assert owner.commit_input_channel(token, acknowledged_fixture()) and peer.recv(1) == b'C'
            mouse.enroll_run_input(owner, token)
            with bind_run_input(owner, token):
                mouse.press()
        monitor.start()
        assert monitor.ready.result(timeout=1)
        state['spawned'] = time.monotonic()
        return SimpleNamespace(gui=SimpleNamespace(pid=os.getpid(), wait=lambda: monitor.done.result(timeout=3)),
                               watcher=Watcher())

    monkeypatch.setattr(entry, 'spawn_guarded_processes', spawn)
    alarms = []
    monkeypatch.setattr(entry, 'deliver_alarm', lambda *args: alarms.append(True))
    try:
        assert entry.main() != 0
        assert [call[0] for call in calls] == (['kill'] if capability_failure else ['terminate', 'kill'])
        assert calls[-1][1] - state['spawned'] < .5
        assert alarms and writes == (['press 1 0\n', 'release 1 0\n'] if started else [])
        with pytest.raises((GuardedStartRejected, OSError)):
            state['request'].check_live()
    finally:
        incoming.close()
        local.close()
        peer.close()


@pytest.mark.parametrize('loss', ['cancel', 'hard'])
def test_native_write_rechecks_absolute_capability_and_allows_owned_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                           loss: str) -> None:
    now = [100_000_000_000]
    monkeypatch.setattr(run_input_admission, 'time', SimpleNamespace(monotonic_ns=lambda: now[0]))
    local, peer = socket.socketpair()
    local.setblocking(False)
    owner = RunInputAdmission()
    token = owner.reserve_launch()
    cancel = tmp_path / 'cancelled'
    assert owner.bind_input_channel(token, local, startup_deadline_ns=108_000_000_000,
                                    hard_deadline_ns=280_000_000_000, cancel_path=cancel)
    assert owner.open_launch(token) and owner.commit_input_channel(token, acknowledged_fixture())
    mouse, writes = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    try:
        with bind_run_input(owner, token):
            mouse.press()
        lease = owner.acquire(token)
        assert lease is not None
        if loss == 'cancel':
            now[0] = 110_000_000_000
            cancel.touch()
        else:
            now[0] = 280_000_000_000
        assert owner.acquire(token) is None
        with bind_run_input(owner, token), pytest.raises(RunInputRejected):
            mouse._exchange_locked(mouse._process.stdin, 'click 1 20', 1)
        assert not mouse._pipe_retired
        cleanup = owner.close(token)
        with bind_run_cleanup(cleanup):
            mouse.release()
        cleanup.finish()
        lease.release()
        assert writes == ['press 1 0\n', 'release 1 0\n']
        assert owner.release_evidence(token, mouse)['complete']
    finally:
        local.close()
        peer.close()


@pytest.mark.parametrize('loss', ['deadline', 'eof', 'stop'])
def test_recorder_lock_cannot_hide_the_final_start_guard(session: Session, tmp_path: Path,
                                                       monkeypatch: pytest.MonkeyPatch, loss: str) -> None:
    directory, _ = permit(tmp_path)
    request = GuardedStartRequest(GuardedStartPermit.claim(directory, os.getpid()))
    request.channel, peer = socket.socketpair()
    request.channel.setblocking(False)
    request.permit.commit()
    _, writes, operator = prepare(session)
    owner = session.battle.input_admission
    token = owner.start()
    operator._managed_stop_token = token
    operator._managed_start_request = request
    operator._input_token = token
    recorder = operator.state_record_service
    original = recorder.invalidate_pending_updates
    entered = Event()
    def invalidate() -> None:
        entered.set()
        original()
    monkeypatch.setattr(recorder, 'invalidate_pending_updates', invalidate)
    recorder._write_lock.acquire()
    result = []
    previous_stop = operator._run_stop
    def start() -> None:
        try:
            result.append(operator.start_running_async(managed_token=token))
        except GuardedStartRejected:
            result.append(False)
    worker = Thread(target=start)
    worker.start()
    try:
        assert entered.wait(2)
        if loss == 'deadline':
            monkeypatch.setattr('one_dragon.base.operation.guarded_start.time',
                                SimpleNamespace(monotonic_ns=lambda: request.permit.deadline_ns + 1))
        elif loss == 'eof':
            peer.close()
        else:
            request.cancel()
    finally:
        recorder._write_lock.release()
        worker.join(3)
        operator._managed_stop_token = None
        request.channel.close()
        peer.close()
    assert not worker.is_alive() and result == [False] and not operator.is_running
    assert operator._run_stop is previous_stop and not writes


@pytest.mark.parametrize('failure', ['stalled', 'full', 'late_lock'])
def test_commit_is_not_authorized_by_a_buffered_c(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    local, peer = socket.socketpair()
    local.setblocking(False)
    owner = RunInputAdmission()
    token = owner.reserve_launch()
    now = [time.monotonic_ns()]
    cutoff = now[0] + 60_000_000
    assert owner.bind_input_channel(token, local, startup_deadline_ns=cutoff)
    assert owner.open_launch(token)
    acknowledgment: Future[bool] = Future()
    if failure == 'full':
        while True:
            try:
                local.send(b'x' * 4096)
            except BlockingIOError:
                break
        acknowledgment.set_result(True)
    if failure == 'late_lock':
        monkeypatch.setattr(run_input_admission, 'time', SimpleNamespace(monotonic_ns=lambda: now[0]))
        acknowledgment.set_result(True)
        entered = Event()
        result = []
        owner._lock.acquire()
        worker = Thread(target=lambda: (entered.set(), result.append(owner.commit_input_channel(token, acknowledgment))))
        worker.start()
        assert entered.wait(1)
        now[0] = cutoff + 1
        owner._lock.release()
        worker.join(1)
        assert result == [False]
    else:
        assert not owner.commit_input_channel(token, acknowledgment)
        if failure == 'stalled':
            assert peer.recv(1) == b'C'
            acknowledgment.set_result(True)
            assert not owner.commit_input_channel(token, acknowledgment)
    assert not owner._channel_ready and owner.acquire(token) is None
    local.close()
    peer.close()


def test_timely_ack_cannot_open_ready_after_final_admission_lock_contention(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [100_000_000_000]
    clock = SimpleNamespace(monotonic_ns=lambda: now[0])
    monkeypatch.setattr(run_input_admission, 'time', clock)
    monkeypatch.setattr(run_input_monitor, 'time', clock)
    local, peer = socket.socketpair()
    local.setblocking(False)
    owner = RunInputAdmission()
    token = owner.reserve_launch()
    assert owner.bind_input_channel(token, local, startup_deadline_ns=108_000_000_000)
    assert owner.open_launch(token)
    after_ack, proceed = Event(), Event()
    class PausedAck(Future[bool]):
        def result(self, timeout: float | None = None) -> bool:
            value = super().result(timeout)
            after_ack.set()
            assert proceed.wait(2)
            return value
    monitor = RunInputMonitor(local, lambda: owner.fence(token))
    monitor.commit_ack = PausedAck()
    monitor.expect_commit_ack(b'Aexact-one-shot\n', 108_000_000_000)
    monitor.start()
    result = []
    worker = Thread(target=lambda: result.append(owner.commit_input_channel(token, monitor.commit_ack)))
    worker.start()
    try:
        assert peer.recv(1) == b'C'
        peer.sendall(b'Aexact-one-shot\n')
        assert after_ack.wait(1)
        owner._lock.acquire()
        now[0] = 109_000_000_000
        proceed.set()
        owner._lock.release()
        worker.join(2)
        assert not worker.is_alive() and result == [False]
        assert not owner._channel_ready and owner.acquire(token) is None
    finally:
        proceed.set()
        monitor.stop()
        monitor.done.result(timeout=2)
        local.close()
        peer.close()


@pytest.mark.parametrize('bad_ack', ['wrong_identity', 'late'])
def test_monitor_requires_exact_timely_one_shot_peer_ack(monkeypatch: pytest.MonkeyPatch, bad_ack: str) -> None:
    now = [100_000_000_000]
    clock = SimpleNamespace(monotonic_ns=lambda: now[0])
    monkeypatch.setattr(run_input_admission, 'time', clock)
    monkeypatch.setattr(run_input_monitor, 'time', clock)
    local, peer = socket.socketpair()
    local.setblocking(False)
    owner = RunInputAdmission()
    token = owner.reserve_launch()
    assert owner.bind_input_channel(token, local, startup_deadline_ns=108_000_000_000)
    assert owner.open_launch(token)
    monitor = RunInputMonitor(local, lambda: owner.fence(token))
    monitor.expect_commit_ack(b'Aexact-owned-run\n', 108_000_000_000)
    monitor.start()
    result = []
    worker = Thread(target=lambda: result.append(owner.commit_input_channel(token, monitor.commit_ack)))
    worker.start()
    try:
        assert peer.recv(1) == b'C'
        if bad_ack == 'late':
            now[0] = 109_000_000_000
        peer.sendall(b'Xwrong-run\n' if bad_ack == 'wrong_identity' else b'Aexact-owned-run\n')
        worker.join(2)
        assert not worker.is_alive() and result == [False] and not owner._channel_ready
        assert owner.acquire(token) is None
        with pytest.raises(RuntimeError):
            monitor.done.result(timeout=2)
    finally:
        monitor.stop()
        local.close()
        peer.close()


@pytest.mark.parametrize('duplicate', ['inline', 'after_ack'])
def test_invalid_commit_protocol_overrides_otherwise_valid_finalized_proof(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                        duplicate: str) -> None:
    from one_dragon.base.operation import guarded_watch_main
    directory = tmp_path / 'permit'
    directory.mkdir(mode=0o700)
    path = tmp_path / 'trace'
    path.touch(mode=0o600)
    trace_identity = snapshot(path)
    local, peer = socket.socketpair()
    monkeypatch.setenv('OD_REMIELLE_GUI_PID', str(os.getpid()))
    monkeypatch.setenv('OD_REMIELLE_WATCH_CHANNEL_FD', str(local.detach()))
    monkeypatch.setenv('OD_REMIELLE_WATCH_STATUS', str(tmp_path / 'status'))
    read_control, write_control = os.pipe()
    monkeypatch.setattr(guarded_watch_main, '_state', lambda *args: '2 button od-guarded-p3-start:' + 'a' * 32)
    producer = None
    def dispatch(*args: Any, **kwargs: Any) -> Any:
        nonlocal producer
        arm = GuardedStartPermit.claim(directory, os.getpid())
        identity = ManagedRunIdentity.create(1, time.time(), arm.session)
        trace = ManagedRunTrace(path)
        trace.write('start', identity, committed_ns=time.monotonic_ns())
        trace.write('stop_issued', identity, stop_id='fake', stop_generation=1, requested_ns=time.monotonic_ns())
        trace.write('stop_complete', identity, stop_id='fake', stop_generation=1, handoff='absent',
                    evidence_version=2, helper_ack='empty', physical_neutral='unverified',
                    releases={'required': 0, 'acknowledged': 0, 'complete': True, 'outcome': 'empty'})
        trace.close()
        start_stamp = json.loads(path.read_text().splitlines()[0])['monotonic_ns']
        trace.finalize(identity, stop_id='fake', generation=1, input_commit=(start_stamp, arm.deadline_ns))
        if duplicate == 'inline':
            peer.sendall(b'SCC')
        else:
            def second_commit() -> None:
                peer.settimeout(1)
                peer.sendall(b'SC')
                data = b''
                while len(data) < 66:
                    part = peer.recv(66 - len(data))
                    if not part:
                        return
                    data += part
                peer.sendall(b'C')
            producer = Thread(target=second_commit, daemon=True)
            producer.start()
        return SimpleNamespace(wait=lambda **kwargs: 0)
    monkeypatch.setattr(guarded_watch_main.subprocess, 'Popen', dispatch)
    t0 = time.monotonic()
    try:
        assert not guarded_watch_main.run('fake', 34, directory, path, t0, control_fd=read_control,
                                          startup=.5, duration=1, ceiling=2, grace=.1)
        assert json.loads((tmp_path / 'status').read_text())['reason'] == 'invalid_protocol'
        assert accepted(path, trace_identity, os.getpid(), t0, time.monotonic(), 3)
    finally:
        if producer is not None:
            producer.join(2)
        peer.close()
        os.close(read_control)
        os.close(write_control)


def test_seal_writer_uses_one_pinned_bounded_trace_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from zzz_od.auto_battle import managed_run_trace
    path = tmp_path / 'trace'
    path.touch(mode=0o600)
    trace = ManagedRunTrace(path)
    trace.close()
    identity = ManagedRunIdentity.create(1, 1.0)
    read = os.read
    sizes = []
    def grown(fd: int, size: int) -> bytes:
        sizes.append(size)
        with path.open('ab') as stream:
            stream.write(b'x' * 1048577)
        return read(fd, size)
    monkeypatch.setattr(managed_run_trace.os, 'read', grown)
    with pytest.raises(RuntimeError, match='byte bound'):
        trace.finalize(identity, stop_id='fake', generation=1)
    assert sizes == [1048577]
    assert not path.with_name(path.name + '.finalized').exists()


@pytest.mark.parametrize('failure', ['success', 'failed', 'timeout'])
def test_shutdown_requested_after_publication_is_included_in_seal(session: Session, tmp_path: Path,
                                                                monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    failed = failure != 'success'
    battle, operator, request, peer, run, writes, path = managed(session, tmp_path)
    battle.resume_auto_battle()
    controller = battle.ctx.controller
    controller.btn_controller = SimpleNamespace(reset=lambda: None)
    controller.screenshot_controller = SimpleNamespace(cleanup=lambda: None)
    entered, seal_proceed, closing, close_proceed = Event(), Event(), Event(), Event()
    finalize = ManagedRunTrace.finalize
    def delayed(self: ManagedRunTrace, *args: Any, **kwargs: Any) -> None:
        entered.set()
        assert seal_proceed.wait(3)
        finalize(self, *args, **kwargs)
    def close() -> None:
        closing.set()
        assert close_proceed.wait(3)
        if failure == 'timeout':
            raise TimeoutError('fake requested shutdown timeout')
        if failure == 'failed':
            raise RuntimeError('fake requested shutdown failure')
    monkeypatch.setattr(ManagedRunTrace, 'finalize', delayed)
    controller._mac_virtual_hid_mouse.close = close
    trigger = time.monotonic()
    battle.stop_auto_battle()
    try:
        assert entered.wait(2)
        assert controller.cleanup_after_app_shutdown() is False
        seal_proceed.set()
        assert closing.wait(2)
        assert not battle._managed_drain_future.done()
        assert controller._mac_virtual_hid_lock.acquire(blocking=False)
        controller._mac_virtual_hid_lock.release()
        assert not accepted(path, (*snapshot(path)[:2], 0), os.getpid(), trigger - 1, trigger, 3)
        with pytest.raises(RunInputRejected):
            controller._get_mac_virtual_hid_mouse()
    finally:
        seal_proceed.set()
        close_proceed.set()
    assert battle._managed_drain_future.result(timeout=3) is not failed
    assert path.with_name(path.name + '.finalized').exists() is not failed
    peer.close()
    run._executor.shutdown(wait=True)


def test_parent_reports_exhausted_alarm_delivery_before_gui_exit(monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    entry = entry_module()
    reported = []
    def wait_gui() -> int:
        reported.append(json.loads(capsys.readouterr().out.strip()))
        return 0
    def exhausted(command: str, receipt: Path) -> bool:
        receipt.with_name(receipt.name + '.failed').write_text('delivery_failed_after_2_attempts\n')
        return False
    monkeypatch.setattr(entry, 'spawn_guarded_processes', lambda *args: SimpleNamespace(
        gui=SimpleNamespace(pid=12, wait=wait_gui),
        watcher=SimpleNamespace(stdin=None, returncode=1, poll=lambda: 1)))
    monkeypatch.setattr(entry, 'deliver_alarm', exhausted)
    monkeypatch.setattr(sys, 'argv', ['entry', '--cli', 'fake', '--alarm', 'fake'])
    assert entry.main() == 1
    assert reported == [{'guarded_outcome': 'unconfirmed', 'alarm_delivery': 'exhausted'}]


@pytest.mark.parametrize('delay', ['sync', 'validation', 'already_late', 'parent_after_validation'])
def test_only_proof_observed_within_grace_can_be_positive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delay: str) -> None:
    from zzz_od.auto_battle import managed_run_trace
    now = [100.0]
    monkeypatch.setattr(managed_run_trace, 'time', SimpleNamespace(monotonic_ns=lambda: int(now[0] * 1e9)))
    monkeypatch.setattr(guarded_trace_evidence, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    path = tmp_path / 'trace'
    path.touch(mode=0o600)
    identity = snapshot(path)
    run = ManagedRunIdentity.create(1, 1.0, 'fake-session')
    trace = ManagedRunTrace(path)
    trace.write('start', run, committed_ns=int(now[0] * 1e9))
    now[0] = 101.0
    trace.write('stop_issued', run, stop_id='fake-stop', stop_generation=1, requested_ns=int(now[0] * 1e9))
    trace.write('stop_complete', run, stop_id='fake-stop', stop_generation=1, handoff='absent', evidence_version=2,
                helper_ack='empty', physical_neutral='unverified',
                releases={'required': 0, 'acknowledged': 0, 'complete': True, 'outcome': 'empty'})
    trace.close()
    now[0] = 102.0
    if delay == 'sync':
        monkeypatch.setattr(managed_run_trace.os, 'fsync', lambda fd: now.__setitem__(0, 105.0))
    trace.finalize(run, stop_id='fake-stop', generation=1, input_commit=(100_000_000_000, 107_000_000_000))
    if delay != 'sync':
        assert accepted(path, identity, os.getpid(), 99, 101, 3)
    if delay == 'validation':
        read = guarded_trace_evidence._read_rows
        def delayed_read(*args: Any) -> Any:
            rows = read(*args)
            if str(args[0]).endswith('.finalized'):
                now[0] = 105.0
            return rows
        monkeypatch.setattr(guarded_trace_evidence, '_read_rows', delayed_read)
    elif delay == 'already_late':
        now[0] = 105.0
    if delay == 'parent_after_validation':
        directory = tmp_path / 'permit'
        directory.mkdir(mode=0o700)
        arm = directory / 'arm'
        arm.touch(mode=0o600)
        arm.write_text(json.dumps({'pid': os.getpid(), 'armed_ns': 99_000_000_000,
                                   'deadline_ns': 107_000_000_000, 'hard_deadline_ns': 279_000_000_000,
                                   'session': 'fake-session'}))
        entry = entry_module()
        monkeypatch.setattr(entry, 'time', SimpleNamespace(monotonic=lambda: now[0]))
        def late_result(*args: Any) -> bool:
            result = accepted(*args)
            assert result
            now[0] = 105.0
            return result
        monkeypatch.setattr(entry, 'accepted', late_result)
        assert not entry._confirmed_after_exit(path, identity, directory, os.getpid(), 98, 101)
    else:
        assert not accepted(path, identity, os.getpid(), 99, 101, 3)
