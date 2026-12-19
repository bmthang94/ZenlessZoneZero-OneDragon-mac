"""Exercise final managed submission and recovery provenance with fake I/O."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from guarded_peer_fixture import acknowledged_fixture
from test_guarded_review_regressions import entry_module
from test_run_input_boundary import mouse_with_fake_pipe
from test_run_input_managed_launch import make_controller

from one_dragon.base.controller import mac_game_window, pc_controller_base
from one_dragon.base.operation import run_input_admission
from one_dragon.base.operation.guarded_start import GuardedStartPermit
from one_dragon.base.operation.run_input_admission import (
    RunInputAdmission,
    RunInputRejected,
    bind_run_cleanup,
    bind_run_input,
)


def channel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, ...]:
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
    return owner, token, local, peer, cancel, now


@pytest.mark.parametrize('when', ['before_socket', 'during_socket'])
def test_final_helper_gate_observes_cancel_with_stalled_open_peer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str,
) -> None:
    owner, token, local, peer, cancel, _ = channel(tmp_path, monkeypatch)
    mouse, writes = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    with bind_run_input(owner, token):
        mouse.press()
    real_select = run_input_admission.select.select
    calls = []

    def observe(*args: Any) -> Any:
        if local in args[0]:
            calls.append('socket')
            if when == 'during_socket':
                cancel.touch()
        return real_select(*args)

    if when == 'before_socket':
        cancel.touch()
    monkeypatch.setattr(run_input_admission.select, 'select', observe)
    try:
        with bind_run_input(owner, token), pytest.raises(RunInputRejected):
            mouse._exchange_locked(mouse._process.stdin, 'click 1 20', 1)
        assert calls == (['socket'] if when == 'during_socket' else [])
        assert not mouse._pipe_retired
        assert owner.acquire(token) is None
        cleanup = owner.close(token)
        with bind_run_cleanup(cleanup):
            mouse.release()
        cleanup.finish()
        assert writes == ['press 1 0\n', 'release 1 0\n']
        assert owner.release_evidence(token, mouse)['acknowledged'] == 1
    finally:
        local.close()
        peer.close()


@pytest.mark.parametrize('action', ['lease', 'cursor', 'foreground'])
def test_channel_send_reaching_exact_cutoff_returns_lease_without_platform_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    owner, token, local, peer, _, now = channel(tmp_path, monkeypatch)

    class DelayedSend:
        def fileno(self) -> int:
            return local.fileno()

        def recv(self, *args: Any) -> bytes:
            return local.recv(*args)

        def send(self, data: bytes) -> int:
            sent = local.send(data)
            if data == b'I':
                now[0] = 280_000_000_000
            return sent

    owner._input_channel = (token, DelayedSend())
    writes = []
    controller, helper_writes = make_controller()
    controller._managed_run_input = (owner, token)
    controller.game_win = SimpleNamespace(active=lambda: writes.append('active'))
    monkeypatch.setattr(pc_controller_base.pyautogui, 'moveTo', lambda *args: writes.append('cursor'))
    try:
        with bind_run_input(owner, token):
            if action == 'lease':
                assert owner.acquire(token) is None
            else:
                with pytest.raises(RunInputRejected):
                    if action == 'cursor':
                        controller._move_cursor_owned(1, 2)
                    else:
                        controller._activate_owned()
        assert owner._pending == 0 and not writes and not helper_writes
    finally:
        local.close()
        peer.close()


@pytest.mark.parametrize('action', ['cursor', 'foreground'])
@pytest.mark.parametrize('loss', ['metadata', 'prepared'])
def test_platform_submission_rechecks_after_token_and_cursor_preparation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str, loss: str,
) -> None:
    owner, token, local, peer, cancel, _ = channel(tmp_path, monkeypatch)
    controller, helper_writes = make_controller()
    controller._managed_run_input = (owner, token)
    writes = []
    controller.game_win = SimpleNamespace(active=lambda: writes.append('active'))
    monkeypatch.setattr(pc_controller_base.pyautogui, 'moveTo', lambda *args: writes.append('cursor'))
    original = pc_controller_base.reserve_run_input

    @contextmanager
    def prepare() -> Any:
        with original() as lease:
            if loss == 'prepared':
                cancel.touch()
            else:
                exists = Path.exists
                def late_exists(path: Path) -> bool:
                    result = exists(path)
                    if path == cancel:
                        cancel.touch()
                    return result
                monkeypatch.setattr(Path, 'exists', late_exists)
            yield lease

    monkeypatch.setattr(pc_controller_base, 'reserve_run_input', prepare)
    try:
        with bind_run_input(owner, token), pytest.raises(RunInputRejected):
            if action == 'cursor':
                controller._move_cursor_owned(1, 2)
            else:
                controller._activate_owned()
        assert owner._pending == 0 and not writes and not helper_writes
    finally:
        local.close()
        peer.close()


@pytest.mark.parametrize('submission', ['unhide', 'options', 'activate', 'bundle', 'script', 'main', 'focused', 'raise'])
def test_each_foreground_platform_call_rechecks_after_its_preparation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, submission: str,
) -> None:
    owner, token, local, peer, cancel, _ = channel(tmp_path, monkeypatch)
    writes = []
    handle = mac_game_window.MacGameWindowHandle(34, os.getpid(), 'fake')

    def prepare(result: Any = None) -> Any:
        cancel.touch()
        return result

    app = SimpleNamespace(isHidden=lambda: prepare(submission == 'unhide'), unhide=lambda: writes.append('unhide'),
                          activateWithOptions_=lambda *args: False, activate=lambda: writes.append('activate'),
                          bundleURL=lambda: SimpleNamespace(path=lambda: prepare('/fake')))
    monkeypatch.setattr(mac_game_window, 'NSRunningApplication',
                        SimpleNamespace(runningApplicationWithProcessIdentifier_=lambda pid: app))
    monkeypatch.setattr(handle, '_wait_frontmost', lambda: False)
    monkeypatch.setattr(mac_game_window.subprocess, 'run', lambda *args, **kwargs: writes.append('subprocess'))
    window = object.__new__(mac_game_window.MacPcGameWindow)
    monkeypatch.setattr(type(window), 'window_rect', property(lambda self: object()))
    monkeypatch.setattr(window, '_find_ax_window', lambda *args: prepare(object()) if submission == 'main' else object())

    def attribute(*args: Any) -> int:
        writes.append(args[1])
        if submission == 'focused' and args[1] == 'AXMain' or submission == 'raise' and args[1] == 'AXFocused':
            cancel.touch()
        return 0

    monkeypatch.setattr(mac_game_window.AS, 'AXUIElementSetAttributeValue', attribute)
    monkeypatch.setattr(mac_game_window.AS, 'AXUIElementPerformAction', lambda *args: writes.append('AXRaise'))
    if submission == 'activate':
        app.isHidden = lambda: False
        app.activateWithOptions_ = lambda *args: prepare(False)
    if submission == 'script':
        cancel.touch()
    try:
        with bind_run_input(owner, token), pytest.raises(RunInputRejected):
            if submission in ('unhide', 'options', 'activate'):
                handle.activate()
            elif submission == 'bundle':
                handle._activate_via_bundle_url(app)
            elif submission == 'script':
                handle._activate_via_system_events()
            else:
                window._raise_game_window(handle)
        assert writes == (['AXMain'] if submission == 'focused' else ['AXMain', 'AXFocused'] if submission == 'raise' else [])
    finally:
        local.close()
        peer.close()


def test_admitted_native_exchange_stays_tracked_until_reply_after_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner, token, local, peer, cancel, _ = channel(tmp_path, monkeypatch)
    mouse, writes = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    original = mouse._process.stdin.write
    def submitted(line: str) -> int:
        cancel.touch()
        assert owner._pending > 0
        return original(line)
    mouse._process.stdin.write = submitted
    try:
        with bind_run_input(owner, token):
            mouse.click()
        assert writes == ['click 1 100\n'] and owner._pending == 0
        assert owner.acquire(token) is None
    finally:
        local.close()
        peer.close()


@pytest.mark.parametrize('status', ['valid', 'missing', 'malformed', 'unknown', 'invalid', 'wrong_session', 'wrong_watcher',
                                  'public', 'symlink', 'not_finite', 'future', 'pending_only'])
def test_parent_requires_private_exact_close_status_provenance(
    tmp_path: Path, status: str,
) -> None:
    entry = entry_module()
    path = tmp_path / 'status'
    state = {'version': 1, 'pid': 12, 'watcher_pid': 13, 'session_sha256': hashlib.sha256(b'fixture-session').hexdigest(),
             'closed_at': time.monotonic(), 'reason': 'observer_lost'}
    for key, value in {'unknown': ('reason', 'new'), 'invalid': ('reason', 'invalid_protocol'),
                       'wrong_session': ('session_sha256', 'other'), 'wrong_watcher': ('watcher_pid', 14),
                       'not_finite': ('closed_at', float('nan')), 'future': ('closed_at', time.monotonic() + 60)}.items():
        if status == key:
            state[value[0]] = value[1]
    if status != 'missing':
        path.write_text('{' if status == 'malformed' else json.dumps(state))
        path.chmod(0o644 if status == 'public' else 0o600)
    if status == 'pending_only':
        path.rename(path.with_suffix('.pending'))
    if status == 'symlink':
        path.rename(tmp_path / 'real')
        path.symlink_to(tmp_path / 'real')
    observed = entry._close_status(path, pid=12, watcher_pid=13, session='fixture-session', t0=0)
    assert (observed == state['closed_at']) if status == 'valid' else observed is None


@pytest.mark.parametrize('protocol', ['normal', 'duplicate', 'rename_fault', 'missing_status', 'malformed_status'])
def test_parent_recovery_uses_real_reader_status_with_otherwise_valid_seal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, protocol: str, capsys: Any,
) -> None:
    from threading import Thread

    from one_dragon.base.operation import guarded_watch_main
    from one_dragon.base.operation.guarded_trace_evidence import accepted, snapshot
    from zzz_od.auto_battle.managed_run_trace import ManagedRunIdentity, ManagedRunTrace

    entry = entry_module()
    monkeypatch.setattr(sys, 'argv', ['entry', '--cli', 'fake', '--alarm', 'fake'])
    alarms = []
    producer = None
    saved = {}
    monkeypatch.setattr(entry, 'deliver_alarm', lambda *args: alarms.append(True))
    real_replace = Path.replace
    def replace(path: Path, target: Path) -> Path:
        if protocol == 'rename_fault' and path.name == 'watch-status.pending':
            raise OSError('fake status publication failure')
        return real_replace(path, target)
    monkeypatch.setattr(Path, 'replace', replace)
    monkeypatch.setattr(guarded_watch_main, '_state', lambda *args: '2 button od-guarded-p3-start:' + 'a' * 32)

    def spawn(gui: Any, watch: Any, env: dict[str, str]) -> Any:
        nonlocal producer
        directory, trace_path = Path(env['OD_REMIELLE_START_DIRECTORY']), Path(env['OD_REMIELLE_GUARD_TRACE'])
        local, peer = socket.socketpair()
        read_control, write_control = os.pipe()
        monkeypatch.setenv('OD_REMIELLE_GUI_PID', str(os.getpid()))
        monkeypatch.setenv('OD_REMIELLE_WATCH_CHANNEL_FD', str(local.detach()))
        monkeypatch.setenv('OD_REMIELLE_WATCH_STATUS', env['OD_REMIELLE_WATCH_STATUS'])
        saved['trace'], saved['identity'], saved['t0'] = trace_path, snapshot(trace_path), time.monotonic()
        def dispatch(*args: Any, **kwargs: Any) -> Any:
            nonlocal producer
            arm = GuardedStartPermit.claim(directory, os.getpid())
            run = ManagedRunIdentity.create(1, time.time(), arm.session)
            trace = ManagedRunTrace(trace_path)
            trace.write('start', run, committed_ns=time.monotonic_ns())
            trace.write('stop_issued', run, stop_id='fixture', stop_generation=1, requested_ns=time.monotonic_ns())
            trace.write('stop_complete', run, stop_id='fixture', stop_generation=1, handoff='absent',
                        evidence_version=2, helper_ack='empty', physical_neutral='unverified',
                        releases={'required': 0, 'acknowledged': 0, 'complete': True, 'outcome': 'empty'})
            trace.close()
            stamp = json.loads(trace_path.read_text().splitlines()[0])['monotonic_ns']
            trace.finalize(run, stop_id='fixture', generation=1, input_commit=(stamp, arm.deadline_ns))
            def send() -> None:
                peer.settimeout(2)
                peer.sendall(b'SC')
                reply = b''
                while len(reply) < 66:
                    data = peer.recv(66 - len(reply))
                    if not data:
                        return
                    reply += data
                if protocol in ('duplicate', 'rename_fault'):
                    peer.sendall(b'C')
                peer.shutdown(socket.SHUT_WR)
            producer = Thread(target=send)
            producer.start()
            return SimpleNamespace(wait=lambda **kwargs: 0)
        monkeypatch.setattr(guarded_watch_main.subprocess, 'Popen', dispatch)
        try:
            positive = guarded_watch_main.run('fake', 34, directory, trace_path, saved['t0'], control_fd=read_control,
                                              startup=.5, duration=1, ceiling=2, grace=.2)
            assert positive is (protocol not in ('duplicate', 'rename_fault'))
            assert accepted(trace_path, saved['identity'], os.getpid(), saved['t0'], time.monotonic(), 3)
            status_path = Path(env['OD_REMIELLE_WATCH_STATUS'])
            if protocol == 'missing_status':
                status_path.unlink()
            elif protocol == 'malformed_status':
                status_path.write_text('{')
            # Deliberately exercise parent recovery even when the reader succeeded.
            return SimpleNamespace(gui=SimpleNamespace(pid=os.getpid(), wait=lambda: 0),
                                   watcher=SimpleNamespace(pid=os.getpid(), poll=lambda: 1, returncode=1, stdin=None))
        finally:
            if producer is not None:
                producer.join(2)
            peer.close()
            os.close(read_control)
            os.close(write_control)
    monkeypatch.setattr(entry, 'spawn_guarded_processes', spawn)
    assert entry.main() == (0 if protocol == 'normal' else 1)
    outcome = json.loads(capsys.readouterr().out)
    assert outcome['guarded_outcome'] == ('confirmed' if protocol == 'normal' else 'unconfirmed')
    assert bool(alarms) is (protocol != 'normal')


def test_forced_cancel_keeps_the_earlier_grace_anchor(monkeypatch: pytest.MonkeyPatch) -> None:
    entry = entry_module()
    now = [100.0]
    monkeypatch.setattr(entry, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr('one_dragon.base.operation.guarded_start.time',
                        SimpleNamespace(monotonic_ns=lambda: int(now[0] * 1e9)))
    read_control, write_control = os.pipe()
    os.write(write_control, b'stop')
    incoming = os.fdopen(read_control, 'rb', buffering=0)
    monkeypatch.setattr(entry.sys, 'stdin', incoming)
    monkeypatch.setattr(sys, 'argv', ['entry', '--cli', 'fake', '--alarm', 'fake'])
    monkeypatch.setattr(entry.select, 'select', lambda *args: ([incoming], [], []))
    watcher = SimpleNamespace(pid=42, stdin=None, returncode=None)
    watcher.poll = lambda: watcher.returncode
    watcher.wait = lambda **kwargs: watcher.returncode
    def spawn(gui: Any, watch: Any, env: dict[str, str]) -> Any:
        arm = GuardedStartPermit.arm(Path(env['OD_REMIELLE_START_DIRECTORY']), 12, 108_000_000_000, 'a' * 32)
        def terminate() -> None:
            now[0] = 102.0
            state = {'version': 1, 'pid': 12, 'watcher_pid': 42, 'session_sha256': hashlib.sha256(arm.session.encode()).hexdigest(),
                     'closed_at': 102.0, 'reason': 'observer_lost'}
            path = Path(env['OD_REMIELLE_WATCH_STATUS'])
            path.write_text(json.dumps(state))
            path.chmod(0o600)
            watcher.returncode = 1
        watcher.terminate = terminate
        return SimpleNamespace(gui=SimpleNamespace(pid=12, wait=lambda: 0), watcher=watcher)
    anchors = []
    monkeypatch.setattr(entry, 'spawn_guarded_processes', spawn)
    monkeypatch.setattr(entry, '_confirmed_after_exit', lambda *args: anchors.append(args[-1]) or False)
    monkeypatch.setattr(entry, 'deliver_alarm', lambda *args: None)
    try:
        assert entry.main() == 1
        assert anchors == [100.0]
    finally:
        incoming.close()
        os.close(write_control)
