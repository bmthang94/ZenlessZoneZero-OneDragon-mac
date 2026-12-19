"""Exercise the independent review boundaries without desktop or native input."""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from typing import Any

import pytest
from guarded_peer_fixture import acknowledge_fixture_peer
from test_combo_observations import Session
from test_guarded_start import permit
from test_run_input_managed_launch import prepare

from one_dragon.base.conditional_operation.operator import ConditionalOperator
from one_dragon.base.controller import macos_vhid
from one_dragon.base.operation.application.application_run_context import (
    ApplicationRunContext,
)
from one_dragon.base.operation.guarded_start import (
    GuardedStartPermit,
    GuardedStartRejected,
    GuardedStartRequest,
)
from one_dragon.base.operation.guarded_trace_evidence import (
    snapshot,
)
from one_dragon.base.operation.guarded_watch import watch_channel
from one_dragon.base.operation.one_dragon_context import OneDragonContext
from one_dragon.base.operation.run_input_admission import (
    RunInputRejected,
    bind_run_input,
)
from one_dragon_qt.view.app_run_interface import AppRunInterface, AppRunner
from zzz_od.auto_battle import auto_battle_context
from zzz_od.auto_battle.managed_run_trace import ManagedRunIdentity, ManagedRunTrace
from zzz_od.gui.view.battle_assistant.battle_assistant_interface import (
    BattleAssistantInterface,
)

pytest_plugins = ('test_combo_observations',)


def entry_module() -> Any:
    path = Path(__file__).resolve().parents[1] / 'tools/macos/remielle_guarded.py'
    spec = importlib.util.spec_from_file_location('guarded_review_entry', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def managed(session: Session, tmp_path: Path) -> Any:
    directory, arm = permit(tmp_path)
    request = GuardedStartRequest(GuardedStartPermit.claim(directory, os.getpid()))
    request.channel, peer = socket.socketpair()
    request.channel.setblocking(False)
    request.channel_identity = (arm.pid, arm.session)
    controller, writes, operator = prepare(session)
    battle = session.battle
    run = ApplicationRunContext(battle.ctx)
    battle.ctx.run_context = run
    assert run.register_guarded_start(request)
    path = tmp_path / 'trace'
    path.touch(mode=0o600)
    trace = ManagedRunTrace(path)
    battle._managed_scope_owner = SimpleNamespace(_managed_start_request=request, _managed_trace=trace,
                                                 _managed_finished=False)
    battle._managed_run_context = run
    battle._managed_trace = trace
    acknowledge_fixture_peer(request, path, peer)
    return battle, operator, request, peer, run, writes, path


@pytest.mark.parametrize('app', ['dodge_assistant', 'auto_battle', 'another_app'])
def test_guarded_environment_never_starts_generic_same_label_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, app: str) -> None:
    monkeypatch.setenv('OD_REMIELLE_GUARDED_RUN', '1')
    queued = []
    runner = SimpleNamespace(isRunning=lambda: False, start=lambda: queued.append(True))
    view = SimpleNamespace(app_id=app, app_runner=runner)
    AppRunInterface.run_app(view)
    assert not queued


def test_selection_identity_changes_reject_queued_runner_before_initialization(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory, arm = permit(tmp_path)
    monkeypatch.setenv('OD_REMIELLE_GUARDED_RUN', '1')
    monkeypatch.setenv('OD_REMIELLE_START_DIRECTORY', str(directory))
    local, peer = socket.socketpair()
    monkeypatch.setenv('OD_REMIELLE_CHANNEL_FD', str(local.detach()))
    calls = []
    selection = ('Scope', object())
    ready = (selection, 'a' * 32)
    battle = SimpleNamespace(_verified_selection=selection, _verified_guarded_selection=ready)
    ctx = SimpleNamespace(auto_battle_context=battle, current_instance_idx=0,
                          battle_assistant_config=SimpleNamespace(auto_battle_config='Scope', use_merged_file=False),
                          controller=SimpleNamespace(init_before_context_run=lambda: calls.append('init')))
    ctx.run_context = ApplicationRunContext(ctx)
    runner = AppRunner(ctx)
    runner.start = lambda: calls.append('queued')
    view = SimpleNamespace(ctx=ctx, app_id='auto_battle', app_runner=runner,
                           _guarded_page_active=True, _guarded_epoch=1)
    view.guarded_target = lambda: BattleAssistantInterface.guarded_target(view)
    try:
        AppRunInterface.run_app(view)
        assert calls == ['queued']
        ctx.battle_assistant_config.auto_battle_config = 'Changed'
        runner.run()
        assert calls == ['queued'] and not ctx.run_context.is_context_running
    finally:
        peer.close()
        ctx.run_context._executor.shutdown(wait=True)


def test_arm_survives_all_permit_renames_and_recovers_exact_positive_proof(tmp_path: Path) -> None:
    entry = entry_module()
    directory, arm = permit(tmp_path)
    request = GuardedStartPermit.claim(directory, os.getpid())
    request.begin_initialization()
    request.commit()
    record = entry._permit_record(directory, os.getpid(), arm.armed_ns / 1e9 - .01)
    assert record is not None and record['armed_ns'] == arm.armed_ns
    path = tmp_path / 'trace'
    path.touch(mode=0o600)
    identity = snapshot(path)
    run = ManagedRunIdentity.create(1, time.time(), arm.session)
    trace = ManagedRunTrace(path)
    trace.write('start', run, committed_ns=time.monotonic_ns())
    trace.write('stop_issued', run, stop_id='fake-stop', stop_generation=1, requested_ns=time.monotonic_ns())
    trace.write('stop_complete', run, stop_id='fake-stop', stop_generation=1, handoff='absent',
                evidence_version=2, helper_ack='empty', physical_neutral='unverified',
                releases={'required': 0, 'acknowledged': 0, 'complete': True, 'outcome': 'empty'})
    trace.close()
    trigger = time.monotonic()
    assert not entry._confirmed_after_exit(path, identity, directory, os.getpid(), arm.armed_ns / 1e9 - .01,
                                           trigger - 4)
    start_stamp = json.loads(path.read_text().splitlines()[0])['monotonic_ns']
    trace.finalize(run, stop_id='fake-stop', generation=1, input_commit=(start_stamp, request.deadline_ns))
    assert entry._confirmed_after_exit(path, identity, directory, os.getpid(), arm.armed_ns / 1e9 - .01, trigger)
    assert not entry._confirmed_after_exit(path, identity, directory, os.getpid(), arm.armed_ns / 1e9 - .01, trigger - 4)
    (directory / 'arm').unlink()
    assert not entry._confirmed_after_exit(path, identity, directory, os.getpid(), arm.armed_ns / 1e9 - .01, trigger)


def test_parent_enforces_hard_bound_when_both_permit_renames_happen_between_polls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = entry_module()
    now = [100.0]
    monkeypatch.setattr(entry, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr('one_dragon.base.operation.guarded_start.time',
                        SimpleNamespace(monotonic_ns=lambda: int(now[0] * 1e9)))
    watcher = SimpleNamespace(pid=13, stdin=None, returncode=None)
    watcher.poll = lambda: watcher.returncode
    watcher.terminate = lambda: setattr(watcher, 'returncode', -15)
    watcher.wait = lambda **kwargs: watcher.returncode
    alarm_at = []

    def spawn(gui: Any, watch: Any, env: Any) -> Any:
        directory = Path(env['OD_REMIELLE_START_DIRECTORY'])
        arm = GuardedStartPermit.arm(directory, 12, 108_000_000_000, 'a' * 32)
        claim = GuardedStartPermit.claim(directory, 12)
        claim.begin_initialization()
        claim.commit()
        assert not (directory / 'permit').exists() and (directory / 'arm').stat().st_ino == arm.permit_inode
        return SimpleNamespace(gui=SimpleNamespace(pid=12, wait=lambda: 0), watcher=watcher)

    def wait(*args: Any) -> Any:
        now[0] += .1
        return [], [], []

    monkeypatch.setattr(entry, 'spawn_guarded_processes', spawn)
    monkeypatch.setattr(entry.select, 'select', wait)
    monkeypatch.setattr(entry, '_confirmed_after_exit', lambda *args: False)
    monkeypatch.setattr(entry, 'deliver_alarm', lambda *args: alarm_at.append(now[0]))
    monkeypatch.setattr(sys, 'argv', ['entry', '--cli', 'fake', '--alarm', 'fake'])
    assert entry.main() == 1
    assert alarm_at and 280 <= alarm_at[0] < 280.2


@pytest.mark.parametrize('iteration', range(8))
def test_eof_before_initialization_needs_no_file_revoke(tmp_path: Path, iteration: int) -> None:
    directory, _ = permit(tmp_path)
    request = GuardedStartRequest(GuardedStartPermit.claim(directory, os.getpid()))
    request.channel, peer = socket.socketpair()
    request.channel.setblocking(False)
    peer.close()
    calls = []
    run = ApplicationRunContext(SimpleNamespace(controller=SimpleNamespace(init_before_context_run=lambda: calls.append(True))))
    try:
        assert not run.start_running(request)
        assert not calls and run.is_context_stop
    finally:
        request.channel.close()
        run._executor.shutdown(wait=True)


@pytest.mark.parametrize('loss', ['eof', 'deadline', 'stop'])
def test_eof_at_final_operator_lock_cannot_start_while_monitor_waits(session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, loss: str) -> None:
    battle, operator, request, peer, run, writes, path = managed(session, tmp_path)
    entered = Event()
    original = ConditionalOperator.start_running_async

    def start(self) -> Any:
        entered.set()
        return original(self)

    monkeypatch.setattr(ConditionalOperator, 'start_running_async', start)
    operator._task_lock.acquire()
    errors = []

    def launch() -> Any:
        try:
            battle.resume_auto_battle()
        except GuardedStartRejected:
            errors.append('closed')

    worker = Thread(target=launch)
    worker.start()
    try:
        assert entered.wait(2)
        if loss == 'eof':
            peer.close()
        elif loss == 'deadline':
            monkeypatch.setattr('one_dragon.base.operation.guarded_start.time',
                                SimpleNamespace(monotonic_ns=lambda: request.permit.deadline_ns + 1))
        else:
            run.stop_running()
    finally:
        operator._task_lock.release()
        worker.join(3)
        run._executor.shutdown(wait=True)
        peer.close()
    assert not worker.is_alive() and errors == ['closed']
    assert not operator.is_running and not writes and not path.with_name('trace.finalized').exists()


def test_admission_marker_does_not_replace_startup_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from one_dragon.base.operation import guarded_watch
    local, peer = socket.socketpair()
    local.setblocking(False)
    peer.sendall(b'S')
    now = [100.0]
    durations = []
    monkeypatch.setattr(guarded_watch, 'time', SimpleNamespace(monotonic=lambda: now[0]))

    def wait(sources: Any, *args: Any) -> Any:
        duration = args[-1]
        durations.append(duration)
        if len(durations) == 1:
            return [local], [], []
        now[0] += duration
        return [], [], []

    monkeypatch.setattr(guarded_watch.select, 'select', wait)
    try:
        result = watch_channel(local, t0=100, arm_time=100)
        assert result.reason == 'start_timeout' and not result.started
        assert durations == [8, 8]
    finally:
        local.close()
        peer.close()


@pytest.mark.parametrize('traffic', [b'SC', b'SI', b'SCC'])
def test_pending_or_replayed_channel_traffic_cannot_establish_commit(traffic: bytes) -> None:
    local, peer = socket.socketpair()
    local.setblocking(False)
    peer.sendall(traffic)
    now = time.monotonic()
    try:
        result = watch_channel(local, t0=now, arm_time=now, startup=.05, duration=.1,
                               ceiling=1, commit_check=lambda: False)
        assert not result.started and result.reason == 'invalid_commit'
    finally:
        local.close()
        peer.close()


def test_stable_ax_identity_ignores_localized_labels_and_custom_hotkeys() -> None:
    names = []
    view = SimpleNamespace(guarded_target=lambda: ('a' * 32, lambda: None),
                           ctx=SimpleNamespace(run_context=SimpleNamespace(is_context_stop=True),
                                               key_start_running='f7', key_stop_running='f8'),
                           start_btn=SimpleNamespace(setAccessibleName=names.append))
    AppRunInterface._refresh_guarded_identity(view)
    assert names == ['od-guarded-p3-start:' + 'a' * 32]


@pytest.mark.parametrize('contents', ['2 button Start F9', '2 button 开始 F7', '',
                                     '2 button od-guarded-p3-start:' + 'a' * 32 + '\n3 button od-guarded-p3-start:' + 'b' * 32])
def test_watcher_refuses_missing_or_ambiguous_guarded_marker(contents: str) -> None:
    from one_dragon.base.operation.guarded_watch_main import _start_control
    assert _start_control(contents) is None
    assert _start_control('2 button od-guarded-p3-start:' + 'a' * 32) == ('2', 'a' * 32)


def test_lost_ax_dispatch_and_failed_file_revoke_cannot_initialize_queued_runner(tmp_path: Path,
                                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    from one_dragon.base.operation import guarded_watch_main
    directory = tmp_path / 'permit'
    directory.mkdir(mode=0o700)
    path = tmp_path / 'trace'
    path.touch(mode=0o600)
    watch, peer = socket.socketpair()
    control_read, control_write = os.pipe()
    monkeypatch.setenv('OD_REMIELLE_GUI_PID', str(os.getpid()))
    monkeypatch.setenv('OD_REMIELLE_WATCH_CHANNEL_FD', str(watch.detach()))
    monkeypatch.setenv('OD_REMIELLE_GUARDED_RUN', '1')
    monkeypatch.setattr(guarded_watch_main, '_state', lambda *args: '2 button od-guarded-p3-start:' + 'a' * 32)

    def lost(*args: Any, **kwargs: Any) -> Any:
        raise OSError('fake lost AX dispatch')

    monkeypatch.setattr(guarded_watch_main.subprocess, 'Popen', lost)
    try:
        assert not guarded_watch_main.run('fake', 34, directory, path, time.monotonic(), control_fd=control_read)
        claim = GuardedStartPermit.claim(directory, os.getpid())
        monkeypatch.setattr(GuardedStartPermit, 'revoke', lost)
        with pytest.raises(OSError):
            claim.revoke()
        request = GuardedStartRequest(claim)
        request.channel = peer
        peer.setblocking(False)
        request.target_check = lambda: None
        calls = []
        ctx = SimpleNamespace(current_instance_idx=0, controller=SimpleNamespace(init_before_context_run=lambda: calls.append('init')))
        ctx.run_context = ApplicationRunContext(ctx)
        ctx.run_context.run_application = lambda **kwargs: calls.append('application')
        runner = AppRunner(ctx)
        runner.app_id = 'auto_battle'
        runner.guarded_start = request
        runner.run()
        assert not calls and ctx.run_context.is_context_stop
        ctx.run_context._executor.shutdown(wait=True)
    finally:
        peer.close()
        os.close(control_read)
        os.close(control_write)


def test_unmanaged_operator_restart_ignores_an_old_guarded_request(session: Session) -> None:
    _, _, operator = prepare(session)
    checked = []
    operator._managed_start_request = SimpleNamespace(check_final_start=lambda: checked.append(True))
    operator._managed_stop_token = None
    try:
        assert operator.start_running_async()
        assert not checked and operator.is_running
    finally:
        operator.stop_running()


def test_alarm_retry_has_a_bounded_budget_and_observable_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from subprocess import CalledProcessError

    from one_dragon.base.operation import guarded_alarm
    calls = []
    receipt = tmp_path / 'receipt'

    def failed(argv: Any, **kwargs: Any) -> Any:
        calls.append(kwargs['timeout'])
        raise CalledProcessError(1, 'fake')

    monkeypatch.setattr(guarded_alarm.subprocess, 'run', failed)
    assert not guarded_alarm.deliver_alarm('fake', receipt)
    assert calls == [1, 1] and not receipt.exists()
    assert receipt.with_name('receipt.failed').read_text() == 'delivery_failed_after_2_attempts\n'


def test_ax_output_is_byte_bounded_before_json_decode() -> None:
    from one_dragon.base.operation.guarded_watch_main import _bounded_output
    with pytest.raises(ValueError, match='byte bound'):
        _bounded_output([sys.executable, '-c', 'import sys; sys.stdout.write("x"*70000)'], 2)


@pytest.mark.parametrize('handler', ['f10', 'ax'])
def test_ui_stop_fences_and_releases_with_all_battle_workers_occupied(session: Session, tmp_path: Path,
                                                                   monkeypatch: pytest.MonkeyPatch, handler: str) -> None:
    battle, operator, request, peer, run, writes, path = managed(session, tmp_path)
    battle.resume_auto_battle()
    mouse = battle.ctx.controller._mac_virtual_hid_mouse
    assert battle.input_admission._revoked[operator._input_token] is request.stopped
    with bind_run_input(battle.input_admission, operator._input_token):
        mouse.press()
    battle.stop_context = mouse.release
    release = Event()
    entered = [Event(), Event()]
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(lambda event=e: (event.set(), release.wait(4))) for e in entered]
        assert all(event.wait(2) for event in entered)
        monkeypatch.setattr(auto_battle_context, '_battle_state_check_executor', pool)
        try:
            start = time.monotonic()
            if handler == 'ax':
                AppRunInterface._on_stop_clicked(SimpleNamespace(ctx=battle.ctx))
            else:
                keyboard = SimpleNamespace(key_start_running='f9', key_stop_running='f10', run_context=run,
                                           dispatch_event=lambda *args: None)
                OneDragonContext._on_key_press(keyboard, 'f10')
            assert time.monotonic() - start < .5
            assert battle.input_admission.acquire(operator._input_token) is None
            with bind_run_input(battle.input_admission, operator._input_token), pytest.raises(RunInputRejected):
                mouse.click()
            deadline = time.monotonic() + 3
            while not hasattr(battle, '_managed_cleanup_future') and time.monotonic() < deadline:
                time.sleep(.005)
            battle._managed_cleanup_future.result(timeout=3)
            assert battle._managed_drain_future.result(timeout=3)
            assert writes == ['press 1 0\n', 'release 1 0\n']
        finally:
            release.set()
            for future in futures:
                future.result(timeout=3)
            peer.close()
            run._executor.shutdown(wait=True)


@pytest.mark.parametrize('wake', ['readiness', 'final_byte'])
def test_real_reader_rejects_late_ok_and_never_mints_release_ack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wake: str) -> None:
    from test_run_input_boundary import mouse_with_fake_pipe

    from one_dragon.base.operation.run_input_admission import (
        RunInputAdmission,
        bind_run_cleanup,
    )
    mouse, writes = mouse_with_fake_pipe()
    owner = RunInputAdmission()
    token = owner.start()
    mouse.enroll_run_input(owner, token)
    with bind_run_input(owner, token):
        mouse.press()
    cleanup = owner.close(token)
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b'OK\n')
    now = [0.0]

    class Ready:
        def __enter__(self) -> Any:
            return self
        def __exit__(self, *args: Any) -> Any:
            pass
        def register(self, *args: Any) -> Any:
            pass
        def select(self, timeout: Any) -> Any:
            if wake == 'readiness':
                now[0] = 10
            return [True]

    read = os.read
    def late_read(fd: Any, size: Any) -> Any:
        result = read(fd, size)
        if result == b'\n':
            now[0] = 10
        return result

    monkeypatch.setattr(macos_vhid, 'monotonic', lambda: now[0])
    monkeypatch.setattr(macos_vhid.selectors, 'DefaultSelector', Ready)
    monkeypatch.setattr(macos_vhid.os, 'read', late_read)
    mouse._process.stdout = os.fdopen(read_fd, 'rb', buffering=0)
    mouse._read_line = lambda timeout: macos_vhid.MacVirtualHIDMouse._read_line(mouse, 1)
    try:
        with bind_run_cleanup(cleanup), pytest.raises(TimeoutError):
            mouse.release()
        cleanup.finish()
        assert owner.release_evidence(token, mouse)['acknowledged'] == 0
        assert mouse._pipe_retired and owner.start() is None
        assert owner.acquire(token) is None
        with bind_run_input(owner, token), pytest.raises(RuntimeError, match='retired'):
            mouse.click()
        assert writes == ['press 1 0\n', 'release 1 0\n']
    finally:
        mouse._process.stdout.close()
        os.close(write_fd)
