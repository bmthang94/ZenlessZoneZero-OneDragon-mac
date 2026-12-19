"""Run the pending application initializer with fake foreground and helper APIs."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from typing import Any

import pytest
from test_guarded_review_regressions import entry_module

from one_dragon.base.controller import mac_game_window, macos_vhid, pc_controller_base
from one_dragon.base.geometry.rectangle import Rect
from one_dragon.base.operation import guarded_start, run_input_admission
from one_dragon.base.operation.application.application_run_context import (
    ApplicationRunContext,
)
from one_dragon.base.operation.guarded_start import (
    GuardedStartPermit,
    GuardedStartRejected,
    GuardedStartRequest,
)
from zzz_od.controller.zzz_pc_controller import ZPcController


class Initializer:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, guarded: bool = True,
                 existing: bool = True) -> None:
        self.now = [100_000_000_000]
        monkeypatch.setattr(guarded_start, 'time', SimpleNamespace(monotonic_ns=lambda: self.now[0]))
        directory = tmp_path / 'permit'
        directory.mkdir(mode=0o700)
        self.arm = GuardedStartPermit.arm(directory, os.getpid(), 108_000_000_000, 'a' * 32)
        self.request = GuardedStartRequest(GuardedStartPermit.claim(directory, os.getpid()))
        self.local, self.peer = socket.socketpair()
        self.local.setblocking(False)
        self.request.channel = self.local
        self.request.target_check = self.target
        self.target_live = True
        self.lost = False
        self.stage = ''
        self.kind = ''
        self.calls: list[str] = []
        self.after_loss: list[str] = []
        self.events: list[Any] = []
        self.closed: list[bool] = []
        self.cleanup_fails = False
        self.helper = SimpleNamespace(is_running=lambda: True, close=self.close_helper)
        controller = object.__new__(ZPcController)
        self.controller = controller
        controller._mac_virtual_hid_lock = Lock()
        controller._mac_virtual_hid_closed = False
        controller._mac_virtual_hid_pinned = False
        controller._mac_virtual_hid_mouse = self.helper if existing else None
        controller._managed_run_input = None
        controller.keyboard_controller = object()
        controller.game_config = SimpleNamespace(get_action_keys=lambda: {})
        controller.screenshot_method = 'fixture'
        controller.screenshot_controller = SimpleNamespace(init_screenshot=lambda *args: None)
        window = mac_game_window.MacPcGameWindow()
        handle = mac_game_window.MacGameWindowHandle(34, os.getpid(), 'fixture')
        controller.game_win = window
        window._win = handle
        window._window_id = 34
        monkeypatch.setattr(window, 'init_win', lambda: self.inject('window'))
        monkeypatch.setattr(window, '_find_ax_window', lambda *args: self.prepare('ax_find', object()))
        monkeypatch.setattr(type(window), 'is_win_valid', property(lambda self: True))
        monkeypatch.setattr(type(window), 'is_win_active', property(lambda self: False))
        monkeypatch.setattr(type(window), 'window_rect', property(lambda self: Rect(0, 0, 100, 100)))
        monkeypatch.setattr(handle, '_wait_frontmost', lambda: self.stage.startswith('ax_') or self.stage == '')
        monkeypatch.setattr(handle, '_is_frontmost', lambda: True)
        app = SimpleNamespace(isHidden=lambda: self.prepare('hidden', True), unhide=lambda: self.api('unhide'),
                              activateWithOptions_=lambda *args: self.api('options') or self.stage.startswith('ax_') or self.stage == '',
                              activate=lambda: self.api('activate') or False,
                              bundleURL=lambda: self.prepare('bundle_missing', None) if self.stage == 'bundle_missing'
                              else SimpleNamespace(path=lambda: self.prepare('bundle_path', '/fixture')))
        monkeypatch.setattr(mac_game_window, 'NSRunningApplication',
                            SimpleNamespace(runningApplicationWithProcessIdentifier_=lambda pid: self.prepare('lookup', app)))
        monkeypatch.setattr(mac_game_window.AS, 'AXUIElementSetAttributeValue',
                            lambda _, name, value: self.api('ax_main' if name == 'AXMain' else 'ax_focused') or 0)
        monkeypatch.setattr(mac_game_window.AS, 'AXUIElementPerformAction', lambda *args: self.api('ax_raise') or 0)
        monkeypatch.setattr(mac_game_window.subprocess, 'run',
                            lambda args, **kwargs: self.api('open' if args[0].endswith('/open') else 'script')
                            or SimpleNamespace(returncode=1, stderr='fixture'))
        monkeypatch.setattr(pc_controller_base, 'MacVirtualHIDMouse', lambda: self.prepare('helper', self.helper))
        if guarded:
            monkeypatch.setenv('OD_REMIELLE_GUARDED_RUN', '1')
        else:
            monkeypatch.delenv('OD_REMIELLE_GUARDED_RUN', raising=False)
        self.run = ApplicationRunContext(SimpleNamespace(controller=controller))
        self.run.event_bus.dispatch_event = lambda *args: self.events.append(args)
        self.guarded = guarded
        if guarded:
            assert self.run.register_guarded_start(self.request)

    def target(self) -> None:
        if not self.target_live:
            raise GuardedStartRejected('Fixture selection changed')

    def inject(self, stage: str) -> None:
        if stage != self.stage:
            return
        self.lost = True
        if self.kind == 'eof':
            self.peer.close()
        elif self.kind == 'cancel':
            (self.arm.directory / 'cancelled').touch()
        elif self.kind == 'stop':
            self.request.cancel()
        elif self.kind == 'expiry':
            self.now[0] = self.arm.deadline_ns
        elif self.kind == 'target':
            self.target_live = False

    def prepare(self, stage: str, result: Any) -> Any:
        self.inject(stage)
        return result

    def api(self, name: str) -> None:
        if self.lost:
            self.after_loss.append(name)
        self.calls.append(name)
        self.inject(name)

    def close_helper(self) -> None:
        assert self.controller._mac_virtual_hid_lock.acquire(blocking=False)
        self.controller._mac_virtual_hid_lock.release()
        self.closed.append(True)
        if self.cleanup_fails:
            raise TimeoutError('Fixture helper close timeout')

    def start(self) -> bool:
        return self.run.start_running(self.request) if self.guarded else self.run.start_running()

    def finish(self) -> None:
        self.local.close()
        self.peer.close()
        self.run._executor.shutdown(wait=True)


@pytest.mark.parametrize('kind', ['eof', 'cancel', 'stop', 'expiry', 'target'])
@pytest.mark.parametrize('stage', ['window', 'lookup', 'hidden', 'unhide', 'options', 'activate', 'bundle_path', 'bundle_missing', 'open',
                                 'ax_find', 'ax_main', 'ax_focused'])
def test_pending_entry_denies_foreground_submissions_after_preparation_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str, kind: str,
) -> None:
    fixture = Initializer(tmp_path, monkeypatch)
    fixture.stage, fixture.kind = stage, kind
    try:
        assert not fixture.start()
        assert fixture.lost and not fixture.after_loss
        assert fixture.run.is_context_stop and not fixture.events
        assert fixture.controller._managed_run_input is None and not fixture.closed
        assert not run_input_admission.pending_start_guard_active()
        run_input_admission.guard_bound_native_write()
    finally:
        fixture.finish()


@pytest.mark.parametrize('guarded', [True, False])
@pytest.mark.parametrize('existing', [True, False])
def test_actual_pending_and_default_initializer_keep_normal_positive_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guarded: bool, existing: bool,
) -> None:
    fixture = Initializer(tmp_path, monkeypatch, guarded=guarded, existing=existing)
    try:
        assert fixture.start() and fixture.run.is_context_running
        assert len(fixture.events) == 1 and not fixture.closed
        assert fixture.calls == ['unhide', 'options', 'ax_main', 'ax_focused', 'ax_raise']
        assert fixture.controller._managed_run_input is None
        assert not run_input_admission.pending_start_guard_active()
        if guarded:
            assert (fixture.arm.directory / 'initializing').is_file()
            assert not (fixture.arm.directory / 'committed').exists()
    finally:
        fixture.finish()


@pytest.mark.parametrize('stage', ['helper', 'window'])
@pytest.mark.parametrize('cleanup_fails', [False, True])
def test_denied_initializer_closes_only_its_new_helper_outside_lifecycle_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str, cleanup_fails: bool,
) -> None:
    fixture = Initializer(tmp_path, monkeypatch, existing=False)
    fixture.stage, fixture.kind, fixture.cleanup_fails = stage, 'cancel', cleanup_fails
    try:
        assert not fixture.start() and fixture.run.is_context_stop
        assert not fixture.after_loss and not fixture.events and fixture.closed == [True]
        assert fixture.controller._mac_virtual_hid_mouse is (fixture.helper if cleanup_fails else None)
        assert getattr(fixture.controller, '_publication_quarantined', False) is cleanup_fails
    finally:
        fixture.finish()


@pytest.mark.parametrize('loss', ['prelaunch', 'ready'])
def test_real_helper_preparation_uses_pending_capability_and_existing_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, loss: str,
) -> None:
    fixture = Initializer(tmp_path, monkeypatch, existing=False)
    monkeypatch.setattr(pc_controller_base, 'MacVirtualHIDMouse', macos_vhid.MacVirtualHIDMouse)
    calls = []
    def path_ready(path: Path) -> bool:
        if loss == 'prelaunch':
            fixture.stage, fixture.kind = 'lookup', 'cancel'
            fixture.inject('lookup')
        return True
    monkeypatch.setattr(Path, 'is_file', path_ready)
    process = SimpleNamespace(poll=lambda: None, wait=lambda **kwargs: 0, stdout=None,
                              stdin=SimpleNamespace(write=lambda line: calls.append('quit') or len(line),
                                                    flush=lambda: None, close=lambda: None))
    monkeypatch.setattr(macos_vhid.subprocess, 'Popen', lambda *args, **kwargs: calls.append('spawn') or process)
    replies = iter(['READY', 'CLOSED'])
    def reply(self: Any, timeout: float) -> str:
        value = next(replies)
        if value == 'READY' and loss == 'ready':
            fixture.stage, fixture.kind = 'lookup', 'cancel'
            fixture.inject('lookup')
        return value
    monkeypatch.setattr(macos_vhid.MacVirtualHIDMouse, '_read_line', reply)
    try:
        assert not fixture.start() and fixture.run.is_context_stop and not fixture.events
        assert calls == ([] if loss == 'prelaunch' else ['spawn', 'quit'])
        assert fixture.controller._mac_virtual_hid_mouse is None and not fixture.calls
    finally:
        fixture.finish()


def test_private_fifo_without_writer_cannot_block_parent_status(tmp_path: Path) -> None:
    path = tmp_path / 'status'
    os.mkfifo(path, 0o600)
    entry_path = Path(entry_module().__file__)
    script = """import importlib.util,sys
from pathlib import Path
spec=importlib.util.spec_from_file_location('entry',sys.argv[1])
entry=importlib.util.module_from_spec(spec);spec.loader.exec_module(entry)
assert entry._close_status(Path(sys.argv[2]),pid=12,watcher_pid=13,session='fixture',t0=0) is None
"""
    started = time.monotonic()
    result = subprocess.run([sys.executable, '-c', script, str(entry_path), str(path)],
                            capture_output=True, timeout=1.5, check=False)
    assert result.returncode == 0 and time.monotonic() - started < 1.5


def test_denied_initializer_owns_a_replacement_for_an_already_dead_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = Initializer(tmp_path, monkeypatch)
    previous = SimpleNamespace(is_running=lambda: False, close=lambda: fixture.closed.append(False))
    fixture.controller._mac_virtual_hid_mouse = previous
    fixture.stage, fixture.kind = 'window', 'cancel'
    try:
        assert not fixture.start() and fixture.run.is_context_stop
        assert fixture.closed == [False, True] and not fixture.after_loss
        assert fixture.controller._mac_virtual_hid_mouse is None
    finally:
        fixture.finish()
