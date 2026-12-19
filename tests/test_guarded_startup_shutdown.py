"""Check pending Start against controller retirement with fake APIs."""
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace

import pytest
from test_guarded_initializer_capability import Initializer

from one_dragon.base.operation.run_input_admission import (
    RunInputAdmission,
    RunInputRejected,
)


@pytest.mark.parametrize('stage', ['window', 'after_initializer'])
def test_shutdown_fences_pending_start_and_closes_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    fixture = Initializer(tmp_path, monkeypatch, existing=False)
    entered, proceed = Event(), Event()
    fixture.controller.keyboard_controller = SimpleNamespace(reset=lambda: None)
    fixture.controller.screenshot_controller.cleanup = lambda: None
    if stage == 'window':
        monkeypatch.setattr(fixture.controller.game_win, 'init_win', lambda: (entered.set(), proceed.wait(3)))
    else:
        original = fixture.controller.init_before_context_run
        def initialize() -> bool:
            result = original()
            entered.set()
            assert proceed.wait(3)
            return result
        monkeypatch.setattr(fixture.controller, 'init_before_context_run', initialize)
    results = []
    worker = Thread(target=lambda: results.append(fixture.start()))
    worker.start()
    try:
        assert entered.wait(2)
        before = list(fixture.calls)
        assert fixture.controller.cleanup_after_app_shutdown() is False
        proceed.set()
        worker.join(3)
        assert results == [False] and fixture.run.is_context_stop and not fixture.events
        assert fixture.calls == before and fixture.closed == [True]
        assert fixture.controller._shutdown_complete
    finally:
        proceed.set()
        worker.join(3)
        fixture.finish()


def test_registration_refuses_exact_startup_reservation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fixture = Initializer(tmp_path, monkeypatch, existing=False)
    entered, proceed = Event(), Event()
    def close() -> None:
        entered.set()
        assert proceed.wait(3)
    fixture.helper.close = close
    fixture.helper.enroll_run_input = lambda *args, **kwargs: pytest.fail('Closing helper enrolled')
    fixture.stage, fixture.kind = 'window', 'cancel'
    worker = Thread(target=fixture.start)
    worker.start()
    owner = RunInputAdmission()
    token = owner.reserve_launch()
    try:
        assert entered.wait(2)
        with pytest.raises(RunInputRejected):
            fixture.controller.register_run_input(owner, token)
        assert fixture.controller._managed_run_input is None
    finally:
        proceed.set()
        worker.join(3)
        fixture.finish()


def test_start_enqueue_is_ordered_before_shutdown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fixture = Initializer(tmp_path, monkeypatch, existing=False)
    fixture.controller.keyboard_controller = SimpleNamespace(reset=lambda: None)
    fixture.controller.screenshot_controller.cleanup = lambda: None
    entered, proceed, shutdown = Event(), Event(), Event()
    def publish(*args: object) -> None:
        entered.set()
        assert proceed.wait(3)
        assert not shutdown.is_set()
        fixture.events.append(args)
    fixture.run.event_bus.dispatch_event = publish
    runner = Thread(target=fixture.start)
    runner.start()
    def retire() -> None:
        fixture.controller.cleanup_after_app_shutdown()
        shutdown.set()
    closer = Thread(target=retire)
    try:
        assert entered.wait(2)
        closer.start()
        assert not shutdown.wait(.05)
        proceed.set()
        runner.join(3)
        closer.join(3)
        assert shutdown.is_set() and len(fixture.events) == 1 and fixture.closed == [True]
    finally:
        proceed.set()
        runner.join(3)
        if closer.ident is not None:
            closer.join(3)
        fixture.finish()


def test_ordinary_exited_error_retries_and_quarantine_is_handled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from one_dragon.base.controller import macos_vhid, pc_controller_base
    fixture = Initializer(tmp_path, monkeypatch, guarded=False, existing=False)
    monkeypatch.setattr(pc_controller_base, 'MacVirtualHIDMouse', macos_vhid.MacVirtualHIDMouse)
    original = Path.is_file
    monkeypatch.setattr(Path, 'is_file', lambda path: True if path.name == 'vhid-click-client' else original(path))
    created = []
    def spawn(*args: object, **kwargs: object) -> object:
        process = SimpleNamespace(poll=lambda: 1 if len(created) == 1 else None, stdout=None,
                                  stdin=SimpleNamespace(close=lambda: None))
        created.append(process)
        return process
    monkeypatch.setattr(macos_vhid.subprocess, 'Popen', spawn)
    monkeypatch.setattr(macos_vhid.MacVirtualHIDMouse, '_read_line', lambda *args: 'ERROR fixture' if len(created) == 1 else 'READY')
    try:
        assert not fixture.start()
        assert fixture.start() and len(created) == 2
    finally:
        fixture.finish()


def test_production_replacement_waits_for_pending_abort(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from threading import Lock

    from one_dragon.base.config.game_account_config import GamePlatformEnum
    from zzz_od.context.zzz_context import ZContext
    fixture = Initializer(tmp_path, monkeypatch, existing=False)
    fixture.controller.keyboard_controller = SimpleNamespace(reset=lambda: None)
    fixture.controller.screenshot_controller.cleanup = lambda: None
    entered, proceed = Event(), Event()
    monkeypatch.setattr(fixture.controller.game_win, 'init_win', lambda: (entered.set(), proceed.wait(3)))
    resumed = []
    context = SimpleNamespace(game_account_config=SimpleNamespace(platform=GamePlatformEnum.PC.value.value),
                              _controller_lock=Lock(), _controller=fixture.controller, _controller_shutting_down=False,
                              _controller_init_failed=lambda *args: pytest.fail('Replacement failed'),
                              _resume_controller_init=lambda *args: resumed.append(args),
                              _continue_controller_init=lambda *args: pytest.fail('Replacement continued before abort'))
    results = []
    worker = Thread(target=lambda: results.append(fixture.start()))
    worker.start()
    try:
        assert entered.wait(2)
        ZContext.init_controller(context)
        assert not resumed and not fixture.closed
        proceed.set()
        worker.join(3)
        assert results == [False] and fixture.closed == [True] and not fixture.events
        assert len(resumed) == 1 and resumed[0][-1] is True
    finally:
        proceed.set()
        worker.join(3)
        fixture.finish()


def test_idle_application_shutdown_refuses_late_admission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fixture = Initializer(tmp_path, monkeypatch, existing=False)
    entered, proceed = Event(), Event()
    original = fixture.controller.init_before_context_run
    def initialize() -> bool:
        result = original()
        entered.set()
        assert proceed.wait(3)
        return result
    monkeypatch.setattr(fixture.controller, 'init_before_context_run', initialize)
    results = []
    worker = Thread(target=lambda: results.append(fixture.start()))
    worker.start()
    try:
        assert entered.wait(2)
        fixture.run.after_app_shutdown()
        proceed.set()
        worker.join(3)
        assert results == [False] and fixture.run.is_context_stop and not fixture.events
        assert fixture.closed == [True]
    finally:
        proceed.set()
        worker.join(3)
        fixture.finish()
