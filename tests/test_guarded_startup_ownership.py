"""Exercise exact startup ownership through admission and abort."""
from __future__ import annotations

from pathlib import Path
from threading import Event, Thread
from typing import Any

import pytest
from test_guarded_initializer_capability import Initializer

from one_dragon.base.operation.run_input_admission import RunInputRejected


def test_loss_after_initializer_closes_exact_new_helper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fixture = Initializer(tmp_path, monkeypatch, existing=False)
    initialize = fixture.controller.init_before_context_run
    def finish() -> bool:
        result = initialize()
        fixture.peer.close()
        return result
    monkeypatch.setattr(fixture.controller, 'init_before_context_run', finish)
    try:
        assert not fixture.start() and fixture.run.is_context_stop
        assert fixture.closed == [True] and not fixture.events
        assert fixture.controller._mac_virtual_hid_mouse is None
    finally:
        fixture.finish()


def test_other_callers_helper_is_not_owned_by_pending_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fixture = Initializer(tmp_path, monkeypatch, existing=False)
    original = fixture.controller._get_mac_virtual_hid_mouse
    threads = []
    def concurrent_lookup() -> Any:
        thread = Thread(target=original)
        threads.append(thread)
        thread.start()
        thread.join(2)
        assert not thread.is_alive()
        return original()
    monkeypatch.setattr(fixture.controller, '_get_mac_virtual_hid_mouse', concurrent_lookup)
    fixture.stage, fixture.kind = 'window', 'cancel'
    try:
        assert not fixture.start()
        assert fixture.closed == [] and fixture.controller._mac_virtual_hid_mouse is fixture.helper
    finally:
        fixture.finish()


@pytest.mark.parametrize('fails', [False, True])
def test_lookup_is_fenced_through_exact_abort_close(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: bool) -> None:
    fixture = Initializer(tmp_path, monkeypatch, existing=False)
    entered, proceed = Event(), Event()
    def close() -> None:
        entered.set()
        assert proceed.wait(3)
        if fails:
            raise TimeoutError('Fixture CLOSED missing')
    fixture.helper.close = close
    fixture.stage, fixture.kind = 'window', 'cancel'
    results = []
    worker = Thread(target=lambda: results.append(fixture.start()))
    worker.start()
    try:
        assert entered.wait(2)
        with pytest.raises(RunInputRejected):
            fixture.controller._get_mac_virtual_hid_mouse()
        proceed.set()
        worker.join(3)
        assert results == [False] and not fixture.events
        if fails:
            with pytest.raises(RunInputRejected):
                fixture.controller._get_mac_virtual_hid_mouse()
            assert fixture.controller._mac_virtual_hid_mouse is fixture.helper
        else:
            assert fixture.controller._mac_virtual_hid_mouse is None
    finally:
        proceed.set()
        worker.join(3)
        fixture.finish()


def test_ready_denial_retains_uncertain_helper_and_blocks_second_creation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from one_dragon.base.controller import macos_vhid, pc_controller_base

    fixture = Initializer(tmp_path, monkeypatch, existing=False)
    monkeypatch.setattr(pc_controller_base, 'MacVirtualHIDMouse', macos_vhid.MacVirtualHIDMouse)
    original = Path.is_file
    monkeypatch.setattr(Path, 'is_file', lambda path: True if path.name == 'vhid-click-client' else original(path))
    creations = []
    process = SimpleNamespace(poll=lambda: None, stdin=SimpleNamespace(write=lambda line: len(line), flush=lambda: None, close=lambda: None))
    monkeypatch.setattr(macos_vhid.subprocess, 'Popen', lambda *args, **kwargs: creations.append(True) or process)
    replies = [0]
    def read(self: Any, timeout: float) -> str:
        replies[0] += 1
        if replies[0] == 1:
            fixture.stage, fixture.kind = 'window', 'cancel'
            fixture.inject('window')
            return 'READY'
        raise TimeoutError('Fixture CLOSED missing; process still alive')
    monkeypatch.setattr(macos_vhid.MacVirtualHIDMouse, '_read_line', read)
    try:
        assert not fixture.start() and fixture.run.is_context_stop
        assert fixture.controller._mac_virtual_hid_mouse is not None
        with pytest.raises(RunInputRejected):
            fixture.controller._get_mac_virtual_hid_mouse()
        assert creations == [True] and not fixture.events and not fixture.calls
    finally:
        fixture.finish()
